"""Phase 3 read-only storage policy and conservative archival planning.

No raw payload leaves PostgreSQL. No archives, API calls, writes, or deletes.
The database size is a conservative decimal-byte proxy, not the billing meter.
"""
import argparse
import json
import os
from datetime import datetime, timezone

MB = 1_000_000
TARGET_BYTES = 325 * MB
TRIGGER_BYTES = 400 * MB
RESTRICT_BYTES = 475 * MB
LIMIT_BYTES = 500 * MB
MIN_AGE_DAYS = 90

# Require freshness plus exact core-field agreement, not just event ID coverage.
# Protect all regular-season events with no stored ESPN boxscore, even where
# a historical lookup has failed. This errs on the side of retaining data.
# Keep all recent records and all non-game categories. Shadow ledger and
# manual raw readers still require a separate dependency/recovery review.
# Keep the actual export predicate unchanged until live queue parity is
# reviewed. Proposed candidates are diagnostic only.
BASE_FROM_SQL = """FROM historical_snapshots h
JOIN canonical_completed_games c
  ON c.sport=h.sport AND c.event_id=h.event_id
WHERE h.source='espn' AND h.category='game' AND h.event_id<>''
  AND h.payload #>> '{status,type,completed}'='true'
"""
AGE_SQL = """h.collected_at < now() - (%s * interval '1 day')
  AND c.played_at < now() - (%s * interval '1 day')"""
FRESH_SQL = """c.source_collected_at >= h.collected_at"""
CORE_SQL = """c.season_type::text = h.payload #>> '{season,type}'
  AND h.payload->>'date' IN (
      to_char(c.played_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS"Z"'),
      to_char(c.played_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI"Z"')
  )
  AND EXISTS (
      SELECT 1 FROM jsonb_array_elements(
        CASE WHEN jsonb_typeof(h.payload #> '{competitions,0,competitors}')='array'
             THEN h.payload #> '{competitions,0,competitors}' ELSE '[]'::jsonb END
      ) AS t(team)
      WHERE t.team->>'homeAway'='home'
        AND t.team #>> '{team,id}'=c.home_team_id
        AND t.team #>> '{team,displayName}'=c.home_team
        AND t.team->>'score'=c.home_score::text
  )
  AND EXISTS (
      SELECT 1 FROM jsonb_array_elements(
        CASE WHEN jsonb_typeof(h.payload #> '{competitions,0,competitors}')='array'
             THEN h.payload #> '{competitions,0,competitors}' ELSE '[]'::jsonb END
      ) AS t(team)
      WHERE t.team->>'homeAway'='away'
        AND t.team #>> '{team,id}'=c.away_team_id
        AND t.team #>> '{team,displayName}'=c.away_team
        AND t.team->>'score'=c.away_score::text
  )"""
BOX_SQL = """(c.season_type<>2 OR EXISTS (
      SELECT 1 FROM historical_snapshots b
      WHERE b.source='espn' AND b.category='boxscore'
        AND b.sport=h.sport AND b.event_id=h.event_id
        AND jsonb_typeof(b.payload)='object' AND b.payload<>'{}'::jsonb
  ))"""
ELIGIBILITY_FROM_SQL = (BASE_FROM_SQL + " AND (" + AGE_SQL + ") AND (" +
                        FRESH_SQL + ") AND (" + CORE_SQL + ") AND (" + BOX_SQL + ")")
ELIGIBLE_SQL = """
SELECT h.sport, count(*) AS candidate_rows,
       coalesce(sum(pg_column_size(h.payload)),0)::bigint AS payload_bytes
""" + ELIGIBILITY_FROM_SQL + """
GROUP BY h.sport ORDER BY h.sport
"""

# Use the identical five historical season windows and Eastern date keys as
# historical_backfill.load_boxscore_metadata. Unknown sports never qualify.
from archive_queue_windows import queue_window_sql
QUEUE_SQL = queue_window_sql()
from archive_dependency_guard import DEPENDENCY_SQL
EXPANDED_FROM_SQL = (BASE_FROM_SQL + ' AND (' + AGE_SQL + ') AND (' +
    FRESH_SQL + ') AND (' + CORE_SQL + ') AND (' + DEPENDENCY_SQL +
    ') AND ((' + BOX_SQL + ') OR (' + QUEUE_SQL + '))')
EXPANDED_PLAN_SQL = '''SELECT h.sport, count(*) AS candidate_rows,
 coalesce(sum(pg_column_size(h.payload)),0)::bigint AS payload_bytes
''' + EXPANDED_FROM_SQL + ' GROUP BY h.sport ORDER BY h.sport'
DIAGNOSTIC_SQL = """
WITH flags AS MATERIALIZED (
 SELECT h.sport, pg_column_size(h.payload) AS bytes,
        (""" + AGE_SQL + """) AS old_enough,
        (""" + FRESH_SQL + """) AS fresh,
        (""" + CORE_SQL + """) AS core_match,
        (""" + BOX_SQL + """) AS box_safe,
        (""" + QUEUE_SQL + """) AS queue_safe
 """ + BASE_FROM_SQL + """
), stages AS (
 SELECT *, (old_enough AND fresh AND core_match) AS base_safe FROM flags
)
SELECT sport, count(*) AS covered_rows,
 count(*) FILTER (WHERE old_enough) AS age_pass_rows,
 count(*) FILTER (WHERE old_enough AND fresh) AS freshness_pass_rows,
 count(*) FILTER (WHERE base_safe) AS core_pass_rows,
 count(*) FILTER (WHERE base_safe AND box_safe) AS candidate_rows,
 coalesce(sum(bytes) FILTER (WHERE base_safe AND box_safe),0)::bigint AS payload_bytes,
 count(*) FILTER (WHERE base_safe AND NOT box_safe AND queue_safe) AS additional_queue_safe_rows,
 coalesce(sum(bytes) FILTER (WHERE base_safe AND NOT box_safe AND queue_safe),0)::bigint AS additional_queue_safe_bytes,
 count(*) FILTER (WHERE base_safe AND NOT box_safe AND queue_safe IS NOT TRUE) AS queue_unproven_rows
FROM stages GROUP BY sport ORDER BY sport
"""


def storage_policy(size_bytes):
    if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 0:
        raise ValueError('size_bytes must be a nonnegative integer')
    return {
        'database_bytes': size_bytes,
        'target_bytes': TARGET_BYTES,
        'trigger_bytes': TRIGGER_BYTES,
        'restrict_bytes': RESTRICT_BYTES,
        'limit_bytes': LIMIT_BYTES,
        'archive_needed': size_bytes >= TRIGGER_BYTES,
        'restrict_nonessential_recommended': size_bytes >= RESTRICT_BYTES,
        'at_or_above_limit': size_bytes >= LIMIT_BYTES,
        'bytes_to_target': max(0, size_bytes - TARGET_BYTES),
        'collection_restriction_enforced': False,
        'automatic_archival_enabled': False,
        'reclamation_authorized': False,
    }


def historical_backfill_gate(conn):
    """Nonessential historical collector only; read size before any writes.

    A measurement failure raises rather than permitting more historical data.
    The daily publisher does not use this gate.
    """
    size = conn.execute('SELECT pg_database_size(current_database()) AS bytes').fetchone()['bytes']
    return storage_policy(size)


def validate_days(days):
    if not isinstance(days, int) or isinstance(days, bool) or days < MIN_AGE_DAYS:
        raise ValueError(f'older_than_days must be at least {MIN_AGE_DAYS}')
    return days


def build_plan(conn, days):
    days = validate_days(days)
    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
    conn.execute("SET LOCAL statement_timeout = '120s'")
    size = conn.execute('SELECT pg_database_size(current_database()) AS bytes').fetchone()['bytes']
    policy = storage_policy(size)
    candidates = []
    if policy['archive_needed']:
        candidates = [dict(r) for r in conn.execute(DIAGNOSTIC_SQL, (days, days)).fetchall()]
    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'read_only': True,
        'raw_payload_exported': False,
        'deleted_rows': 0,
        'external_api_calls': 0,
        'storage_measurement': 'pg_database_size; not the Supabase billing meter',
        'minimum_age_days': days,
        'policy': policy,
        'eligibility_scan_performed': policy['archive_needed'],
        'candidate_groups': candidates,
        'diagnostics_only_additional_queue_safe_rows': sum(r['additional_queue_safe_rows'] for r in candidates),
        'diagnostics_only_additional_queue_safe_bytes': sum(r['additional_queue_safe_bytes'] for r in candidates),
        'candidate_rows': sum(r['candidate_rows'] for r in candidates),
        'candidate_payload_bytes': sum(r['payload_bytes'] for r in candidates),
        'warnings': [
            'Candidate counts are preliminary, not a deletion allowlist.',
            'Additional queue-safe rows are diagnostic only; export rules have not been relaxed.',
            'Payload bytes are not guaranteed reclaimable disk bytes.',
            'Durable private archive, restore validation, shadow/raw reader protection, and egress limits are required before removal.',
            'Threshold flags are advisory in this phase; production collection is unchanged.',
        ],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--days', type=int, default=MIN_AGE_DAYS)
    args = p.parse_args()
    validate_days(args.days)
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(os.environ['DATABASE_URL'], connect_timeout=20, row_factory=dict_row) as conn:
        try:
            report = build_plan(conn, args.days)
        finally:
            conn.rollback()
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()

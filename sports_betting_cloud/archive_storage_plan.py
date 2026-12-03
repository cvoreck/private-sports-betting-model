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
ELIGIBILITY_FROM_SQL = """
FROM historical_snapshots h
JOIN canonical_completed_games c
  ON c.sport=h.sport AND c.event_id=h.event_id
WHERE h.source='espn' AND h.category='game' AND h.event_id<>''
  AND h.payload #>> '{status,type,completed}'='true'
  AND h.collected_at < now() - (%s * interval '1 day')
  AND c.played_at < now() - (%s * interval '1 day')
  AND c.source_collected_at >= h.collected_at
  AND c.season_type::text = h.payload #>> '{season,type}'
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
  )
  AND (c.season_type<>2 OR EXISTS (
      SELECT 1 FROM historical_snapshots b
      WHERE b.source='espn' AND b.category='boxscore'
        AND b.sport=h.sport AND b.event_id=h.event_id
        AND jsonb_typeof(b.payload)='object' AND b.payload<>'{}'::jsonb
  ))
"""
ELIGIBLE_SQL = """
SELECT h.sport, count(*) AS candidate_rows,
       coalesce(sum(pg_column_size(h.payload)),0)::bigint AS payload_bytes
""" + ELIGIBILITY_FROM_SQL + """
GROUP BY h.sport ORDER BY h.sport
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
        candidates = [dict(r) for r in conn.execute(ELIGIBLE_SQL, (days, days)).fetchall()]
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
        'candidate_rows': sum(r['candidate_rows'] for r in candidates),
        'candidate_payload_bytes': sum(r['payload_bytes'] for r in candidates),
        'warnings': [
            'Candidate counts are preliminary, not a deletion allowlist.',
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

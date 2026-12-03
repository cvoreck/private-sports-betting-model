"""Read-only proof of compact boxscore queue and revised archive eligibility.

Uses the existing comparison workflow; never fetches ESPN or saves boxscores.
The prior validated core-field archive criteria are preserved, except the
pending-boxscore protection applies only to events lacking a compact queue entry.
"""
import json
import logging
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
import historical_backfill as h

QUEUE_COMPARE = h.BOX_SCORE_QUEUE_CTES + """
, legacy_pending AS (
 SELECT g.* FROM legacy_candidates g
 WHERE NOT EXISTS (SELECT 1 FROM historical_snapshots b
    WHERE b.source='espn' AND b.category='boxscore'
      AND b.sport=g.sport AND b.event_id=g.event_id)
 AND NOT EXISTS (SELECT 1 FROM sports_edge_backfill_boxscore_failures f
      WHERE f.sport=g.sport AND f.event_id=g.event_id)
), compare AS (
 SELECT COALESCE(l.sport,p.sport) AS sport,
        l.event_id AS legacy_id, p.event_id AS new_id,
        p.queue_source, l.item_key AS legacy_key, p.item_key AS new_key
 FROM legacy_pending l FULL JOIN pending p
   ON p.sport=l.sport AND p.event_id=l.event_id
)
SELECT sport,
 count(*) FILTER (WHERE legacy_id IS NOT NULL) AS original_pending_events,
 count(*) FILTER (WHERE new_id IS NOT NULL) AS new_pending_events,
 count(*) FILTER (WHERE legacy_id IS NOT NULL AND new_id IS NULL) AS lost_legacy_events,
 count(*) FILTER (WHERE legacy_id IS NOT NULL AND queue_source='canonical') AS legacy_covered_by_compact,
 count(*) FILTER (WHERE queue_source='legacy_uncovered') AS protected_legacy_exceptions,
 count(*) FILTER (WHERE legacy_id IS NULL AND new_id IS NOT NULL) AS additional_compact_events,
 count(*) FILTER (WHERE legacy_id IS NOT NULL AND new_id IS NOT NULL
                 AND legacy_key IS DISTINCT FROM new_key) AS changed_date_keys
FROM compare GROUP BY sport ORDER BY sport
"""

CANDIDATES = h.BOX_SCORE_QUEUE_CTES + """
, old_finals AS (
 SELECT h.sport,h.event_id,h.collected_at,h.payload,
        pg_column_size(h.payload) AS payload_bytes,
        h.payload #> '{competitions,0,competitors}' AS competitors
 FROM historical_snapshots h
 WHERE h.source='espn' AND h.category='game'
 AND h.payload #>> '{status,type,completed}'='true'
 AND h.collected_at < now() - interval '30 days'
), extracted AS (
 SELECT h.*, c.event_id AS compact_id,c.played_at,c.home_team_id,c.away_team_id,
        c.home_team,c.away_team,c.home_score,c.away_score,c.season_type,c.source_collected_at,
        CASE WHEN h.competitors #>> '{0,homeAway}'='home'
             AND h.competitors #>> '{1,homeAway}'='away' THEN h.competitors->0
             WHEN h.competitors #>> '{1,homeAway}'='home'
             AND h.competitors #>> '{0,homeAway}'='away' THEN h.competitors->1 END AS home,
        CASE WHEN h.competitors #>> '{0,homeAway}'='home'
             AND h.competitors #>> '{1,homeAway}'='away' THEN h.competitors->1
             WHEN h.competitors #>> '{1,homeAway}'='home'
             AND h.competitors #>> '{0,homeAway}'='away' THEN h.competitors->0 END AS away
 FROM old_finals h
 LEFT JOIN canonical_completed_games c ON c.sport=h.sport AND c.event_id=h.event_id
), classified AS (
 SELECT sport,payload_bytes,
 CASE
 WHEN compact_id IS NULL OR event_id='' THEN 'uncovered'
 WHEN played_at IS NULL OR played_at >= now()-interval '30 days' THEN 'recent_or_unknown_game'
 WHEN source_collected_at IS NULL OR source_collected_at < collected_at THEN 'newer_raw_observation'
 WHEN home IS NULL OR away IS NULL
      OR CASE WHEN jsonb_typeof(competitors)='array' THEN jsonb_array_length(competitors)<>2 ELSE true END
      OR NOT COALESCE((home->>'score') ~ '^[0-9]+([.][0-9]+)?$',false)
      OR NOT COALESCE((away->>'score') ~ '^[0-9]+([.][0-9]+)?$',false)
      OR NOT COALESCE((payload->>'date') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T',false)
      OR season_type IS NULL THEN 'unverified_shape'
 WHEN (payload->>'date')::timestamptz IS DISTINCT FROM played_at
      OR payload #>> '{season,type}' IS DISTINCT FROM season_type::text
      OR home #>> '{team,id}' IS DISTINCT FROM home_team_id
      OR away #>> '{team,id}' IS DISTINCT FROM away_team_id
      OR home #>> '{team,displayName}' IS DISTINCT FROM home_team
      OR away #>> '{team,displayName}' IS DISTINCT FROM away_team
      OR (home->>'score')::double precision IS DISTINCT FROM home_score
      OR (away->>'score')::double precision IS DISTINCT FROM away_score THEN 'core_fields_differ'
 WHEN collected_at='2000-01-01 00:00:00+00'::timestamptz
      AND NOT EXISTS (SELECT 1 FROM historical_snapshots b
          WHERE b.source='espn' AND b.category='boxscore'
          AND b.sport=extracted.sport AND b.event_id=extracted.event_id)
      AND NOT EXISTS (SELECT 1 FROM sports_edge_backfill_boxscore_failures f
          WHERE f.sport=extracted.sport AND f.event_id=extracted.event_id)
      AND NOT EXISTS (SELECT 1 FROM compact_candidates c
          WHERE c.sport=extracted.sport AND c.event_id=extracted.event_id)
      THEN 'pending_boxscore_legacy_exception'
 ELSE 'candidate_after_archive_and_restore_verification' END AS classification
 FROM extracted
)
SELECT sport,classification,count(*) AS rows,COALESCE(sum(payload_bytes),0) AS payload_bytes
FROM classified GROUP BY sport,classification ORDER BY sport,classification
"""

def main():
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    for path in Path(__file__).parent.glob('*.py'):
        compile(path.read_bytes(),str(path),'exec')
    suite=unittest.defaultTestLoader.loadTestsFromName('test_compact_boxscore_queue')
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit('Offline queue regression tests failed')
    report=dict(created_at=datetime.now(timezone.utc).isoformat(),read_only=True,
                database_writes=0,external_api_calls=0,boxscore_downloads=0,
                deleted_rows=0,tests_run=result.testsRun)
    with psycopg.connect(os.environ['DATABASE_URL'],row_factory=dict_row,connect_timeout=20) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        report['queue_comparison']=conn.execute(QUEUE_COMPARE,h.boxscore_queue_params()).fetchall()
        for row in report['queue_comparison']:
            logging.info('BOXSCORE_QUEUE_COMPARE %s',json.dumps(row,default=str))
        if not report['queue_comparison'] or sum(r['lost_legacy_events'] for r in report['queue_comparison']):
            raise RuntimeError('Queue loss or empty queue requires manual review')
        batch=h.pending_boxscore_rows(conn,100)
        keys={(r['sport'],r['event_id']) for r in batch}
        if len(keys)!=len(batch) or len(batch)>100:
            raise RuntimeError('Duplicate queue IDs or budget violation')
        report['batch_check']=dict(rows=len(batch),unique_events=len(keys),
            canonical=sum(r['queue_source']=='canonical' for r in batch),
            legacy_exceptions=sum(r['queue_source']=='legacy_uncovered' for r in batch))
        logging.info('BOXSCORE_QUEUE_BATCH %s',json.dumps(report['batch_check']))
        report['archive_candidate_review']=conn.execute(CANDIDATES,h.boxscore_queue_params()).fetchall()
        for row in report['archive_candidate_review']:
            logging.info('ARCHIVE_REVIEW %s',json.dumps(row,default=str))
        report['database_size_bytes']=conn.execute('SELECT pg_database_size(current_database()) AS bytes').fetchone()['bytes']
        logging.info('DATABASE_SIZE_BYTES %s',report['database_size_bytes'])
        conn.rollback()
    report['decision']='REVIEW_REQUIRED_BEFORE_MERGE_OR_ARCHIVAL'
    Path('history_source_comparison_report.json').write_text(json.dumps(report,indent=2,default=str)+'\n')
    logging.info('Boxscore queue validation complete; database unchanged')

if __name__=='__main__':
    main()

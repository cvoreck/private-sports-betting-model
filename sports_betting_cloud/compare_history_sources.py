"""Read-only compact boxscore validation: bounded metadata reads per sport.

No network sports API calls, DDL, or writes. Save partial evidence after each
completed sport, so any subsequent SQL timeout does not erase earlier results.
"""
import json
import logging
import os
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
import psycopg
from psycopg.rows import dict_row
import historical_backfill as h

CANDIDATES = """
WITH old_finals AS (
 SELECT h.sport,h.event_id,h.collected_at,h.payload,
        pg_column_size(h.payload) AS payload_bytes,
        h.payload #> '{competitions,0,competitors}' AS competitors
 FROM historical_snapshots h
 WHERE h.sport=%s AND h.source='espn' AND h.category='game'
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
 WHEN event_id=ANY(%s::text[]) THEN 'pending_boxscore_legacy_exception'
 ELSE 'candidate_after_archive_and_restore_verification' END AS classification
 FROM extracted
)
SELECT sport,classification,count(*) AS rows,COALESCE(sum(payload_bytes),0) AS payload_bytes
FROM classified GROUP BY sport,classification ORDER BY sport,classification
"""
OUT=Path('history_source_comparison_report.json')

def save(report):
    OUT.write_text(json.dumps(report,indent=2,default=str)+'\n')

def main():
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    report=dict(created_at=datetime.now(timezone.utc).isoformat(),read_only=True,
                database_writes=0,external_api_calls=0,boxscore_downloads=0,
                deleted_rows=0,queue_comparison=[],archive_candidate_review=[],
                decision='INCOMPLETE_NO_MERGE_OR_DELETION')
    save(report)
    for path in Path(__file__).parent.glob('*.py'):
        compile(path.read_bytes(),str(path),'exec')
    suite=unittest.defaultTestLoader.loadTestsFromName('test_compact_boxscore_queue')
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    report['tests_run']=result.testsRun
    report['tests_passed']=result.wasSuccessful()
    save(report)
    if not result.wasSuccessful():
        raise SystemExit('Offline queue regression tests failed')
    metadata={}
    with psycopg.connect(os.environ['DATABASE_URL'],row_factory=dict_row,connect_timeout=20) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        for sport in sorted(h.SPORTS):
            started=monotonic()
            logging.info('READING_METADATA %s',sport)
            metadata[sport]=h.load_boxscore_metadata(conn,sport)
            legacy,pending=h.merge_boxscore_metadata(*metadata[sport])
            shared=set(legacy)&set(pending)
            exceptions=[eid for eid,r in pending.items() if r['queue_source']=='legacy_uncovered']
            row=dict(sport=sport,original_pending_events=len(legacy),
                     new_pending_events=len(pending),lost_legacy_events=len(set(legacy)-set(pending)),
                     legacy_covered_by_compact=sum(pending[e]['queue_source']=='canonical' for e in shared),
                     protected_legacy_exceptions=len(exceptions),
                     additional_compact_events=len(set(pending)-set(legacy)),
                     changed_date_keys=sum(legacy[e]['item_key']!=pending[e]['item_key'] for e in shared),
                     query_seconds=round(monotonic()-started,2))
            report['queue_comparison'].append(row)
            logging.info('BOXSCORE_QUEUE_COMPARE %s',json.dumps(row))
            save(report)
            if row['lost_legacy_events']:
                raise RuntimeError('Lost pending game in '+sport)
        # Run the exact production ordering and bounded selection against
        # the metadata just retrieved from this same live transaction.
        with patch.object(h,'load_boxscore_metadata',side_effect=lambda _,sport:metadata[sport]):
            batch=h.pending_boxscore_rows(conn,100)
        expected=sum(r['new_pending_events'] for r in report['queue_comparison'])
        keys={(r['sport'],r['event_id']) for r in batch}
        if len(keys)!=len(batch) or len(batch)!=min(100,expected):
            raise RuntimeError('Duplicate queue IDs or budget violation')
        report['batch_check']=dict(rows=len(batch),unique_events=len(keys),
            canonical=sum(r['queue_source']=='canonical' for r in batch),
            legacy_exceptions=sum(r['queue_source']=='legacy_uncovered' for r in batch))
        logging.info('BOXSCORE_QUEUE_BATCH %s',json.dumps(report['batch_check']))
        save(report)
        for sport in sorted(h.SPORTS):
            _,pending=h.merge_boxscore_metadata(*metadata[sport])
            exceptions=[eid for eid,r in pending.items() if r['queue_source']=='legacy_uncovered']
            logging.info('CLASSIFYING_ARCHIVE %s',sport)
            rows=conn.execute(CANDIDATES,(sport,exceptions)).fetchall()
            report['archive_candidate_review'].extend(rows)
            for row in rows:
                logging.info('ARCHIVE_REVIEW %s',json.dumps(row,default=str))
            save(report)
        try:
            with conn.transaction():
                report['database_size_bytes']=conn.execute('SELECT pg_database_size(current_database()) AS bytes').fetchone()['bytes']
                logging.info('DATABASE_SIZE_BYTES %s',report['database_size_bytes'])
        except psycopg.Error as exc:
            report['database_size_unavailable']=type(exc).__name__
            logging.warning('Database size unavailable: %s',type(exc).__name__)
        conn.rollback()
    report['decision']='REVIEW_REQUIRED_BEFORE_MERGE_OR_ARCHIVAL'
    save(report)
    logging.info('Boxscore queue validation complete; database unchanged')

if __name__=='__main__':
    main()

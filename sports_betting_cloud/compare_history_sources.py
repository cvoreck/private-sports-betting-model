"""One-time read-only validation of draft compact research migration.
Uses existing compare-history-sources workflow, never merged to main.
"""
import json
import logging
import os
import unittest
from pathlib import Path
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row
import weekly_trainer as trainer
import market_integrity_audit as integrity
import market_validation_audit as validation
import rolling_calibration_audit as calibration
import backtest_models as backtest

# Classify old raw rows server-side, returning only aggregate counts.
# Exact scores, teams, date, season and coverage must agree; retain any
# uncertain rows, recent events, newer observations and pending boxscore work.
CANDIDATES = """
WITH old_finals AS (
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
      THEN 'pending_boxscore'
 ELSE 'candidate_after_archive_and_restore_verification' END AS classification
 FROM extracted
)
SELECT sport,classification,count(*) AS rows,COALESCE(sum(payload_bytes),0) AS payload_bytes
FROM classified GROUP BY sport,classification ORDER BY sport,classification
"""

def main():
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    # Compile all tracked Python code without executing it.
    for path in Path(__file__).parent.glob('*.py'):
        compile(path.read_bytes(),str(path),'exec')
    suite=unittest.TestSuite()
    for module in ('test_compact_research_readers','test_phase6b_espn_final_fallback','test_compact_history'):
        suite.addTests(unittest.defaultTestLoader.loadTestsFromName(module))
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit('Offline regression tests failed')
    report=dict(read_only=True,external_api_calls=0,model_promotions=0,
                tests_run=result.testsRun,created_at=datetime.now(timezone.utc).isoformat())
    with psycopg.connect(os.environ['DATABASE_URL'],row_factory=dict_row,connect_timeout=20) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        finals=trainer.load_market_final_rows(conn)
        counts={}
        for sport in trainer.SPORTS:
            rows=[r for r in finals if r['sport']==sport]
            data,unique=trainer.dataset(rows,sport)
            counts[sport]=dict(canonical_rows=len(rows),regular_games=unique,training_examples=len(data))
            if not data:
                raise RuntimeError('Missing training coverage for '+sport)
        report['coverage']=counts
        logging.info('COMPACT_RESEARCH_COVERAGE %s',json.dumps(counts))
        odds=conn.execute("""SELECT sport,event_id,collected_at,payload FROM historical_snapshots
             WHERE source='the-odds-api' AND category='pregame_odds'
             ORDER BY collected_at ASC LIMIT 100000""").fetchall()
        immutable, archive_status=integrity.load_immutable_predictions(conn)
        report['immutable_prediction_archive']=archive_status
        logging.info('IMMUTABLE_PREDICTION_ARCHIVE %s',json.dumps(archive_status))
        mutable=conn.execute("""SELECT event_id,market,selection,point_key,estimated_prob,generated_at
             FROM model_predictions WHERE generated_at<now() LIMIT 100000""").fetchall()
        report['market_integrity']=integrity.audit(odds,finals,immutable)
        report['market_integrity']['immutable_prediction_archive']=archive_status
        report['market_validation']=validation.audit(odds,finals,mutable)
        for key in ('market_integrity','market_validation'):
            r=report[key]
            logging.info('MARKET_SMOKE %s %s',key,json.dumps(dict(
                coverage=r['coverage'],baseline_categories=len(r['market_baselines']),
                prediction_categories=len(r['historical_prediction_comparisons']))))
            if not r['market_baselines']:
                raise RuntimeError('No resolved market samples for '+key)
        nba=[r for r in finals if r['sport']=='basketball_nba' and
             str(r['payload']['season']['type'])=='2'][:1100]
        cal=calibration.audit_sport(nba,'basketball_nba')
        bt=backtest.backtest_rows(nba,'basketball_nba')
        if cal['status']!='evaluated' or not bt.get('overall'):
            raise RuntimeError('Calibration/backtest smoke lacked enough examples')
        report['research_smoke']=dict(sport='basketball_nba',
              bounded_sample_rows=len(nba),calibration_windows=cal['windows_total'],
              backtest_folds=len(bt['folds']),calibration_examples=cal['pregame_examples'],
              backtest_examples=bt['pregame_examples'])
        logging.info('RESEARCH_SMOKE %s',json.dumps(report['research_smoke']))
        report['archive_candidate_review']=conn.execute(CANDIDATES).fetchall()
        for row in report['archive_candidate_review']:
            logging.info('ARCHIVE_REVIEW %s',json.dumps(row,default=str))
        conn.rollback()
    report['decision']='REVIEW_REQUIRED_NO_DELETION'
    Path('history_source_comparison_report.json').write_text(json.dumps(report,indent=2,default=str)+'\n')
    logging.info('Validation complete; database unchanged')

if __name__=='__main__':
    main()

"""Offline regression tests for compact research and market readers."""
import os
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

import weekly_trainer as trainer
import market_integrity_audit as integrity
import market_validation_audit as validation

START = datetime(2025, 1, 1, 20, tzinfo=timezone.utc)
SPORT = 'basketball_nba'
ROW = dict(event_id='espn-1', played_at=START, home_team_id='1',
           away_team_id='2', home_team='Home', away_team='Away',
           home_score=110., away_score=104., season_type=2)

class FakeConnection:
    def __init__(self, rows=None):
        self.rows = [ROW] if rows is None else rows
        self.queries = []
    def execute(self, sql, params):
        self.queries.append((sql, params))
        return self
    def fetchall(self):
        return self.rows

def odds():
    markets = [
        dict(key='h2h', outcomes=[dict(name='Home',price=-120),dict(name='Away',price=110)]),
        dict(key='spreads', outcomes=[dict(name='Home',price=-110,point=-6),dict(name='Away',price=-110,point=6)]),
        dict(key='totals', outcomes=[dict(name='Over',price=-110,point=210),dict(name='Under',price=-110,point=210)])
    ]
    return [dict(sport=SPORT,event_id='odds-1',collected_at='2025-01-01T18:00:00+00:00',
        payload=dict(home_team='Home',away_team='Away',commence_time=START.isoformat(),
                     bookmakers=[dict(key='test',markets=markets)]))]

class CompactResearchTests(unittest.TestCase):
    def test_default_reader_is_compact(self):
        conn=FakeConnection()
        with patch.dict(os.environ,{},clear=True):
            rows=trainer.load_training_rows(conn,SPORT)
        self.assertIn('FROM canonical_completed_games',conn.queries[0][0])
        self.assertEqual(trainer.parse_game(rows[0]['payload'],SPORT),
                         (START,'espn-1','1','2',110.,104.))

    def test_explicit_raw_mode_refuses_incomplete_history(self):
        conn=FakeConnection([])
        with patch.dict(os.environ,{'CANONICAL_HISTORY':'0'}):
            with self.assertRaises(RuntimeError):
                trainer.load_training_rows(conn,SPORT)
        self.assertEqual(conn.queries, [])

    def test_market_reader_ignores_raw_override_and_preserves_sport(self):
        conn=FakeConnection()
        with patch.dict(os.environ,{'CANONICAL_HISTORY':'0'}):
            rows=trainer.load_market_final_rows(conn)
        self.assertEqual([r['sport'] for r in rows],list(trainer.SPORTS))
        self.assertTrue(all('FROM canonical_completed_games' in q for q,_ in conn.queries))

    def test_empty_compact_reader_fails_closed(self):
        with self.assertRaises(RuntimeError):
            trainer.load_training_rows(FakeConnection([]),SPORT,canonical=True)

    def test_duplicate_same_event_not_ambiguous_and_push_preserved(self):
        final=dict(trainer.load_training_rows(FakeConnection(),SPORT,canonical=True)[0],sport=SPORT)
        for module in (integrity,validation):
            with self.subTest(module=module.__name__):
                result=module.audit(odds(),[final,final])
                c=result['coverage'][SPORT]
                self.assertEqual(c['events_with_final_result'],1)
                self.assertEqual(c['matched_by_teams_and_kickoff'],1)
                self.assertEqual(c['spreads_push_or_unresolved'],1)
                self.assertEqual(result['market_baselines'][SPORT+'/h2h']['samples'],1)
                self.assertEqual(result['market_baselines'][SPORT+'/totals']['samples'],1)

    def test_missing_immutable_archive_does_not_substitute_mutable_predictions(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = {'relation': None}
        rows, status = integrity.load_immutable_predictions(conn)
        self.assertEqual(rows, [])
        self.assertEqual(status['status'], 'UNAVAILABLE_MISSING_TABLE')
        self.assertEqual(conn.execute.call_count, 1)
        self.assertNotIn('model_predictions', conn.execute.call_args.args[0])

    def test_existing_immutable_archive_is_read_without_substitution(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = {'relation': 'prediction_snapshots'}
        conn.execute.return_value.fetchall.return_value = [{'event_id': 'immutable-1'}]
        rows, status = integrity.load_immutable_predictions(conn)
        self.assertEqual(status['status'], 'AVAILABLE')
        self.assertEqual(rows, [{'event_id': 'immutable-1'}])
        self.assertEqual(conn.execute.call_count, 2)

    def test_distinct_events_remain_ambiguous(self):
        final=dict(trainer.load_training_rows(FakeConnection(),SPORT,canonical=True)[0],sport=SPORT)
        for module in (integrity,validation):
            with self.subTest(module=module.__name__):
                result=module.audit(odds(),[final,dict(final,event_id='different-espn-id')])
                self.assertEqual(result['coverage'][SPORT].get('events_with_final_result',0),0)
                self.assertFalse(result['market_baselines'])

class HistoricalReplayTests(unittest.TestCase):
    def test_completed_scoreboard_ranges_do_not_invoke_guard(self):
        import historical_backfill as backfill
        from unittest.mock import MagicMock
        conn=MagicMock()
        conn.execute.return_value.fetchall.return_value=[]
        with patch("archive_dependency_guard.refuse_if_archived_sources_removed") as guard:
            self.assertEqual(backfill.backfill_games(conn,250),(0,0))
            guard.assert_not_called()

    def test_reset_scoreboard_cursor_refuses_before_network(self):
        import historical_backfill as backfill
        from datetime import date
        from unittest.mock import MagicMock
        conn=MagicMock()
        conn.execute.return_value.fetchall.return_value=[
            dict(sport="baseball_mlb",season_start=2022,next_date=date(2022,4,1))]
        with patch("archive_dependency_guard.refuse_if_archived_sources_removed",
                   side_effect=RuntimeError("archived source removed")),patch("historical_backfill.fetch") as fetch:
            with self.assertRaises(RuntimeError):
                backfill.backfill_games(conn,1)
            fetch.assert_not_called()

if __name__=='__main__':
    unittest.main()

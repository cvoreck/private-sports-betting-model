"""Offline tests of compact boxscore queue and existing collection behavior."""
import unittest
from unittest.mock import MagicMock,patch
import historical_backfill as h

class BoxscoreQueueTests(unittest.TestCase):
    def test_zero_budget_does_not_query_or_fetch(self):
        conn=MagicMock()
        with patch.object(h,'fetch') as fetch:
            self.assertEqual(h.backfill_boxscores(conn,0),(0,0,0))
            conn.execute.assert_not_called()
            fetch.assert_not_called()

    def test_queue_reads_compact_and_protects_legacy_exceptions(self):
        conn=MagicMock()
        conn.execute.return_value.fetchall.return_value=[]
        h.pending_boxscore_rows(conn,100)
        sql,args=conn.execute.call_args.args
        self.assertIn('canonical_completed_games',sql)
        self.assertIn('legacy_uncovered',sql)
        self.assertIn('sports_edge_backfill_boxscore_failures',sql)
        self.assertIn("category='boxscore'",sql)
        self.assertIn('excluded AS MATERIALIZED',sql)
        self.assertIn('pending AS MATERIALIZED',sql)
        self.assertIn('EXCEPT',sql)
        self.assertNotIn('g.payload,',sql)
        self.assertEqual(args[-1],100)
        self.assertEqual(len(args[0]),30)

    def test_fetch_uses_same_espn_event_and_saves_without_game_payload(self):
        row=dict(sport='basketball_nba',event_id='123',item_key='20250101',queue_source='canonical')
        conn=MagicMock()
        with patch.object(h,'pending_boxscore_rows',return_value=[row]), \
             patch.object(h,'fetch',return_value={'boxscore':{'teams':[]}}) as fetch, \
             patch.object(h,'save_snapshot',return_value=1) as save, \
             patch.object(h.time,'sleep'):
            self.assertEqual(h.backfill_boxscores(conn,1),(1,1,0))
            fetch.assert_called_once_with('basketball','nba','summary',{'event':'123'})
            save.assert_called_once_with(conn,'basketball_nba','123','boxscore','20250101',{'teams':[]})

    def test_empty_response_retains_existing_failure_tracking(self):
        row=dict(sport='basketball_nba',event_id='123',item_key='20250101',queue_source='legacy_uncovered')
        conn=MagicMock()
        with patch.object(h,'pending_boxscore_rows',return_value=[row]), \
             patch.object(h,'fetch',return_value={}), \
             patch.object(h.time,'sleep'):
            self.assertEqual(h.backfill_boxscores(conn,1),(1,0,1))
            self.assertIn('sports_edge_backfill_boxscore_failures',conn.execute.call_args.args[0])

if __name__=='__main__':
    unittest.main()

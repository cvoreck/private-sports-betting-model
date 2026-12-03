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

    def test_queue_preserves_legacy_exceptions_and_excludes_collected(self):
        compact=[dict(event_id=e,item_key='20250101',sport='basketball_nba')
                 for e in ('1','2','3')]
        legacy=[dict(event_id=e,item_key='20250102',sport='basketball_nba')
                for e in ('1','2','4','5')]
        original,pending=h.merge_boxscore_metadata(compact,legacy,{'2','5'})
        self.assertEqual(set(original),{'1','4'})
        self.assertEqual(set(pending),{'1','3','4'})
        self.assertEqual(pending['1']['queue_source'],'canonical')
        self.assertEqual(pending['4']['queue_source'],'legacy_uncovered')

    def test_queue_bounded_deterministic_and_no_extra_sport_reads(self):
        conn=MagicMock()
        rows=[dict(sport='americanfootball_ncaaf',event_id=e,item_key='20250101')
              for e in ('3','1','2')]
        with patch.object(h,'load_boxscore_metadata',return_value=(rows,[],set())) as load:
            result=h.pending_boxscore_rows(conn,2)
        self.assertEqual([r['event_id'] for r in result],['1','2'])
        load.assert_called_once_with(conn,sorted(h.SPORTS)[0])

    def test_metadata_reads_do_not_return_raw_payloads(self):
        conn=MagicMock()
        conn.execute.return_value.fetchall.return_value=[]
        self.assertEqual(h.load_boxscore_metadata(conn,'basketball_nba'),([],[],set()))
        queries=[call.args[0] for call in conn.execute.call_args_list]
        self.assertEqual(len(queries),4)
        self.assertIn('canonical_completed_games',queries[0])
        self.assertIn('SELECT DISTINCT ON (event_id) sport,event_id,item_key',queries[1])
        self.assertIn("category='boxscore'",queries[2])
        self.assertIn('sports_edge_backfill_boxscore_failures',queries[3])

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

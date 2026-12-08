"""Offline freshness, bounded diagnostics and clock safeguards. No DB or API."""
import collections
import datetime as dt
import unittest
from unittest.mock import Mock,patch
import phase6a_market_anchor_shadow as a
import phase6b_shadow_tracker as b
import phase5b_real_line_backtest as backtest
from test_phase6b_shadow_tracker import NOW, sample_forecast, sample_final

class CaptureEfficiency(unittest.TestCase):
    def test_metadata_probe_and_no_full_history_when_stale(self):
        conn=Mock()
        conn.execute.return_value.fetchone.return_value={'has_recent':False}
        with patch.object(backtest,'gather_events') as gather:
            report=a.produce_report(conn,NOW,max_capture_age=b.MAX_CAPTURE_AGE,event_cache={})
        gather.assert_not_called()
        self.assertEqual(conn.execute.call_count,3)
        for args in conn.execute.call_args_list:
            sql,params=args.args
            self.assertIn('SELECT EXISTS',sql)
            self.assertNotIn('payload',sql)
            self.assertEqual(params[-2:],(NOW-b.MAX_CAPTURE_AGE,NOW))
        self.assertTrue(all(s['status']=='NO_RECENT_ODDS_SNAPSHOTS' for s in report['sports'].values()))

    def test_stale_filter_preserves_fresh_quote_and_ambiguous_identity(self):
        start=NOW+dt.timedelta(hours=2)
        stale={'kind':'spreads','captured_at':NOW-dt.timedelta(hours=25)}
        fresh={'kind':'spreads','captured_at':NOW-dt.timedelta(hours=1)}
        events={'stale':{'meta':{('a','b',start)},'quotes':[stale]},
                'fresh':{'meta':{('c','d',start)},'quotes':[stale,fresh]},
                'ambiguous':{'meta':{('e','f',start),('f','e',start)},'quotes':[fresh]}}
        rows,counts=a.eligible_future_quotes(events,NOW,lambda qs,m:qs[0] if qs else None,b.MAX_CAPTURE_AGE)
        self.assertEqual([r['odds_event_id'] for r in rows],['fresh'])
        self.assertEqual(rows[0]['quotes']['spreads'],fresh)
        self.assertEqual(counts['stale_quote_markets_before_fit'],1)
        self.assertEqual(counts['ambiguous_event_metadata'],1)

    def test_no_fresh_source_still_grades_and_defers_diagnostic(self):
        ledger=b.empty_ledger(NOW);b.add_new_forecasts(ledger,[sample_forecast()],NOW)
        now=NOW+dt.timedelta(days=3);conn=Mock()
        reports={s:{'status':'NO_RECENT_ODDS_SNAPSHOTS','counts':{'freshness_probe_empty':1},'games':[]} for s in a.SPORTS}
        report={'as_of':now.isoformat(),'generated_at':now.isoformat(),'read_only':True,
                'publisher_changed':False,'moneyline_changed':False,'model_probabilities_calibrated':False,
                'production_changes':0,'model_promotions':0,'database_writes':0,'external_api_calls':0,'paid_api_calls':0,'sports':reports}
        with patch.object(a,'produce_report',return_value=report),patch.object(b,'fetch_relevant_finals',return_value=({'basketball_nba':[sample_final()]},{})),patch.object(backtest,'gather_events') as gather:
            result=b.perform(conn,ledger,now,clock=lambda:now)
        self.assertEqual(result['records_graded'],1)
        self.assertEqual(result['capture_this_run']['new'],0)
        self.assertIn('basketball_nba',result['line_movement_deferred_sports'])
        gather.assert_not_called()

    def test_late_calculation_never_backdates_capture(self):
        conn=Mock();ledger=b.empty_ledger(NOW)
        report={'as_of':NOW.isoformat(),'generated_at':NOW.isoformat()}
        with patch.object(a,'produce_report',return_value=report),patch.object(b,'fetch_relevant_finals') as grade:
            with self.assertRaisesRegex(ValueError,'too old'):
                b.perform(conn,ledger,NOW,clock=lambda:NOW+dt.timedelta(minutes=31))
        grade.assert_not_called()
        self.assertEqual(ledger['forecasts'],[])

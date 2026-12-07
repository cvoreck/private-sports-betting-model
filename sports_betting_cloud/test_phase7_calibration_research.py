import copy
import datetime as dt
import unittest
import phase7_calibration_research as c
from test_phase6c_readonly_audit import item,ledger,rehash,NOW

class TestCalibrationResearch(unittest.TestCase):
    def test_market_reference(self):
        self.assertAlmostEqual(c.predict(.42,.44,0,0),.42)
        self.assertAlmostEqual(c.predict(.42,.44,1,0),.44)
    def test_no_fit_on_small_sample(self):
        self.assertIsNone(c.fit([dict(market=.5,shadow=.51,y=1)]*29))
    def test_fit_deterministic(self):
        rows=[dict(market=.5,shadow=.51,y=i%2) for i in range(40)]
        self.assertEqual(c.fit(rows),c.fit(rows[::-1]))
    def test_grade_availability_embargo_and_holdout(self):
        items=[]
        for i in range(60):
            r=item(eid=str(i));f=r['forecast'];g=r['grade']
            freeze=NOW+dt.timedelta(days=i)
            start=freeze+dt.timedelta(hours=1)
            r['first_recorded_at']=freeze.isoformat()
            f['event_start']=start.isoformat();f['source_quote_captured_at']=(freeze-dt.timedelta(hours=1)).isoformat()
            g['graded_at']=(start+dt.timedelta(days=1 if i!=0 else 60)).isoformat()
            rehash(r);rehash(r,grade=True);items.append(r)
        l=ledger(*items);l['updated_at']=(NOW+dt.timedelta(days=70)).isoformat()
        a=c.evaluate(l,'fixture')['groups'][0]
        self.assertEqual(a['holdout'],24)
        self.assertEqual(a['embargoed'],2)
        self.assertEqual(a['train'],34)
        self.assertEqual(a['status'],'historical_holdout_only')
        # Changing holdout labels cannot change fitted parameters.
        for r in items[36:]:
            g=r['grade'];f=r['forecast'];g['home_score']=100;g['away_score']=110
            g['actual_value']=-10;g['side_results']={'home':'L','away':'W'}
            for k,v in c.audit.FORECAST_FIELDS.items():g['absolute_errors'][k]=abs(-10-f[v])
            rehash(r,grade=True)
        b=c.evaluate(l,'fixture')['groups'][0]
        self.assertEqual((a['weight'],a['offset']),(b['weight'],b['offset']))
        self.assertNotEqual(a['calibrated_logloss'],b['calibrated_logloss'])
    def test_hash_integrity(self):
        r=item();r['forecast']['market_reference']=999
        with self.assertRaises(ValueError):c.evaluate(ledger(r),'fixture')

import copy
import datetime as dt
import unittest
import phase7_nhl_frozen_candidate as c
from test_phase6c_readonly_audit import item,ledger,rehash,NOW

def row(i,day=9,graded=True):
    r=item(eid=str(i),grade_present=graded,model_version=c.MANIFEST['source_model'])
    f=r['forecast'];f['sport']='icehockey_nhl'
    r['key']='|'.join(str(f[x]) for x in ('sport','odds_event_id','market','model_version'))
    freeze=dt.datetime(2026,12,day,tzinfo=dt.timezone.utc)+dt.timedelta(minutes=i)
    start=freeze+dt.timedelta(hours=1)
    r['first_recorded_at']=freeze.isoformat()
    f['event_start']=start.isoformat();f['source_quote_captured_at']=(freeze-dt.timedelta(minutes=5)).isoformat()
    rehash(r)
    if graded:
        r['grade']['graded_at']=(start+dt.timedelta(days=1)).isoformat()
        rehash(r,grade=True)
    return r

def snapshot(rows,day=20):
    l=ledger(*rows);l['updated_at']=dt.datetime(2026,12,day,tzinfo=dt.timezone.utc).isoformat();return l

class FrozenCandidate(unittest.TestCase):
    def test_excludes_preexisting_and_pre_cutoff_quote(self):
        old=row(1,day=6);baseline=snapshot([old],7)
        r=row(2,day=8);r['forecast']['source_quote_captured_at']='2026-12-07T23:59:00+00:00';rehash(r)
        out=c.evaluate(baseline,snapshot([old,r,row(3)]))
        self.assertEqual(out['eligible_captures'],1)
        self.assertEqual(out['ordered_graded_nonpush'],1)
        self.assertNotIn('logloss_gain',out)
    def test_pending_does_not_skip(self):
        out=c.evaluate(snapshot([],7),snapshot([row(1,graded=False),row(2)]))
        self.assertTrue(out['blocked_by_pending'])
        self.assertEqual(out['ordered_graded_nonpush'],0)
    def test_fixed_cohort_and_no_promotion(self):
        a=c.evaluate(snapshot([],7),snapshot([row(i) for i in range(1,101)]))
        b=c.evaluate(snapshot([],7),snapshot([row(i) for i in range(1,102)]))
        self.assertEqual(a['status'],'fixed_cohort_complete')
        self.assertEqual(a['logloss_gain'],b['logloss_gain'])
        self.assertFalse(a['model_promoted'])
    def test_immutable_history(self):
        old=row(1,day=6);changed=copy.deepcopy(old)
        changed['forecast']['market_reference']=10;rehash(changed)
        with self.assertRaises(ValueError):c.evaluate(snapshot([old],7),snapshot([changed]))

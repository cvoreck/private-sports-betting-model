import copy
import datetime as dt
import unittest
import phase7_moneyline_research as m
from test_phase6c_readonly_audit import item,ledger,rehash

def record(sport,i):
    t=dt.datetime(2026,1,1,tzinfo=dt.timezone.utc)+dt.timedelta(days=i)
    f=dict(sport=sport,event_id=str(i),market='h2h',scope='all_eligible_shadow',
           model_version='fixture',home_team='A',away_team='B',bookmaker='fixture',
           event_start=(t+dt.timedelta(hours=2)).isoformat(),quote_at=t.isoformat(),
           frozen_at=t.isoformat(),prediction_at=t.isoformat(),
           training_cutoff=(t-dt.timedelta(days=1)).isoformat(),raw_home_probability=.55,
           home_odds=-110,away_odds=-110)
    g=dict(sport=sport,event_id=str(i),known_at=(t+dt.timedelta(days=2)).isoformat(),
           home_score=2 if i%2 else 1,away_score=1 if i%2 else 2)
    return dict(forecast=f,grade=g,forecast_sha256=m.audit.sha256_json(f),grade_sha256=m.audit.sha256_json(g))

class MoneylineResearch(unittest.TestCase):
    def test_all_sports_fixture_and_fixed_holdout(self):
        rows=[record(s,i) for s in m.SPORTS for i in range(150)]
        result=m.paired_moneyline(rows)
        self.assertEqual(len(result),6)
        self.assertTrue(all(r['status']=='historical_holdout_only' and r['train']==88 and r['holdout']==60 for r in result))
        for r in rows:
            if int(r['forecast']['event_id'])>=90:
                g=r['grade'];g['home_score']=3;g['away_score']=1
                r['grade_sha256']=m.audit.sha256_json(g)
        changed=m.paired_moneyline(rows)
        self.assertEqual([(r['weight'],r['offset']) for r in result],[(r['weight'],r['offset']) for r in changed])
    def test_no_paired_data_no_fit(self):
        self.assertEqual(m.paired_moneyline([]),[])
        self.assertEqual(m.paired_moneyline([record(m.SPORTS[0],1)])[0]['status'],'insufficient_paired_sample')
    def test_bad_input_refused(self):
        r=record(m.SPORTS[0],1)
        with self.assertRaises(ValueError):m.paired_moneyline([r,r])
        for field,value in [('market','spreads'),('scope','published_only'),('raw_home_probability',1.0),
                            ('quote_at','2027-01-01T00:00:00Z'),('home_odds',-50)]:
            bad=copy.deepcopy(r);bad['forecast'][field]=value
            bad['forecast_sha256']=m.audit.sha256_json(bad['forecast'])
            with self.assertRaises(ValueError):m.paired_moneyline([bad])
    def test_unknown_outcome_availability_not_training(self):
        rows=[record(m.SPORTS[0],i) for i in range(150)]
        for r in rows[:20]:
            r['grade']['known_at']='2026-07-01T00:00:00Z'
            r['grade_sha256']=m.audit.sha256_json(r['grade'])
        self.assertEqual(m.paired_moneyline(rows)[0]['status'],'insufficient_paired_sample')
    def test_score_only_never_uses_cover_probability(self):
        r=item()
        l=ledger(r)
        rows=m.descriptive(l)
        self.assertEqual(len(rows),6)
        self.assertEqual(sum(x['unique_nontie_games'] for x in rows),1)
        self.assertTrue(all(x['paired_moneyline_records']==0 for x in rows))

    def test_capture_delta_no_new_and_no_performance(self):
        old=ledger(item())
        new=copy.deepcopy(old)
        report=m.capture_delta(old,new)
        self.assertEqual((report['new_forecasts'],report['new_grades']), (0,0))
        self.assertFalse(report['performance_evaluated'])

    def test_capture_delta_refuses_removed_or_modified_frozen_rows(self):
        old=ledger(item())
        with self.assertRaises(ValueError):m.capture_delta(old,ledger())
        new=copy.deepcopy(old)
        r=new['forecasts'][0]
        r['first_recorded_at']=(m.audit.timestamp(r['first_recorded_at'])+dt.timedelta(minutes=1)).isoformat()
        with self.assertRaises(ValueError):m.capture_delta(old,new)
        new=copy.deepcopy(old)
        r=new['forecasts'][0]
        r['grade']=None;r['grade_sha256']=None
        with self.assertRaises(ValueError):m.capture_delta(old,new)

    def test_capture_delta_new_grade_only(self):
        old=ledger(item(grade_present=False))
        old['updated_at']=(m.audit.timestamp(old['updated_at'])-dt.timedelta(hours=1)).isoformat()
        new=ledger(item())
        report=m.capture_delta(old,new)
        self.assertEqual((report['new_forecasts'],report['new_grades'],report['pending']),(0,1,0))

    def test_capture_delta_rejects_backfilled_capture(self):
        old=ledger(item())
        new=ledger(item(),item(eid='2'))
        with self.assertRaises(ValueError):m.capture_delta(old,new)

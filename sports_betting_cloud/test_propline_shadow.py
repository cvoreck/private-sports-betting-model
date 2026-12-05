import ast
import copy
import datetime as dt
import json
import logging
import math
from pathlib import Path
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import propline_odds as odds
import propline_shadow as p

NOW=dt.datetime(2026,12,4,14,tzinfo=dt.timezone.utc)
GAME=dict(sport_key=odds.SPORT,espn_id='123',regular_season=True,verification_source='espn',home_team='Boston Bruins',away_team='New York Rangers',commence_time='2026-12-05T01:00:00Z')
PRIMARY=dict(id='primary-id',home_team=GAME['home_team'],away_team=GAME['away_team'],commence_time=GAME['commence_time'],bookmakers=[])
MARKET=dict(key='h2h',last_update='2026-12-04T13:58:00Z',outcomes=[dict(name=GAME['home_team'],price=-120),dict(name=GAME['away_team'],price=110)])
EVENT=dict(id='42',sport_key='hockey_nhl',home_team=GAME['home_team'],away_team=GAME['away_team'],commence_time=GAME['commence_time'],bookmakers=[dict(key='draftkings',markets=[MARKET])])
VERSION='nhl-context-v3-fixture'


def functions_only(file, names, ns):
    """Use actual pure production functions, not module imports or main()."""
    tree=ast.parse(Path(__file__).with_name(file).read_text())
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    if {n.name for n in nodes}!=set(names): raise AssertionError('missing production function')
    exec(compile(ast.Module(body=nodes,type_ignores=[]),file,'exec'),ns)
    return ns


def policy():
    names=('american_break_even','expected_value','no_vig_probability','value_adjustment','rank_candidates')
    source=ast.parse(Path(__file__).with_name('daily_top5.py').read_text())
    consts=('MAX_POSITIVE_AMERICAN_ODDS','MIN_NEGATIVE_AMERICAN_ODDS','MODEL_WEIGHT','UNCERTAINTY_HAIRCUT_PP')
    ns=dict(math=math,logging=logging,json=json)
    for n in source.body:
        if isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Name) and n.targets[0].id in consts:
            ns[n.targets[0].id]=ast.literal_eval(n.value)
    if not set(consts)<=ns.keys(): raise AssertionError('missing production policy constants')
    return SimpleNamespace(**functions_only('daily_top5.py',names,ns))


def predictor(g,asof):
    trainer=functions_only('weekly_trainer.py',('nhl_features','sigmoid'),dict(math=math,MIN_PRIOR=5))
    engine=functions_only('prediction_engine.py',('trained_home_probability',),dict(nhl_features=trainer['nhl_features'],trained_sigmoid=trainer['sigmoid']))
    event={'competitions':[{'competitors':[{'homeAway':'home','team':{'id':'h'}},{'homeAway':'away','team':{'id':'a'}}]}]}
    history={'h':[(1,2,4,2,True,NOW-dt.timedelta(days=i)) for i in range(6,0,-1)],'a':[(0,-2,2,4,False,NOW-dt.timedelta(days=i)) for i in range(6,0,-1)]}
    prob=engine['trained_home_probability'](event,history,odds.SPORT,[.8,.1,.1,0,0,0,0],asof)
    return VERSION,prob


class TestShadow(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.db=str(Path(self.tmp.name)/'ledger.sqlite')
        self.store=p.Ledger(self.connect)
        with self.store.tx() as c: c.execute(p.SCHEMA)
        self.run=p.Run('run-1',True,True)
        self.store.open_day(self.run,NOW,1000,10,NOW)
        self.session=p.Session(self.store,self.run,lambda:NOW)
        self.used=10;self.calls=[]
        self.primary,self.game,self.event=copy.deepcopy((PRIMARY,GAME,EVENT))

    def connect(self): return sqlite3.connect(self.db,timeout=5)
    def transport(self,slot,cap):
        self.calls.append(slot);self.used+=1
        data=[self.event] if slot=='nhl_odds' else {'players':[]}
        return {'X-Daily-Limit':'1000','X-Daily-Used':str(self.used),'X-Daily-Remaining':str(1000-self.used)},json.dumps(data).encode()

    def delta(self): return self.session.nhl([self.primary],[self.game],self.transport)
    def shadow(self,delta=None,primary=None,model=predictor):
        return p.rehearse([self.primary] if primary is None else primary,self.delta() if delta is None else delta,[self.game],NOW,VERSION,model,policy())

    def test_shared_three_slots(self):
        self.delta();self.session.injuries('cbb_injuries',self.transport);self.session.injuries('cfb_injuries',self.transport)
        self.assertEqual(self.calls,['nhl_odds','cbb_injuries','cfb_injuries'])
        with self.assertRaises(p.Refused): self.session.injuries('cfb_injuries',self.transport)
        self.assertEqual(len(self.calls),3)
    def test_restart_cannot_reclaim(self):
        self.delta();again=p.Session(p.Ledger(self.connect),self.run,lambda:NOW)
        with self.assertRaises(p.Refused): again.nhl([self.primary],[self.game],self.transport)
        self.assertEqual(len(self.calls),1)
    def test_different_run_same_day(self):
        with self.assertRaises(p.Refused): self.store.open_day(p.Run('run-2',True,True),NOW,1000,10,NOW)
    def test_stale_snapshot(self):
        with self.assertRaises(p.Refused): self.store.claim(self.run,'nhl_odds',NOW+dt.timedelta(minutes=6))
    def test_disabled_run(self):
        with self.assertRaises(p.Refused): self.store.claim(p.Run('run-1'),'nhl_odds',NOW)
    def test_concurrent_claims(self):
        def claim(slot):
            try: p.Ledger(self.connect).claim(self.run,slot,NOW);return True
            except p.Refused: return False
        with ThreadPoolExecutor(max_workers=2) as pool: out=list(pool.map(claim,['nhl_odds','cbb_injuries']))
        self.assertEqual(sum(out),1)
    def test_inflight_survives_interruption(self):
        self.store.claim(self.run,'nhl_odds',NOW)
        with self.assertRaises(p.Refused): self.session.injuries('cfb_injuries',self.transport)
        self.assertEqual(self.calls,[])
    def test_transport_failure_blocks_all(self):
        bad=Mock(side_effect=OSError('fixture'))
        with self.assertRaises(p.Refused): self.session.nhl([self.primary],[self.game],bad)
        with self.assertRaises(p.Refused): self.session.injuries('cbb_injuries',self.transport)
        bad.assert_called_once();self.assertEqual(self.calls,[])
    def test_quota_regression_blocks(self):
        bad=Mock(return_value=({'X-Daily-Limit':'1000','X-Daily-Used':'10','X-Daily-Remaining':'990'},b'[]'))
        with self.assertRaises(p.Refused): self.session.nhl([self.primary],[self.game],bad)
        with self.assertRaises(p.Refused): self.session.injuries('cfb_injuries',self.transport)
    def test_bad_quota_arithmetic(self):
        bad=Mock(return_value=({'X-Daily-Limit':'1000','X-Daily-Used':'11','X-Daily-Remaining':'990'},b'[]'))
        with self.assertRaises(p.Refused): self.session.nhl([self.primary],[self.game],bad)
    def test_low_reserve(self):
        bad=Mock(return_value=({'X-Daily-Limit':'1000','X-Daily-Used':'899','X-Daily-Remaining':'101'},b'[]'))
        with self.assertRaises(p.Refused): self.session.nhl([self.primary],[self.game],bad)
    def test_oversized_response(self):
        bad=Mock(return_value=({},b'x'*(odds.MAX_RESPONSE+1)))
        with self.assertRaises(p.Refused): self.session.nhl([self.primary],[self.game],bad)
    def test_invalid_injuries_blocks_odds(self):
        with self.assertRaises(p.Refused): self.session.injuries('cbb_injuries',lambda *args: ({},b'[]'))
        with self.assertRaises(p.Refused): self.delta()
    def test_no_gap_no_charge(self):
        self.primary['bookmakers']=[dict(key=k,markets=[MARKET]) for k in odds.BOOKS]
        self.assertEqual(self.delta(),[]);self.assertEqual(self.calls,[])
    def test_real_model_seam_to_real_rank(self):
        out=self.shadow();self.assertEqual(len(out),1);self.assertEqual(out[0]['event_id'],'primary-id')
        self.assertEqual(out[0]['odds_source'],'PropLine');self.assertTrue(out[0]['shadow_only']);self.assertEqual(self.primary,PRIMARY)
        self.assertAlmostEqual(out[0]['prob'],predictor(self.game,odds.stamp(self.game['commence_time']))[1])
    def test_provider_only_shadow_namespace(self):
        d=self.session.nhl([],[self.game],self.transport);out=self.shadow(d,[])
        self.assertEqual(out[0]['event_id'],'espn:icehockey_nhl:123');self.assertTrue(out[0]['new_event']);self.assertTrue(out[0]['shadow_only'])
    def test_no_promoted_prediction_no_pick(self):
        self.assertEqual(self.shadow(model=lambda *args:None),[])
    def test_wrong_model_version_no_pick(self):
        self.assertEqual(self.shadow(model=lambda *args:('wrong',.9)),[])
    def test_primary_preserved_and_dedup(self):
        self.primary['bookmakers']=[dict(key='fanduel',title='FanDuel',markets=[copy.deepcopy(MARKET)])]
        saved=copy.deepcopy(self.primary);out=self.shadow();self.assertEqual(len(out),1);self.assertEqual(self.primary,saved)
        self.assertEqual(out[0]['odds_source'],'The Odds API')
    def test_conflicting_delta_refused(self):
        d=self.delta();self.primary['bookmakers']=copy.deepcopy(self.event['bookmakers'])
        with self.assertRaises(p.Refused): p.combined_events([self.primary],d)
    def test_stale_provider_does_not_enter_pipeline(self):
        self.event['bookmakers'][0]['markets'][0]['last_update']='2026-12-04T13:30:00Z'
        self.assertEqual(self.shadow(),[])
    def test_response_reserve_maintained_across_slots(self):
        self.used=897
        self.delta();self.session.injuries('cbb_injuries',self.transport);self.session.injuries('cfb_injuries',self.transport)
        self.assertEqual(self.used,900)
    def test_private_postgres_dialect(self):
        conn=Mock();p.Ledger(self.connect,'postgres').sql(conn,'SELECT used_n FROM propline_daily_budget WHERE utc_day=?',('day',))
        conn.execute.assert_called_once_with('SELECT used_n FROM sea_propline_internal.propline_daily_budget WHERE utc_day=%s',('day',))
    def test_outside_schedule_window(self):
        later=NOW+dt.timedelta(hours=2)
        with self.assertRaises(p.Refused): self.store.claim(self.run,'nhl_odds',later)
    def test_injury_then_low_quota_refuses_odds(self):
        self.used=898
        self.session.injuries('cfb_injuries',self.transport)
        with self.assertRaises(p.Refused): self.delta()
        self.assertEqual(self.calls,['cfb_injuries'])
    def test_response_after_utc_rollover_refused(self):
        day=self.store.claim(self.run,'nhl_odds',NOW)
        with self.assertRaises(p.Refused): self.store.finish(self.run,'nhl_odds',day,{'X-Daily-Limit':'1000','X-Daily-Used':'11','X-Daily-Remaining':'989'},NOW+dt.timedelta(days=1))
    def test_new_day_requires_new_authorization(self):
        later=NOW+dt.timedelta(days=1)
        with self.assertRaises(p.Refused): self.store.claim(self.run,'nhl_odds',later)
        new=p.Run('run-2',True,True);self.store.open_day(new,later,1000,0,later)
        self.store.claim(new,'nhl_odds',later)

if __name__=='__main__': unittest.main()

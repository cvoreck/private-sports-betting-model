"""Offline, fixed disposable PostgreSQL only; never use production credentials."""
import copy
import datetime as dt
import json
import os
import unittest
from pathlib import Path
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor

import propline_production as p
import propline_shadow as shadow
import propline_odds as odds
import propline_preflight as pre
from test_propline_preflight import fixture, HEADERS
from test_propline_odds import EVENT, PRIMARY, NOW

SHA='a'*40
def evidence(now=NOW,used=10,**kw):
    return p.Evidence(1000,used,now,**dict(authenticated=True,free_no_overage=True,
                other_clients_controlled=True,resources_ok=True,**kw))

def context(run='123'):
    env=dict(GITHUB_ACTIONS='true',GITHUB_REPOSITORY=pre.REPOSITORY,GITHUB_REF='refs/heads/main',
        GITHUB_WORKFLOW_REF=pre.REPOSITORY+'/'+p.WORKFLOW+'@refs/heads/main',
        GITHUB_WORKFLOW_SHA=SHA,GITHUB_SHA=SHA,GITHUB_EVENT_NAME='schedule',
        GITHUB_RUN_ATTEMPT='1',GITHUB_RUN_ID=run)
    meta=dict(id=int(run),head_sha=SHA,head_branch='main',path=p.WORKFLOW,event='schedule',
        run_attempt=1,status='in_progress',repository={'full_name':pre.REPOSITORY},
        head_repository={'full_name':pre.REPOSITORY})
    return env,meta

def inputs(now=NOW):
    primary=dict(copy.deepcopy(PRIMARY),sport_key=odds.SPORT)
    event=fixture()
    version='nhl-context-v3-fixture'
    preds={(primary['id'],team):dict(model_version=version,estimated_prob=prob,
                generated_at=now.isoformat()) for team,prob in ((primary['home_team'],.6),(primary['away_team'],.4))}
    return [primary],[event],version,preds

class TestProductionPreparation(unittest.TestCase):
    def test_authorize_and_manual_rejections(self):
        env,meta=context()
        self.assertTrue(p.authorize(env,meta,evidence(),NOW).first_scheduled)
        for key,value in [('GITHUB_EVENT_NAME','workflow_dispatch'),('GITHUB_RUN_ATTEMPT','2'),
                          ('GITHUB_WORKFLOW_REF','legacy'),('GITHUB_WORKFLOW_SHA','b'*40)]:
            with self.assertRaises(shadow.Refused):
                p.authorize(dict(env,**{key:value}),meta,evidence(),NOW)
        for e in (p.Evidence(1000,10,NOW),evidence(NOW-dt.timedelta(seconds=301)),evidence(used=898)):
            with self.assertRaises(shadow.Refused):
                p.authorize(env,meta,e,NOW)

    def test_existing_id_and_current_promoted_model_only(self):
        primary,board,version,preds=inputs()
        self.assertEqual(len(p.eligible_nhl(primary,board,version,preds,NOW)),1)
        self.assertEqual(p.eligible_nhl([],board,version,preds,NOW),[])
        self.assertEqual(p.eligible_nhl(primary,board,'nhl-research-candidate-20261130',preds,NOW),[])
        self.assertEqual(p.eligible_nhl(primary,board,version,{},NOW),[])
        self.assertEqual(p.eligible_nhl(primary,board,version,preds,NOW+dt.timedelta(hours=2)),[])
        board[0]['competitions'][0]['status']['type']['name']='STATUS_POSTPONED'
        self.assertEqual(p.eligible_nhl(primary,board,version,preds,NOW),[])

    def test_no_authorization_no_db_or_transport(self):
        env,meta=context();connect=Mock();send=Mock()
        self.assertIsNone(p.PreparedFallback.start(connect=connect,env=env,metadata=meta,
                        evidence=p.Evidence(1000,0,NOW),clock=lambda:NOW,send=send))
        connect.assert_not_called();send.assert_not_called()

    def test_all_fixed_paths_and_caps(self):
        for slot,path in p.PATHS.items():
            f=Mock();r=f.return_value.getresponse.return_value;r.status=200
            r.getheaders.return_value=HEADERS+[('Content-Length','2')]
            r.read1.side_effect=[b'[]',b'']
            self.assertEqual(p.transport(slot,shadow.CAPS[slot],'fixture',factory=f)[1],b'[]')
            self.assertEqual(f.return_value.request.call_args.args,('GET',path))
            f.return_value.request.assert_called_once()
            f.return_value.close.assert_called_once()
        f=Mock()
        with self.assertRaises(shadow.Refused):
            p.transport('nhl_odds',shadow.CAPS['nhl_odds']+1,'fixture',factory=f)
        f.assert_not_called()

@unittest.skipUnless(os.environ.get('PROPLINE_DISPOSABLE_PG')=='1','disposable CI only')
class TestProductionPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.pg=psycopg
        host='host=127.0.0.1 port=5432 connect_timeout=5 '
        admin=host+'dbname=propline_ci user=postgres password=fixture_admin'
        with psycopg.connect(admin,autocommit=True) as c:
            c.execute('CREATE DATABASE propline_production_ci')
        cls.admin=host+'dbname=propline_production_ci user=postgres password=fixture_admin'
        cls.dsn=host+'dbname=propline_production_ci user=production_fixture password=fixture_worker'
        with psycopg.connect(cls.admin,autocommit=True) as c:
            c.execute(Path(__file__).with_name('propline_production_budget.sql').read_text())
            c.execute("CREATE ROLE production_fixture LOGIN PASSWORD 'fixture_worker'")
            c.execute('GRANT sea_propline_budget_worker TO production_fixture')
        cls.connect=lambda self: psycopg.connect(self.dsn)
    def open(self,offset,run='123',used=10):
        now=NOW+dt.timedelta(days=offset);env,meta=context(run)
        ledger=p.PersistentLedger(self.connect)
        auth=p.authorize(env,meta,evidence(now,used),now)
        ledger.open_day(auth,now,1000,used,now)
        return ledger,auth,now
    def test_cross_process_claim_and_second_run(self):
        ledger,run,now=self.open(0)
        def claim(slot):
            try:
                p.PersistentLedger(self.connect).claim(run,slot,now);return slot
            except shadow.Refused:return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            winners=[x for x in pool.map(claim,['nhl_odds','cbb_injuries']) if x]
        self.assertEqual(len(winners),1)
        ledger.finish(run,winners[0],now.date().isoformat(),dict(HEADERS),now)
        with self.assertRaises(shadow.Refused):
            p.PersistentLedger(self.connect).claim(run,winners[0],now)
        with self.assertRaises(shadow.Refused):self.open(0,'456')
    def test_mismatch_blocks_other_slots(self):
        ledger,run,now=self.open(1)
        session=shadow.Session(ledger,run,lambda:now)
        bad=Mock(return_value=({'X-Daily-Limit':'1000','X-Daily-Used':'12','X-Daily-Remaining':'988'},b'{"players":[]}'))
        with self.assertRaises(shadow.Refused):session.injuries('cbb_injuries',bad)
        with self.assertRaises(shadow.Refused):session.injuries('cfb_injuries',bad)
        bad.assert_called_once()
    def test_shared_three_slots_and_privileges(self):
        ledger,run,now=self.open(2)
        session=shadow.Session(ledger,run,lambda:now)
        used=10
        def send(slot,cap):
            nonlocal used
            used+=1
            return {'X-Daily-Limit':'1000','X-Daily-Used':str(used),'X-Daily-Remaining':str(1000-used)},b'{"players":[]}' if slot!='nhl_odds' else b'[]'
        session.request('nhl_odds',send,lambda h,b:[])
        session.injuries('cbb_injuries',send)
        session.injuries('cfb_injuries',send)
        self.assertEqual(used,13)
        with self.connect() as c:
            self.assertEqual(c.execute("""SELECT has_schema_privilege(current_user,'sea_propline_internal','CREATE'),
                has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','DELETE'),
                has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','SELECT')""").fetchone(),(False,False,True))
    def test_prepared_caller_preserves_primary_and_skips_no_model(self):
        ledger,run,now=self.open(3)
        primary,board,version,preds=inputs(now)
        start=(now+dt.timedelta(hours=11)).isoformat()
        primary[0]['commence_time']=start;board[0]['date']=start
        secondary=copy.deepcopy(EVENT);secondary['commence_time']=start
        secondary['bookmakers'][0]['markets'][0]['last_update']=now.isoformat()
        send=Mock(return_value=(dict(HEADERS),json.dumps([secondary]).encode()))
        caller=p.PreparedFallback(ledger,run,lambda:now,send)
        original=copy.deepcopy(primary)
        self.assertEqual(caller.nhl_delta(primary,board,version,{}),[])
        send.assert_not_called()
        delta=caller.nhl_delta(primary,board,version,preds)
        self.assertEqual(len(delta),1)
        self.assertEqual(delta[0]['id'],primary[0]['id'])
        self.assertFalse(delta[0]['new_event'])
        self.assertEqual(delta[0]['bookmakers'][0]['markets'][0]['source'],'propline')
        self.assertEqual(primary,original)
        send.assert_called_once()
        self.assertEqual(caller.nhl_delta(primary,board,version,preds),[])
        send.assert_called_once()

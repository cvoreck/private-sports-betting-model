import copy
import datetime as dt
import json
import os
import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import propline_odds as odds
import propline_shadow as shadow
import propline_preflight as p
from test_propline_shadow import NOW, PRIMARY, EVENT, VERSION, policy, predictor, functions_only

SHA='a'*40
CONTEXT=p.Context(p.REPOSITORY,p.WORKFLOW,p.ENVIRONMENT,SHA,'123','workflow_dispatch',1)
APPROVAL=p.Approval(SHA,'123',NOW.date().isoformat(),True,True,True,True)
HEADERS=[('X-Daily-Limit','1000'),('X-Daily-Used','11'),('X-Daily-Remaining','989')]


def fixture(final=False):
    state={'state':'post' if final else 'pre','completed':final,'name':'STATUS_FINAL' if final else 'STATUS_SCHEDULED'}
    return dict(id='123',season={'type':2},date='2026-12-05T01:00:00Z',
        competitions=[dict(status={'type':state},competitors=[
            dict(homeAway='home',score='4',team={'id':'h','displayName':'Boston Bruins'}),
            dict(homeAway='away',score='2',team={'id':'a','displayName':'New York Rangers'})])])


class TestPreflight(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        db=str(Path(self.temp.name)/'ledger')
        self.ledger=shadow.Ledger(lambda:sqlite3.connect(db,timeout=5))
        with self.ledger.tx() as c:c.execute(shadow.SCHEMA)
        self.primary=[copy.deepcopy(PRIMARY)]
        self.events=[fixture()]
        self.transport=Mock(return_value=(dict(HEADERS),json.dumps([EVENT]).encode()))

    def run_shadow(self,**overrides):
        args=dict(context=CONTEXT,approval=APPROVAL,ledger=self.ledger,clock=lambda:NOW,
                  quota=(1000,10,NOW),primary=self.primary,espn_events=self.events,
                  promoted_version=VERSION,predict=predictor,policy=policy(),transport=self.transport)
        args.update(overrides)
        return p.run_shadow(**args)

    def test_verified_provider_only_pick_and_source(self):
        result=self.run_shadow(primary=[])
        self.assertEqual(result['status'],'shadow_only')
        self.assertEqual(result['requests'],1)
        self.assertEqual(len(result['picks']),1)
        pick=result['picks'][0]
        self.assertEqual(pick['event_id'],'espn:icehockey_nhl:123')
        self.assertTrue(pick['shadow_only'])
        self.assertEqual(pick['odds_source'],'PropLine')
        self.assertEqual(result['identities'][0]['home_team_id'],'h')
        self.transport.assert_called_once()

    def test_existing_id_preserved(self):
        result=self.run_shadow()
        self.assertEqual(result['picks'][0]['event_id'],'primary-id')
        self.assertEqual(self.primary,[PRIMARY])

    def test_default_denied(self):
        with self.assertRaises(shadow.Refused):
            self.run_shadow(approval=p.Approval(SHA,'123',NOW.date().isoformat()))
        self.transport.assert_not_called()

    def test_wrong_run_commit_retry_or_environment(self):
        from dataclasses import replace
        for changes in ({'run_id':'124'},{'attempt':2},{'commit':'b'*40},
                        {'environment':'sea-archive'},{'event':'schedule'}):
            with self.subTest(changes=changes), self.assertRaises(shadow.Refused):
                self.run_shadow(context=replace(CONTEXT,**changes))
        self.transport.assert_not_called()

    def test_no_gap_no_request(self):
        self.primary[0]['bookmakers']=[{'key':k,'markets':[{'key':'h2h'}]} for k in odds.BOOKS]
        self.assertEqual(self.run_shadow()['status'],'no_gap')
        self.transport.assert_not_called()

    def test_stale_quota_no_request(self):
        with self.assertRaises(shadow.Refused):
            self.run_shadow(quota=(1000,10,NOW-dt.timedelta(minutes=6)))
        self.transport.assert_not_called()

    def test_same_run_second_attempt_denied(self):
        self.run_shadow()
        self.assertEqual(self.run_shadow()['status'],'optional_stopped')
        self.transport.assert_called_once()

    def test_manual_injury_claim_denied(self):
        run=p.authorize(CONTEXT,APPROVAL,NOW)
        self.ledger.open_day(run,NOW,1000,10,NOW)
        with self.assertRaises(shadow.Refused):
            self.ledger.claim(run,'cbb_injuries',NOW)

    def test_transport_failure_no_retry(self):
        self.transport.side_effect=OSError('fixture')
        self.assertEqual(self.run_shadow()['status'],'optional_stopped')
        with self.assertRaises(shadow.Refused):self.run_shadow()
        self.transport.assert_called_once()

    def test_duplicate_or_nonregular_board_no_request(self):
        self.events.append(copy.deepcopy(self.events[0]))
        self.assertEqual(self.run_shadow()['status'],'no_gap')
        self.events=[fixture()]
        self.events[0]['season']['type']=1
        self.assertEqual(self.run_shadow()['status'],'no_gap')
        self.transport.assert_not_called()

    def test_settlement_exact_espn_identity(self):
        r=self.run_shadow(primary=[])
        pick,identity=r['picks'][0],r['identities'][0]
        settlement=SimpleNamespace(**functions_only('settle_picks.py',
             ('norm','teams_and_scores','grade_pick'),dict(re=re)))
        later=NOW+dt.timedelta(days=1)
        f=fixture(True)
        expected='Win' if pick['selection']=='Boston Bruins' else 'Loss'
        self.assertEqual(p.grade_shadow(pick,identity,[f],later,settlement),expected)
        for changed in ('wrong_id','wrong_team','wrong_date','not_final','tie','duplicate'):
            event=copy.deepcopy(f)
            finals=[event]
            if changed=='wrong_id':event['id']='999'
            elif changed=='wrong_team':event['competitions'][0]['competitors'][0]['team']['id']='wrong'
            elif changed=='wrong_date':event['date']='2026-12-06T01:00:00Z'
            elif changed=='not_final':event=fixture(False);finals=[event]
            elif changed=='tie':event['competitions'][0]['competitors'][0]['score']='2'
            elif changed=='duplicate':finals.append(copy.deepcopy(event))
            with self.subTest(changed=changed):
                self.assertIsNone(p.grade_shadow(pick,identity,finals,later,settlement))


class TestTransport(unittest.TestCase):
    def call(self,headers=None,body=None,status=200,cap=8):
        r=Mock(status=status)
        r.getheaders.return_value=HEADERS if headers is None else headers
        r.read1.side_effect=[b'[]',b''] if body is None else body
        factory=Mock()
        factory.return_value.getresponse.return_value=r
        return r,factory,lambda:p.bounded_transport('nhl_odds',cap,'fixture',connection_factory=factory)

    def test_one_fixed_request(self):
        r,f,call=self.call(headers=HEADERS+[('Content-Length','2')])
        self.assertEqual(call()[1],b'[]')
        self.assertEqual(f.call_args.args,(odds.HOST,))
        self.assertEqual(f.return_value.request.call_args.args,('GET',odds.PATH))
        f.return_value.request.assert_called_once()
        f.return_value.close.assert_called_once()

    def test_reject_headers_before_body(self):
        for headers in (HEADERS+[('Content-Length','9')],
                        HEADERS+[('Content-Encoding','gzip')],
                        HEADERS+[('X-DAILY-USED','12')],
                        HEADERS+[('Content-Length','2'),('Transfer-Encoding','chunked')],[]):
            r,f,call=self.call(headers=headers)
            with self.subTest(headers=headers),self.assertRaises(shadow.Refused):call()
            r.read1.assert_not_called()
            f.return_value.close.assert_called_once()

    def test_no_redirect_or_retry(self):
        for status in (301,401,429,500):
            r,f,call=self.call(status=status)
            with self.assertRaises(shadow.Refused):call()
            f.return_value.request.assert_called_once()
            r.read1.assert_not_called()

    def test_unknown_length_overflow(self):
        r,f,call=self.call(body=[b'12345678',b'9'])
        with self.assertRaises(shadow.Refused):call()
        self.assertEqual(r.read1.call_args_list[-1].args,(1,))

    def test_truncation(self):
        r,f,call=self.call(headers=HEADERS+[('Content-Length','4')])
        with self.assertRaises(shadow.Refused):call()

    def test_timeout(self):
        r,f,call=self.call(body=[TimeoutError('fixture')])
        with self.assertRaises(shadow.Refused):call()
        f.return_value.request.assert_called_once()
        f.return_value.close.assert_called_once()


@unittest.skipUnless(os.environ.get('PROPLINE_DISPOSABLE_PG')=='1','requires disposable CI PostgreSQL')
class TestPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.psycopg=psycopg
        # Fixed loopback fixture only. Never read DATABASE_URL or a secret.
        cls.admin='host=127.0.0.1 port=5432 dbname=propline_ci user=postgres password=fixture_admin connect_timeout=5'
        cls.dsn='host=127.0.0.1 port=5432 dbname=propline_ci user=propline_fixture password=fixture_worker connect_timeout=5'
        with psycopg.connect(cls.admin) as c:
            c.execute("CREATE ROLE propline_fixture LOGIN PASSWORD 'fixture_worker'")
            c.execute('CREATE SCHEMA sea_propline_internal')
            c.execute(shadow.SCHEMA.replace('propline_daily_budget','sea_propline_internal.propline_daily_budget'))
            c.execute('REVOKE ALL ON SCHEMA sea_propline_internal FROM PUBLIC')
            c.execute('GRANT USAGE ON SCHEMA sea_propline_internal TO propline_fixture')
            c.execute('GRANT SELECT,INSERT,UPDATE ON sea_propline_internal.propline_daily_budget TO propline_fixture')
        cls.ledger=shadow.Ledger(lambda:psycopg.connect(cls.dsn),dialect='postgres')

    def open(self,offset=0):
        now=NOW+dt.timedelta(days=offset)
        run=shadow.Run('pg-'+str(offset),True,True)
        self.ledger.open_day(run,now,1000,10,now)
        return run,now

    def test_real_postgres_atomic_claim_and_restart(self):
        run,now=self.open(0)
        def claim(slot):
            try:self.ledger.claim(run,slot,now);return slot
            except shadow.Refused:return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            winners=[x for x in pool.map(claim,['nhl_odds','cbb_injuries']) if x]
        self.assertEqual(len(winners),1)
        self.ledger.finish(run,winners[0],now.date().isoformat(),dict(HEADERS),now)
        with self.assertRaises(shadow.Refused):
            shadow.Ledger(lambda:self.psycopg.connect(self.dsn),'postgres').claim(run,winners[0],now)
        with self.assertRaises(shadow.Refused):
            self.ledger.open_day(shadow.Run('other',True,True),now,1000,11,now)

    def test_real_postgres_inflight_and_failure(self):
        run,now=self.open(1)
        bad=Mock(side_effect=OSError('fixture'))
        session=shadow.Session(self.ledger,run,lambda:now)
        with self.assertRaises(shadow.Refused):session.injuries('cbb_injuries',bad)
        with self.assertRaises(shadow.Refused):session.injuries('cfb_injuries',bad)
        bad.assert_called_once()

    def test_real_postgres_worker_privileges(self):
        with self.psycopg.connect(self.dsn) as c:
            result=c.execute("""SELECT
                has_schema_privilege(current_user,'sea_propline_internal','CREATE'),
                has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','DELETE'),
                has_table_privilege(current_user,'sea_propline_internal.propline_daily_budget','SELECT')""").fetchone()
        self.assertEqual(result,(False,False,True))

    def test_real_postgres_manual_gate(self):
        now=NOW+dt.timedelta(days=2)
        run=shadow.Run('manual-pg',approved=True,manual_shadow=True)
        self.ledger.open_day(run,now,1000,10,now)
        with self.assertRaises(shadow.Refused):self.ledger.claim(run,'cfb_injuries',now)
        self.ledger.claim(run,'nhl_odds',now)
        with self.assertRaises(shadow.Refused):self.ledger.claim(run,'nhl_odds',now)


if __name__=='__main__':unittest.main()

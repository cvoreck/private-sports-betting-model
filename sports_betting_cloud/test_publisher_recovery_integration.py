"""Disposable service only: test exact collector claim, recovery YAML, and quota."""
import ast
import datetime as dt
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch, Mock
from concurrent.futures import ThreadPoolExecutor

import psycopg
import yaml
import historical_collector as collector

DSN = 'postgresql://sea_fixture:fixture_only@127.0.0.1:5432/sea_recovery_ci'
DAY = '2026-12-09'
NOW = dt.datetime(2026,12,9,15,45,tzinfo=dt.timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


class Frozen(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


class DisposableClaimTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get('SEA_DISPOSABLE_PG') != '1' or os.environ.get('DATABASE_URL') or os.environ.get('ODDS_API_KEY') or os.environ.get('PROPLINE_API_KEY'):
            raise RuntimeError('Refusing nonfixture test environment')
        with psycopg.connect(DSN,connect_timeout=5) as c:
            name = c.execute('select current_database()').fetchone()[0]
            if name != 'sea_recovery_ci':
                raise RuntimeError('Wrong database')
            c.execute(collector.SCHEMA)
            print('Disposable PostgreSQL version:',c.execute('show server_version').fetchone()[0],flush=True)

    def setUp(self):
        with psycopg.connect(DSN) as c:
            c.execute('TRUNCATE historical_collection_runs, historical_snapshots')

    def run_collector(self):
        collector.main()

    def row(self):
        with psycopg.connect(DSN) as c:
            return c.execute('SELECT status FROM historical_collection_runs WHERE run_date=%s::date',(DAY,)).fetchone()

    def stub_env(self):
        return patch.dict(os.environ,{'DATABASE_URL':DSN,'GITHUB_EVENT_NAME':'schedule','SEA_COLLECTION_DAY':DAY,'ODDS_API_KEY':'','PROPLINE_API_KEY':''})

    def test_atomic_two_collectors_one_vendor_entry(self):
        entered=[]; lock=threading.Lock(); barrier=threading.Barrier(2)
        def archive(*args):
            with lock: entered.append(1)
        def worker():
            barrier.wait(timeout=5)
            try:self.run_collector(); return 'completed'
            except RuntimeError as exc:
                if 'already claimed' not in str(exc): raise
                return 'refused'
        with self.stub_env(), patch.object(collector,'datetime',Frozen), patch.object(collector,'archive_espn',side_effect=archive), patch.object(collector,'archive_odds') as odds:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(lambda _:worker(),range(2)))
        self.assertCountEqual(results,['completed','refused'])
        self.assertEqual(len(entered),1); self.assertEqual(odds.call_count,1)
        self.assertEqual(self.row(),('completed',))

    def test_crash_after_claim_commit_blocks_replay(self):
        child = """
import datetime as dt, os
import historical_collector as c
class Frozen(dt.datetime):
    @classmethod
    def now(cls,tz=None):
        v=dt.datetime(2026,12,9,15,45,tzinfo=dt.timezone.utc)
        return v.astimezone(tz) if tz is not None else v.replace(tzinfo=None)
c.datetime=Frozen
c.archive_espn=lambda *a:os._exit(77)
c.archive_odds=lambda *a:os._exit(78)
c.main()
"""
        with self.stub_env():
            result=subprocess.run([sys.executable,'-c',child],cwd=str(Path(__file__).resolve().parent),timeout=15,check=False)
        self.assertEqual(result.returncode,77)
        self.assertEqual(self.row(),('running',))
        with self.stub_env(),patch.object(collector,'datetime',Frozen),patch.object(collector,'archive_espn') as espn,patch.object(collector,'archive_odds') as odds:
            with self.assertRaisesRegex(RuntimeError,'already claimed'):self.run_collector()
            espn.assert_not_called(); odds.assert_not_called()

    def test_crash_before_commit_rolls_back(self):
        # Extract exact claim statement from the actual collector, then kill the
        # connection before commit. The collector does not invoke vendor I/O before commit.
        tree=ast.parse(Path(collector.__file__).read_text())
        claim=next(n.value for n in ast.walk(tree) if isinstance(n,ast.Constant) and isinstance(n.value,str) and 'ON CONFLICT(run_date) DO NOTHING RETURNING run_date' in n.value)
        child="import psycopg,os,datetime as dt; c=psycopg.connect("+repr(DSN)+"); assert c.execute("+repr(claim)+",("+repr(DAY)+",dt.datetime.now(dt.timezone.utc))).fetchone(); os._exit(76)"
        result=subprocess.run([sys.executable,'-c',child],timeout=15,check=False)
        self.assertEqual(result.returncode,76)
        self.assertIsNone(self.row())
        with self.stub_env(),patch.object(collector,'datetime',Frozen),patch.object(collector,'archive_espn') as espn,patch.object(collector,'archive_odds') as odds:
            self.run_collector(); espn.assert_called_once(); odds.assert_called_once()
        self.assertEqual(self.row(),('completed',))

    def test_every_existing_status_blocks_replay(self):
        for status in ('running','failed','partial','completed'):
            with self.subTest(status=status):
                with psycopg.connect(DSN) as c:
                    c.execute('TRUNCATE historical_collection_runs')
                    c.execute('INSERT INTO historical_collection_runs(run_date,started_at,status) VALUES(%s,%s,%s)',(DAY,NOW,status))
                with self.stub_env(),patch.object(collector,'datetime',Frozen),patch.object(collector,'archive_espn') as espn,patch.object(collector,'archive_odds') as odds:
                    with self.assertRaisesRegex(RuntimeError,'already claimed'):self.run_collector()
                    espn.assert_not_called(); odds.assert_not_called()
                self.assertEqual(self.row(),(status,))

    def test_wrong_day_refuses_before_connection(self):
        with self.stub_env(),patch.dict(os.environ,{'SEA_COLLECTION_DAY':'2026-12-08'}),patch.object(collector,'datetime',Frozen),patch.object(collector.psycopg,'connect') as conn:
            with self.assertRaisesRegex(RuntimeError,'window or approved day'): self.run_collector()
            conn.assert_not_called()


class QuotaTests(unittest.TestCase):
    def run_fixture(self,header,probe='500',now=NOW,boards=None,seen_params=None):
        requests=[]
        def get(url,params):
            if url.endswith('/v4/sports/'):
                return Mock(headers={'x-requests-remaining':probe})
            if 'scoreboard' in url:
                if seen_params is not None: seen_params.append((url,params))
                events = boards(url,params) if boards else [{'date':(now+dt.timedelta(hours=1)).isoformat(),'status':{'type':{'completed':False,'state':'pre'}}}]
                return Mock(**{'json.return_value':{'events':events}})
            if url.endswith('/odds/'):
                requests.append(url)
                return Mock(headers={} if header is None else {'x-requests-remaining':header,'x-requests-last':'3'},**{'json.return_value':[]})
            raise AssertionError(url)
        conn=Mock();conn.execute.return_value.fetchone.return_value=None
        with patch.dict(os.environ,{'ODDS_API_KEY':'fixture-not-a-secret','ODDS_DAILY_BUDGET':'16','ODDS_MONTHLY_LIMIT':'500','ODDS_MONTHLY_RESERVE':'50','ODDS_RESET_DAY':'1','ODDS_CONFIRMED_REMAINING':''}),patch.object(collector,'get',side_effect=get),patch.object(collector,'store'):
            collector.archive_odds(conn,now,{'odds_events':0,'errors':[]})
        return len(requests)
    def test_missing_header_stops(self): self.assertEqual(self.run_fixture(None),1)
    def test_malformed_header_stops(self): self.assertEqual(self.run_fixture('invalid'),1)
    def test_low_reserve_stops(self): self.assertEqual(self.run_fixture('50'),1)
    def test_unverified_probe_refuses(self): self.assertEqual(self.run_fixture('499',probe='invalid'),0)
    def test_tomorrow_only_no_charged_requests(self):
        boards=lambda url,params:[{'date':(NOW+dt.timedelta(days=1)).isoformat(),'status':{'type':{'completed':False,'state':'pre'}}}]
        self.assertEqual(self.run_fixture('470',boards=boards),0)
    def test_same_day_late_start_on_adjacent_scoreboard_and_cbb_full_groups(self):
        seen=[]
        def boards(url,params):
            if 'mens-college-basketball' in url and params['dates']=='20261210':
                return [{'date':'2026-12-10T07:30:00Z','status':{'type':{'completed':False,'state':'pre'}}}]
            return []
        self.assertEqual(self.run_fixture('470',boards=boards,seen_params=seen),1)
        self.assertTrue(all(p['groups']=='50' and p['limit']==500 for u,p in seen if 'mens-college-basketball' in u))
    def test_upcoming_gate_rejects_invalid_completed_postponed_and_started(self):
        cases=[{}, {'date':'2026-12-09T17:00:00'}, {'date':'2026-12-09T14:00:00Z'}, {'date':'2026-12-10T09:00:00Z'}]
        for e in cases:
            e['status']={'type':{'completed':False,'state':'pre'}}
            self.assertFalse(collector.is_same_day_upcoming(e,NOW))
        for status in [{'completed':True},{'completed':False,'state':'in'},{'completed':False,'name':'STATUS_POSTPONED'}]:
            self.assertFalse(collector.is_same_day_upcoming({'date':'2026-12-09T20:00:00Z','status':{'type':status}},NOW))
    def test_daily_cap(self):
        now=dt.datetime(2026,12,29,15,45,tzinfo=dt.timezone.utc)
        self.assertLessEqual(self.run_fixture('480',now=now)*3,16)
        self.assertGreater(self.run_fixture('480',now=now),0)


class WorkflowTests(unittest.TestCase):
    def test_yaml_parse_and_semantics(self):
        w=yaml.load((ROOT/'.github/workflows/daily-top5.yml').read_text(),Loader=yaml.BaseLoader)
        self.assertEqual(w['on']['schedule'],[{'cron':'7 13 * * *'},{'cron':'7 14 * * *'},{'cron':'37 14 * * *'},{'cron':'37 15 * * *'}])
        self.assertEqual(w['on']['issue_comment'],{'types':['created']})
        j=w['jobs']['publish']
        self.assertEqual(j['if'], "github.event_name == 'workflow_dispatch' || (github.event_name == 'issue_comment' && github.actor == 'cvoreck' && github.event.comment.user.login == 'cvoreck' && github.event.comment.author_association == 'OWNER' && github.event.issue.number == 54 && github.event.issue.pull_request && (github.event.comment.body == 'SEA_PUBLISHER_PROBE' || startsWith(github.event.comment.body, 'SEA_PUBLISHER_RUN '))) || (github.event_name == 'schedule' && (github.event.schedule == '7 13 * * *' || github.event.schedule == '7 14 * * *' || ((github.event.schedule == '37 14 * * *' || github.event.schedule == '37 15 * * *') && (vars.SEA_PUBLISHER_RECOVERY_ENABLED == '' || vars.SEA_PUBLISHER_RECOVERY_ENABLED == 'true'))))")
        self.assertEqual(j['concurrency'],{'group':'sports-edge-daily-top5','cancel-in-progress':'false'})
        self.assertEqual(w['permissions'],{'contents':'read','actions':'read'})
        steps={s['name']:s for s in j['steps']}
        gate=steps['Check Pacific schedule and skip existing card']
        self.assertEqual(gate['env']['SEA_PUBLISHER_RECOVERY_ENABLED'], "${{ vars.SEA_PUBLISHER_RECOVERY_ENABLED || 'true' }}")
        c=steps['Archive historical game, player and market data']
        self.assertEqual(c['if'],"steps.gate.outputs.collect == 'true'")
        self.assertEqual(c['env']['ODDS_DAILY_BUDGET'],'16')
        self.assertEqual(c['env']['ODDS_MONTHLY_RESERVE'],'50')
        self.assertEqual(c['env']['ODDS_MONTHLY_LIMIT'],'500')
        self.assertEqual(c['env']['MAX_PROP_EVENT_REQUESTS'],'0')
        self.assertEqual(steps['Publish Top 5 once']['env']['PROPLINE_API_KEY'],'')
        self.assertEqual(steps['Settle unresolved picks from previous days (ESPN only)']['if'],"steps.gate.outputs.settle == 'true'")

if __name__=='__main__': unittest.main()

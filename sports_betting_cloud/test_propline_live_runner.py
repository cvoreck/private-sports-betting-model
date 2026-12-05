import copy
import datetime as dt
import hashlib
import json
import os
import unittest
from pathlib import Path
from unittest.mock import Mock
from dataclasses import replace

import propline_odds as odds
import propline_preflight as pre
import propline_shadow as shadow
import propline_live_runner as live
from test_propline_preflight import fixture, HEADERS
from test_propline_shadow import NOW, PRIMARY, EVENT, VERSION

SHA='a'*40
FEATURES=['intercept','win_rate_diff_last10','margin_diff_last10_scaled',
          'home_away_win_rate_diff_last10','goals_for_diff_last10_scaled',
          'goals_against_diff_last10_scaled','rest_days_diff_scaled']


def bundle(now=NOW):
    event=fixture()
    event['date']=(now+dt.timedelta(hours=3)).isoformat()
    primary=dict(copy.deepcopy(PRIMARY),sport_key=odds.SPORT,commence_time=event['date'])
    return dict(source=live.SOURCE,exported_at=now.isoformat(),
        pacific_day=now.astimezone(odds.PT).date().isoformat(),
        cache_at=now.isoformat(),cache_present=True,primary=[primary],espn_events=[event],
        model=dict(sport=odds.SPORT,version=VERSION,trained_at=(now-dt.timedelta(days=1)).isoformat(),
            coefficients=dict(weights=[.8,.1,.1,0,0,0,0],features=FEATURES,margin_scale=2.5)),
        history=[dict(event_id=str(i),played_at=(now-dt.timedelta(days=i)).isoformat(),
            home_team_id='h',away_team_id='a',home_score=4,away_score=2) for i in range(1,7)])


class TestLiveRunner(unittest.TestCase):
    def setUp(self):
        self.b=bundle()
        self.env=dict(GITHUB_ACTIONS='true',GITHUB_REPOSITORY=pre.REPOSITORY,
            GITHUB_SERVER_URL='https://github.com',GITHUB_API_URL='https://api.github.com',
            GITHUB_REF=live.REF,GITHUB_WORKFLOW_REF=pre.REPOSITORY+'/'+pre.WORKFLOW+'@'+live.REF,
            GITHUB_WORKFLOW_SHA=SHA,GITHUB_SHA=SHA,GITHUB_ACTOR=live.REVIEWER,
            GITHUB_ACTOR_ID=str(live.REVIEWER_ID),GITHUB_EVENT_NAME='workflow_dispatch',
            GITHUB_RUN_ATTEMPT='1',GITHUB_RUN_ID='123',SEA_NHL_SHADOW_KEY='fixture-only',
            SEA_SHADOW_GH_TOKEN='fixture-only')
        self.meta=dict(id=123,head_sha=SHA,head_branch='main',event='workflow_dispatch',
            run_attempt=1,status='in_progress',path=pre.WORKFLOW,
            head_repository=dict(full_name=pre.REPOSITORY),
            repository=dict(full_name=pre.REPOSITORY,private=False),
            actor=dict(id=live.REVIEWER_ID),triggering_actor=dict(id=live.REVIEWER_ID))
        self.review=[dict(state='approved',environments=[dict(name=pre.ENVIRONMENT)],
            user=dict(login=live.REVIEWER,id=live.REVIEWER_ID),comment='')]
        self.get=Mock(side_effect=lambda path,token:
            self.review if path.endswith('/approvals') else self.meta)
        secondary=copy.deepcopy(EVENT)
        secondary['commence_time']=self.b['espn_events'][0]['date']
        self.transport=Mock(return_value=(dict(HEADERS),json.dumps([secondary]).encode()))
        self.bind()

    def bind(self,at=NOW,used=10):
        raw=json.dumps(self.b,separators=(',',':'))
        self.env['SEA_NHL_SHADOW_INPUT_JSON']=raw
        digest=hashlib.sha256(raw.encode()).hexdigest()
        self.review[0]['comment']=f'SEA_NHL_SHADOW_V1 {SHA} 123 {NOW.date()} 1000 {used} {at.isoformat()} {digest} FREE_NO_OVERAGE RESOURCES_OK OTHER_CLIENTS_CONTROLLED'

    def execute(self):
        return live.execute(self.env,clock=lambda:NOW,get=self.get,transport=self.transport)

    def test_approved_full_path(self):
        r=self.execute()
        self.assertEqual((r['status'],r['requests'],r['accepted_events'],r['accepted_moneylines']),
                         ('shadow_only',1,1,1))
        self.assertEqual((r['quota_before'],r['quota_after']),(990,989))
        self.assertEqual(r['shadow_selections'],1)
        self.assertNotIn('picks',r)
        self.assertNotIn('fixture-only',json.dumps(r))
        self.transport.assert_called_once()
        self.assertEqual(self.get.call_count,2)

    def test_runtime_identity_fails_before_api(self):
        for k,v in [('GITHUB_RUN_ATTEMPT','2'),('GITHUB_REF','refs/heads/other'),
                    ('GITHUB_ACTOR_ID','0'),('GITHUB_WORKFLOW_SHA','b'*40)]:
            with self.subTest(k=k):
                old=self.env[k];self.env[k]=v
                with self.assertRaises(shadow.Refused):self.execute()
                self.env[k]=old
        self.get.assert_not_called()
        self.transport.assert_not_called()

    def test_metadata_mismatch(self):
        self.meta['head_sha']='b'*40
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_wrong_reviewer(self):
        self.review[0]['user']['id']=1
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_missing_review(self):
        self.review=[]
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_multiple_reviews(self):
        self.review.append(copy.deepcopy(self.review[0]))
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_unbound_comment(self):
        self.review[0]['comment']='approve'
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_stale_quota_and_low_reserve(self):
        self.bind(at=NOW-dt.timedelta(minutes=6))
        with self.assertRaises(shadow.Refused):self.execute()
        self.bind(used=898)
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_changed_handoff_digest(self):
        self.env['SEA_NHL_SHADOW_INPUT_JSON']=json.dumps(self.b,indent=2)
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_missing_model_or_history_no_request(self):
        self.b['history']=[]
        self.bind()
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_stale_handoff(self):
        self.b['exported_at']=(NOW-dt.timedelta(minutes=11)).isoformat()
        self.bind()
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()

    def test_no_gap(self):
        self.b['primary'][0]['bookmakers']=[dict(key=k,markets=[dict(key='h2h')]) for k in odds.BOOKS]
        self.bind()
        self.assertEqual(self.execute()['requests'],0)
        self.transport.assert_not_called()

    def test_transport_failure_no_retry(self):
        self.transport.side_effect=OSError('sensitive fixture')
        result=self.execute()
        self.assertEqual((result['requests'],result['status']),(1,'optional_stopped'))
        self.transport.assert_called_once()

    def test_no_secret(self):
        self.env['SEA_NHL_SHADOW_KEY']=''
        with self.assertRaises(shadow.Refused):self.execute()
        self.get.assert_not_called()
        self.transport.assert_not_called()

    def test_strict_duplicate_json(self):
        self.env['SEA_NHL_SHADOW_INPUT_JSON']='{"source":"a","source":"b"}'
        with self.assertRaises(shadow.Refused):self.execute()
        self.transport.assert_not_called()


@unittest.skipUnless(os.environ.get('PROPLINE_DISPOSABLE_PG')=='1','requires disposable CI PostgreSQL')
class TestExportSQL(unittest.TestCase):
    def test_readonly_export_in_disposable_postgres(self):
        import psycopg
        from psycopg.types.json import Jsonb
        dsn='host=127.0.0.1 port=5432 dbname=propline_ci user=postgres password=fixture_admin connect_timeout=5'
        with psycopg.connect(dsn,autocommit=True) as conn:
            conn.execute('''CREATE TABLE public.historical_snapshots (
                id BIGSERIAL PRIMARY KEY,collected_at timestamptz,source text,sport text,
                event_id text,category text,item_key text,payload jsonb)''')
            conn.execute('''CREATE TABLE public.canonical_completed_games (
                sport text,season_type integer,played_at timestamptz,event_id text,
                home_team_id text,away_team_id text,home_score integer,away_score integer)''')
            conn.execute('''CREATE TABLE public.sports_edge_trained_models (
                sport text PRIMARY KEY,version text,trained_at timestamptz,coefficients jsonb)''')
            now=conn.execute('SELECT now()').fetchone()[0]
            b=bundle(now)
            day=now.astimezone(odds.PT).date()
            midnight=dt.datetime.combine(day+dt.timedelta(days=1),dt.time(),tzinfo=odds.PT).astimezone(dt.timezone.utc)
            start=min(now+dt.timedelta(hours=1),midnight-dt.timedelta(seconds=1))
            b['espn_events'][0]['date']=start.isoformat()
            b['primary'][0]['commence_time']=start.isoformat()
            for source,eid,cat,key,payload in (
                ('the-odds-api','','daily_odds_cache',str(day),dict(events=b['primary'])),
                ('espn','123','game',day.strftime('%Y%m%d'),b['espn_events'][0])):
                conn.execute('''INSERT INTO public.historical_snapshots
                    (collected_at,source,sport,event_id,category,item_key,payload)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)''',
                    (now,source,odds.SPORT,eid,cat,key,Jsonb(payload)))
            for r in b['history']:
                conn.execute('INSERT INTO public.canonical_completed_games VALUES (%s,2,%s,%s,%s,%s,%s,%s)',
                    (odds.SPORT,r['played_at'],r['event_id'],r['home_team_id'],r['away_team_id'],r['home_score'],r['away_score']))
            conn.execute('INSERT INTO public.sports_edge_trained_models VALUES (%s,%s,%s,%s)',
                (odds.SPORT,VERSION,b['model']['trained_at'],Jsonb(b['model']['coefficients'])))
            sql=Path(__file__).with_name('propline_nhl_readonly_handoff.sql').read_text()
            with conn.cursor() as cur:
                cur.execute(sql,prepare=False)
                row=None
                while True:
                    if cur.description:
                        row=cur.fetchone()
                    if not cur.nextset():
                        break
            self.assertIsNotNone(row)
            raw,digest,size=row
            self.assertLessEqual(size,40960)
            self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(),digest)
            data=json.loads(raw)
            self.assertTrue(data['cache_present'])
            self.assertEqual(len(data['primary']),1)
            self.assertEqual(data['model']['version'],VERSION)
            self.assertEqual(data['source'],live.SOURCE)
            if start>now+dt.timedelta(seconds=5):
                self.assertEqual(len(data['espn_events']),1)
                self.assertEqual(len(data['history']),6)
            self.assertEqual(conn.execute('SELECT count(*) FROM public.historical_snapshots').fetchone()[0],2)


if __name__=='__main__':unittest.main()

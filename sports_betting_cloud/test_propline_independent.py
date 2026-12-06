import copy
import datetime as dt
import hashlib
import http.client
import io
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import propline_live_runner as live
import propline_odds as odds
import propline_preflight as pre
import propline_shadow as shadow
import test_propline_live_runner as old
from test_propline_preflight import fixture, HEADERS
from test_propline_shadow import EVENT

NIGHT=dt.datetime(2026,12,5,4,24,tzinfo=dt.timezone.utc)
TARGET=dt.date(2026,12,5)

def research_bundle(now=NIGHT, target=TARGET):
    b=old.bundle(now)
    b.update(source=live.RESEARCH_SOURCE,target_day=target.isoformat(),
             cache_present=False,cache_at=None,primary=[])
    b.pop('espn_events')
    b.pop('pacific_day')
    b['model'].update(version=live.RESEARCH_VERSION,trained_at=live.CANDIDATE_AT,
        status='rejected_below_baseline_threshold',train_games=5396,test_games=1349,
        candidate_logloss=0.690566752468819,baseline_logloss=0.693147180559921)
    return b

class TestIndependent(unittest.TestCase):
    def setUp(self):
        self.b=research_bundle()
        self.old=old.TestLiveRunner()
        self.old.setUp()
        self.env,self.meta,self.review,self.get=self.old.env,self.old.meta,self.old.review,self.old.get
        event=fixture()
        event['date']='2026-12-06T01:00:00Z'
        self.event=event
        secondary=copy.deepcopy(EVENT)
        secondary['commence_time']=event['date']
        secondary['bookmakers'][0]['markets'][0]['last_update']=NIGHT.isoformat()
        self.secondary=secondary
        self.transport=Mock(return_value=(dict(HEADERS),json.dumps([secondary]).encode()))
        self.board=Mock(return_value=([event],4000))
        self.bind()

    def bind(self,at=NIGHT,target=TARGET,used=10):
        raw=json.dumps(self.b,separators=(',',':'))
        self.env['SEA_NHL_SHADOW_INPUT_JSON']=raw
        digest=hashlib.sha256(raw.encode()).hexdigest()
        self.review[0]['comment']=f'SEA_NHL_SHADOW_V2 {target} {old.SHA} 123 {NIGHT.date()} 1000 {used} {at.isoformat()} {digest} FREE_NO_OVERAGE RESOURCES_OK OTHER_CLIENTS_CONTROLLED'

    def run_it(self,clock=lambda:NIGHT):
        return live.execute(self.env,clock=clock,get=self.get,transport=self.transport,board_fetch=self.board)

    def test_provider_only_future_slate_outside_window(self):
        result=self.run_it()
        self.assertEqual((result['status'],result['requests'],result['accepted_events'],
            result['accepted_moneylines'],result['shadow_selections']),('shadow_only',1,1,1,1))
        self.assertEqual(result['model'],live.RESEARCH_VERSION)
        self.assertFalse(result['model_promoted'])
        self.assertFalse(result['primary_baseline_available'])
        self.assertIsNone(result['coverage_gaps'])
        self.assertNotIn('picks',result)
        self.assertEqual(result['espn_query_date'],str(TARGET))
        self.assertFalse(result['espn_full_slate_verified'])
        self.board.assert_called_once_with(TARGET)
        self.transport.assert_called_once()

    def test_full_http_parser_to_research_result(self):
        # Real HTTPResponse framing and JSON parsing, fake in-memory socket.
        def response(payload, headers=()):
            raw=json.dumps(payload,separators=(',',':')).encode()
            wire=b'HTTP/1.1 200 OK\r\n'+b''.join(
                (k+': '+v+'\r\n').encode() for k,v in headers)
            wire+=('Content-Length: '+str(len(raw))+'\r\n\r\n').encode()+raw
            sock=Mock()
            sock.makefile.return_value=io.BytesIO(wire)
            res=http.client.HTTPResponse(sock)
            res.begin()
            return res
        event=copy.deepcopy(self.event)
        event['status']=event['competitions'][0]['status']
        self.secondary.update(live=False,is_outright=False,espn_event_id=None)
        m=self.secondary['bookmakers'][0]['markets'][0]
        m.update(period=None,team=None,line_type='main',suspended_at=None)
        for o in m['outcomes']:
            o['last_seen_at']=m['last_update']
        ef=Mock()
        ef.return_value.getresponse.return_value=response({'events':[event]})
        pf=Mock()
        reset=int(dt.datetime(2026,12,6,tzinfo=dt.timezone.utc).timestamp())
        pf.return_value.getresponse.return_value=response([self.secondary],list(HEADERS)+[('X-Daily-Reset',str(reset))])
        # Use the actual default provider transport, not a mock with a
        # different function signature. Only the socket factory is replaced.
        with patch.object(pre.http.client,'HTTPSConnection',pf):
            result=live.execute(self.env,clock=lambda:NIGHT,get=self.get,
                board_fetch=lambda day:live.espn_board(day,factory=ef))
        self.assertEqual((result['status'],result.get('failure_stage'),result['requests'],result['espn_requests'],result['accepted_moneylines'],result['shadow_selections']),('shadow_only',None,1,1,1,1),msg=json.dumps(result,sort_keys=True))
        ef.return_value.request.assert_called_once()
        pf.return_value.request.assert_called_once()
        self.assertEqual(pf.return_value.request.call_args.args,('GET',odds.PATH))
        self.assertNotIn('fixture-only',json.dumps(result))

    def test_withdrawn_or_stale_outcome_not_accepted(self):
        for field,value in (('suspended_at',NIGHT.isoformat()),('last_seen_at',(NIGHT-dt.timedelta(seconds=1)).isoformat())):
            event=copy.deepcopy(self.secondary)
            m=event['bookmakers'][0]['markets'][0]
            if field=='suspended_at':
                m[field]=value
            else:
                m['outcomes'][0][field]=value
            self.assertEqual(odds.fallback_delta([], [event], pre.fixtures([self.event],NIGHT,TARGET),NIGHT,TARGET),[])

    def test_provider_duplicate_json_reports_safe_stop(self):
        self.transport.return_value=(dict(HEADERS),b'[{"id":"42","id":"43"}]')
        result=self.run_it()
        self.assertEqual((result['status'],result['failure_stage'],result['requests']),('optional_stopped','PROPLINE_JSON',1))
        self.transport.assert_called_once()

    def test_provider_quota_mismatch_no_retry(self):
        self.transport.return_value=({'X-Daily-Limit':'1000','X-Daily-Used':'12','X-Daily-Remaining':'988'},json.dumps([self.secondary]).encode())
        result=self.run_it()
        self.assertEqual((result['status'],result['failure_stage'],result['requests']),('optional_stopped','PROPLINE_QUOTA',1))
        self.transport.assert_called_once()

    def test_provider_wrong_reset_no_retry(self):
        self.transport.return_value=(dict(HEADERS,**{'X-Daily-Reset':'0'}),json.dumps([self.secondary]).encode())
        result=self.run_it()
        self.assertEqual((result['status'],result['failure_stage'],result['requests']),('optional_stopped','PROPLINE_QUOTA',1))

    def test_provider_http_categories_and_no_retry(self):
        for status in (400,401,403,429,503):
            f=Mock()
            f.return_value.getresponse.return_value.status=status
            with self.subTest(status=status),self.assertRaises(shadow.OptionalFailure) as cm:
                pre.bounded_transport('nhl_odds',pre.MAX_BODY,'fixture-only',connection_factory=f)
            self.assertEqual(cm.exception.stage,'PROPLINE_HTTP_'+str(status))
            f.return_value.request.assert_called_once()
            f.return_value.getresponse.return_value.read1.assert_not_called()

    def test_reversed_duplicate_provider_is_not_accepted(self):
        event=copy.deepcopy(self.secondary)
        event.update(id='other',home_team=event['away_team'],away_team=event['home_team'])
        self.assertEqual(odds.fallback_delta([], [self.secondary,event],pre.fixtures([self.event],NIGHT,TARGET),NIGHT,TARGET),[])

    def test_primary_available_gap_and_preservation(self):
        primary=dict(copy.deepcopy(old.PRIMARY),sport_key=odds.SPORT)
        primary['commence_time']=self.event['date']
        self.b.update(cache_present=True,cache_at=NIGHT.isoformat(),primary=[primary])
        self.bind()
        result=self.run_it()
        self.assertTrue(result['primary_baseline_available'])
        self.assertEqual(result['coverage_gaps'],1)
        self.assertEqual(result['accepted_events'],1)

    def test_primary_available_no_gap(self):
        primary=dict(copy.deepcopy(old.PRIMARY),sport_key=odds.SPORT)
        primary['commence_time']=self.event['date']
        primary['bookmakers']=[dict(key=k,markets=[dict(key='h2h')]) for k in odds.BOOKS]
        self.b.update(cache_present=True,cache_at=NIGHT.isoformat(),primary=[primary])
        self.bind()
        self.assertEqual(self.run_it()['status'],'no_gap')
        self.transport.assert_not_called()

    def test_wrong_target_comment(self):
        self.bind(target=TARGET+dt.timedelta(days=1))
        with self.assertRaises(shadow.Refused): self.run_it()
        self.board.assert_not_called()
        self.transport.assert_not_called()

    def test_v1_comment_not_research_authorization(self):
        self.review[0]['comment']=self.review[0]['comment'].replace('SEA_NHL_SHADOW_V2 '+str(TARGET),'SEA_NHL_SHADOW_V1')
        with self.assertRaises(shadow.Refused): self.run_it()
        self.board.assert_not_called()

    def test_target_beyond_tomorrow(self):
        self.b['target_day']=str(TARGET+dt.timedelta(days=1))
        self.bind(target=TARGET+dt.timedelta(days=1))
        with self.assertRaises(shadow.Refused): self.run_it()
        self.board.assert_not_called()

    def test_candidate_not_promoted_or_substituted(self):
        for changes in ({'status':'promoted'},{'version':old.VERSION},
                        {'trained_at':'2026-11-29T12:00:00Z'},{'train_games':1}):
            before=copy.deepcopy(self.b['model'])
            self.b['model'].update(changes);self.bind()
            with self.subTest(changes=changes),self.assertRaises(shadow.Refused):self.run_it()
            self.b['model']=before
        self.board.assert_not_called()
        self.transport.assert_not_called()

    def test_no_eligible_games(self):
        self.board.return_value=([],20)
        self.assertEqual(self.run_it()['status'],'no_eligible_games')
        self.transport.assert_not_called()

    def test_other_slate_or_already_started_rejected(self):
        for when in ('2026-12-07T01:00:00Z','2026-12-05T03:00:00Z'):
            e=copy.deepcopy(self.event);e['date']=when
            self.board.return_value=([e],100)
            self.assertEqual(self.run_it()['status'],'no_eligible_games')
        self.transport.assert_not_called()

    def test_duplicate_espn_identity(self):
        self.board.return_value=([self.event,copy.deepcopy(self.event)],100)
        with self.assertRaises(shadow.Refused):self.run_it()
        self.transport.assert_not_called()

    def test_failed_espn_no_vendor(self):
        self.board.side_effect=shadow.Refused('fixture')
        with self.assertRaises(shadow.Refused):self.run_it()
        self.board.assert_called_once()
        self.transport.assert_not_called()

    def test_insufficient_team_history_no_vendor(self):
        self.b['history']=self.b['history'][:2];self.bind()
        with self.assertRaises(shadow.Refused):self.run_it()
        self.transport.assert_not_called()

    def test_stale_quota_after_espn(self):
        calls=iter([NIGHT,NIGHT,NIGHT,NIGHT+dt.timedelta(minutes=6)])
        with self.assertRaises(shadow.Refused):self.run_it(clock=lambda:next(calls))
        self.transport.assert_not_called()

    def test_cache_absent_cannot_supply_primary(self):
        self.b['primary']=[old.PRIMARY];self.bind()
        with self.assertRaises(shadow.Refused):self.run_it()
        self.board.assert_not_called()

    def test_stale_cache_refused(self):
        self.b.update(cache_present=True,cache_at=(NIGHT-dt.timedelta(hours=4)).isoformat())
        self.bind()
        with self.assertRaises(shadow.Refused):self.run_it()
        self.board.assert_not_called()

    def test_provider_failure_no_retry(self):
        self.transport.side_effect=OSError('fixture')
        self.assertEqual(self.run_it()['status'],'optional_stopped')
        self.transport.assert_called_once()

    def test_manual_ledger_never_injury_or_scheduled_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger=shadow.Ledger(lambda:sqlite3.connect(str(Path(tmp)/'ledger')))
            with ledger.tx() as c:c.execute(shadow.SCHEMA)
            scheduled=shadow.Run('scheduled',True,True)
            with self.assertRaises(shadow.Refused):ledger.open_day(scheduled,NIGHT,1000,10,NIGHT)
            with self.assertRaises(shadow.Refused):ledger.open_day(replace(scheduled,research_shadow=True),NIGHT,1000,10,NIGHT)
            run=shadow.Run('research',True,False,True,True)
            ledger.open_day(run,NIGHT,1000,10,NIGHT)
            with self.assertRaises(shadow.Refused):ledger.claim(run,'cbb_injuries',NIGHT)
            ledger.claim(run,'nhl_odds',NIGHT)
            with self.assertRaises(shadow.Refused):ledger.claim(run,'nhl_odds',NIGHT)

    def test_research_result_label_not_promoted(self):
        b=self.b.copy();b['espn_events']=[self.event]
        version,predict,policy=live.model_and_policy(b,NIGHT,research_only=True)
        g=pre.fixtures([self.event],NIGHT,TARGET)
        d=odds.fallback_delta([], [self.secondary],g,NIGHT,TARGET)
        rows=shadow.rehearse([],d,g,NIGHT,version,predict,policy,target_day=TARGET,research_only=True)
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[0]['research_only'])
        self.assertFalse(rows[0]['model_promoted'])
        self.assertEqual(rows[0]['quality'],'research_candidate')
        self.assertEqual(shadow.rehearse([],d,g,NIGHT,version,predict,policy,target_day=TARGET),[])

class TestESPNTransport(unittest.TestCase):
    def transport(self,status=200,headers=None,body=None):
        response=Mock(status=status)
        response.getheaders.return_value=headers or []
        response.read1.side_effect=body or [b'{"events":[]}',b'']
        factory=Mock()
        factory.return_value.getresponse.return_value=response
        return factory,response

    def test_fixed_credential_free_request(self):
        f,r=self.transport()
        self.assertEqual(live.espn_board(TARGET,factory=f),([],13))
        self.assertEqual(f.call_args.args,(live.ESPN_HOST,))
        args=f.return_value.request.call_args
        self.assertEqual(args.args[0],'GET')
        self.assertEqual(args.args[1],'/apis/site/v2/sports/hockey/nhl/scoreboard?dates=20261205&limit=128')
        self.assertNotIn('Authorization',args.kwargs['headers'])
        self.assertNotIn('X-API-Key',args.kwargs['headers'])
        f.return_value.request.assert_called_once()
        f.return_value.close.assert_called_once()

    def test_date_range_rejection_regression(self):
        # Simulate the current provider contract: range queries return 400;
        # single-day requests may succeed. No live connection in this test.
        for day in (TARGET,dt.date(2026,12,31),dt.date(2027,1,1)):
            f,r=self.transport()
            def send(method,path,headers):
                self.assertEqual(method,'GET')
                expected='/apis/site/v2/sports/hockey/nhl/scoreboard?dates='+day.strftime('%Y%m%d')+'&limit=128'
                r.status=200 if path==expected else 400
            f.return_value.request.side_effect=send
            self.assertEqual(live.espn_board(day,factory=f),([],13))
            f.return_value.request.assert_called_once()
            f.return_value.close.assert_called_once()

    def test_oversize_redirect_or_duplicate_header(self):
        for status,headers in ((301,[]),(200,[('Content-Length',str(live.MAX_ESPN_BODY+1))]),
          (200,[('Content-Length','13'),('content-length','13')]),(200,[('Content-Encoding','gzip')])):
            f,r=self.transport(status,headers)
            with self.subTest(status=status,headers=headers),self.assertRaises(shadow.Refused):
                live.espn_board(TARGET,factory=f)
            r.read1.assert_not_called()
            f.return_value.request.assert_called_once()

    def test_overflow_and_truncation(self):
        for headers,body in (([],[b'x'*live.MAX_ESPN_BODY,b'x']),
                             ([('Content-Length','14')],[b'{"events":[]}',b''])):
            f,r=self.transport(headers=headers,body=body)
            with self.assertRaises(shadow.Refused):live.espn_board(TARGET,factory=f)

    def test_especific_response_stages(self):
        for status,headers,body,stage in (
            (403,[],None,'ESPN_HTTP_403'),
            (503,[],None,'ESPN_HTTP_503'),
            (302,[],None,'ESPN_HTTP_302'),
            (418,[],None,'ESPN_HTTP_OTHER'),
            (200,[('Content-Encoding','gzip')],None,'ESPN_ENCODING'),
            (200,[('Content-Length',str(live.MAX_ESPN_BODY+1))],None,'ESPN_DECLARED_SIZE'),
            (200,[('Content-Length','invalid')],None,'ESPN_DECLARED_SIZE'),
            (200,[('Content-Length','13'),('content-length','13')],None,'ESPN_HEADERS'),
            (200,[('Content-Length','13'),('Transfer-Encoding','chunked')],None,'ESPN_HEADERS'),
            (200,[],[b'x'*live.MAX_ESPN_BODY,b'x'],'ESPN_BODY_SIZE'),
            (200,[('Content-Length','14')],[b'{"events":[]}',b''],'ESPN_TRUNCATED'),
            (200,[],[b'{"events":[],"events":[]}',b''],'ESPN_JSON'),
            (200,[],[b'{"events":null}',b''],'ESPN_EVENT_LIST'),
        ):
            f,r=self.transport(status,headers,body)
            with self.subTest(stage=stage),self.assertRaises(live.StageFailure) as cm:
                live.espn_board(TARGET,factory=f)
            self.assertEqual(cm.exception.stage,stage)
            f.return_value.request.assert_called_once()
            f.return_value.close.assert_called_once()

    def test_transport_exceptions_are_sanitized(self):
        for attr,stage in (('request','ESPN_SEND'),('getresponse','ESPN_READ_HEADERS')):
            f,r=self.transport()
            getattr(f.return_value,attr).side_effect=OSError('private raw exception')
            with self.assertRaises(live.StageFailure) as cm:
                live.espn_board(TARGET,factory=f)
            self.assertEqual(cm.exception.stage,stage)
            self.assertNotIn('private',str(cm.exception))
            f.return_value.request.assert_called_once()
            f.return_value.close.assert_called_once()
        f,r=self.transport()
        r.read1.side_effect=OSError('private raw exception')
        with self.assertRaises(live.StageFailure) as cm:
            live.espn_board(TARGET,factory=f)
        self.assertEqual(cm.exception.stage,'ESPN_BODY_READ')
        f.return_value.request.assert_called_once()

    def test_transport_deadline(self):
        f,r=self.transport()
        times=iter((0,21))
        with self.assertRaises(live.StageFailure) as cm:
            live.espn_board(TARGET,factory=f,clock=lambda:next(times))
        self.assertEqual(cm.exception.stage,'ESPN_DEADLINE')
        r.read1.assert_not_called()
        f.return_value.request.assert_called_once()


@unittest.skipUnless(os.environ.get('PROPLINE_DISPOSABLE_PG')=='1','requires disposable CI PostgreSQL')
class TestResearchSQL(unittest.TestCase):
    def test_exact_readonly_export_without_cache(self):
        import psycopg
        from psycopg.types.json import Jsonb
        admin='host=127.0.0.1 port=5432 dbname=propline_ci user=postgres password=fixture_admin connect_timeout=5'
        with psycopg.connect(admin,autocommit=True) as c:
            c.execute('CREATE DATABASE propline_research_ci')
        dsn=admin.replace('dbname=propline_ci','dbname=propline_research_ci')
        with psycopg.connect(dsn,autocommit=True) as c:
            c.execute('''CREATE TABLE public.historical_snapshots (
             id BIGSERIAL PRIMARY KEY,collected_at timestamptz,source text,sport text,
             event_id text,category text,item_key text,payload jsonb)''')
            c.execute('''CREATE TABLE public.canonical_completed_games (
             sport text,season_type integer,played_at timestamptz,event_id text,
             home_team_id text,away_team_id text,home_score integer,away_score integer)''')
            c.execute('''CREATE TABLE public.sports_edge_training_runs (
             sport text,trained_at timestamptz,status text,train_games integer,test_games integer,
             candidate_logloss double precision,baseline_logloss double precision,details jsonb)''')
            now=c.execute('SELECT now()').fetchone()[0]
            target=now.astimezone(odds.PT).date()+dt.timedelta(days=1)
            b=research_bundle(now,target)
            m=b['model']
            c.execute('INSERT INTO public.sports_edge_training_runs VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
                (odds.SPORT,m['trained_at'],m['status'],m['train_games'],m['test_games'],
                 m['candidate_logloss'],m['baseline_logloss'],Jsonb({'candidate_weights':m['coefficients']['weights']})))
            for row in b['history']:
                c.execute('INSERT INTO public.canonical_completed_games VALUES (%s,2,%s,%s,%s,%s,%s,%s)',
                   (odds.SPORT,row['played_at'],row['event_id'],row['home_team_id'],row['away_team_id'],row['home_score'],row['away_score']))
            sql=Path(__file__).with_name('propline_nhl_research_handoff.sql').read_text()
            def export():
                with c.cursor() as cur:
                    cur.execute(sql,prepare=False)
                    result=None
                    while True:
                        if cur.description: result=cur.fetchone()
                        if not cur.nextset():break
                return result
            raw,digest,size=export()
            self.assertLessEqual(size,40960)
            self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(),digest)
            parsed,t,_=live.research_handoff(raw,c.execute('SELECT now()').fetchone()[0])
            self.assertEqual(t,target)
            self.assertFalse(parsed['cache_present'])
            self.assertEqual(parsed['primary'],[])
            self.assertEqual(len(parsed['history']),6)
            self.assertEqual(parsed['model']['version'],live.RESEARCH_VERSION)
            c.execute('INSERT INTO public.historical_snapshots (collected_at,source,sport,category,item_key,payload) VALUES (%s,%s,%s,%s,%s,%s)',
                      (now,'the-odds-api',odds.SPORT,'daily_odds_cache',str(target),Jsonb({'events':[]})))
            raw,digest,size=export()
            self.assertTrue(json.loads(raw)['cache_present'])
            self.assertEqual(c.execute('SELECT count(*) FROM public.sports_edge_training_runs').fetchone()[0],1)

if __name__=='__main__':unittest.main()

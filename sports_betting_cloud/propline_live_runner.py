"""Protected one-shot NHL shadow entry point. No production DB or publisher import.

GitHub review history is the authorization source; a dispatch input or environment
variable alone cannot authorize a request. Public logs contain aggregate counts only.
"""
import ast
import datetime as dt
import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
import ssl
import sys
import tempfile
import time
from urllib.parse import urlencode
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import propline_odds as odds
import propline_shadow as shadow
import propline_preflight as pre

REVIEWER = 'cvoreck'
REVIEWER_ID = 348980818
REF = 'refs/heads/main'
MAX_HANDOFF = 40 * 1024
MAX_GH_RESPONSE = 256 * 1024
MAX_HANDOFF_AGE = 600
MAX_RESEARCH_REUSE_AGE = 24 * 3600
MAX_HISTORY = 320
SOURCE = 'sea-readonly-nhl-v1'
RESEARCH_SOURCE = 'sea-readonly-nhl-research-v2'
RESEARCH_VERSION = 'nhl-research-candidate-20261130'
CANDIDATE_AT = '2026-11-30T12:54:34.333979+00:00'
ESPN_HOST = 'site.api.espn.com'
MAX_ESPN_BODY = 512 * 1024


def fail():
    raise shadow.Refused('shadow gate rejected')


# Only fixed stage names may appear in public logs. No exception text.
STAGES = frozenset((
    'MODE', 'RUNTIME_CONTEXT', 'INPUT_SIZE', 'INPUT_JSON', 'INPUT_SOURCE',
    'CREDENTIAL_PRESENCE', 'INPUT_TARGET', 'GITHUB_RUN_READ', 'GITHUB_APPROVALS_READ',
    'RUN_METADATA', 'REVIEW_IDENTITY', 'REVIEW_COMMENT', 'REVIEW_QUOTA',
    'REVIEW_POLICY', 'HANDOFF_FORMAT', 'HANDOFF_AGE', 'HANDOFF_CACHE',
    'HANDOFF_HISTORY', 'HANDOFF_MODEL', 'HANDOFF_RECEIPT', 'PRE_ESPN_FRESHNESS',
    'ESPN_REQUEST', 'POST_ESPN_FRESHNESS', 'ESPN_RESPONSE', 'ESPN_FIXTURES',
    'RESEARCH_FEATURES', 'PRE_PROPLINE_FRESHNESS', 'SHADOW_EXECUTION',
    'UNCLASSIFIED', 'ESPN_TARGET', 'ESPN_DEADLINE', 'ESPN_CONNECT',
    'ESPN_SEND', 'ESPN_READ_HEADERS', 'ESPN_HEADERS', 'ESPN_ENCODING',
    'ESPN_DECLARED_SIZE', 'ESPN_BODY_SIZE', 'ESPN_BODY_READ', 'ESPN_TRUNCATED',
    'ESPN_JSON', 'ESPN_EVENT_LIST',
)) | frozenset(
    endpoint + '_HTTP_' + code
    for endpoint in ('GITHUB_RUN_READ', 'GITHUB_APPROVALS_READ')
    for code in ('401', '403', '404', '429', 'OTHER')
) | frozenset('ESPN_HTTP_' + code for code in (
    '301', '302', '307', '308', '400', '401', '403', '404', '429', '500', '502', '503', '504', 'OTHER'))


class StageFailure(shadow.Refused):
    def __init__(self, stage):
        self.stage = stage if stage in STAGES else 'UNCLASSIFIED'
        super().__init__('shadow gate rejected')


def reject(stage):
    raise StageFailure(stage) from None


def gate(stage, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except StageFailure:
        raise
    except Exception:
        reject(stage)


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def strict_json(s):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                fail()
            result[key] = value
        return result
    def invalid(_):
        fail()
    return json.loads(s, object_pairs_hook=object_pairs, parse_constant=invalid)


def context_from_env(env):
    sha = env.get('GITHUB_SHA','')
    run = env.get('GITHUB_RUN_ID','')
    expected = pre.REPOSITORY + '/' + pre.WORKFLOW + '@' + REF
    if not (env.get('GITHUB_ACTIONS') == 'true'
            and env.get('GITHUB_REPOSITORY') == pre.REPOSITORY
            and env.get('GITHUB_SERVER_URL') == 'https://github.com'
            and env.get('GITHUB_API_URL') == 'https://api.github.com'
            and env.get('GITHUB_REF') == REF
            and env.get('GITHUB_WORKFLOW_REF') == expected
            and env.get('GITHUB_WORKFLOW_SHA') == sha
            and env.get('GITHUB_ACTOR') == REVIEWER
            and env.get('GITHUB_ACTOR_ID') == str(REVIEWER_ID)
            and env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and env.get('GITHUB_RUN_ATTEMPT') == '1'
            and re.fullmatch(r'[0-9a-f]{40}',sha)
            and re.fullmatch(r'[0-9]{1,20}',run)):
        fail()
    return pre.Context(pre.REPOSITORY,pre.WORKFLOW,pre.ENVIRONMENT,sha,run,'workflow_dispatch',1)


def github_get(path, token, factory=http.client.HTTPSConnection):
    """Two fixed GitHub GETs, no redirects/retries and no raw response logging."""
    if not re.fullmatch(r'/repos/cvoreck/private-sports-betting-model/actions/runs/[0-9]{1,20}(/approvals)?',path):
        fail()
    if not isinstance(token,str) or not token or any(ord(c)<33 or ord(c)>126 for c in token):
        fail()
    conn = factory('api.github.com', timeout=8, context=ssl.create_default_context())
    try:
        conn.request('GET',path,headers={'Authorization':'Bearer '+token,
            'Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2022-11-28',
            'User-Agent':'sea-nhl-shadow','Accept-Encoding':'identity'})
        response = conn.getresponse()
        if response.status != 200:
            endpoint = 'GITHUB_APPROVALS_READ' if path.endswith('/approvals') else 'GITHUB_RUN_READ'
            code = str(response.status) if response.status in (401,403,404,429) else 'OTHER'
            reject(endpoint + '_HTTP_' + code)
        if response.getheader('Content-Encoding','identity').lower() != 'identity':
            fail()
        raw = response.read(MAX_GH_RESPONSE+1)
        if len(raw)>MAX_GH_RESPONSE:
            fail()
        return strict_json(raw)
    finally:
        conn.close()


def exact_review(context, metadata, reviews, now, digest, target_day=None, *, reuse=False, diagnostic_only=False):
    """Validate actual GitHub API metadata and the owner's explicit review.

    Review comment includes manually observed quota and no-overage attestations.
    Neither the comment nor GitHub authenticates the vendor billing dashboard.
    """
    if not (isinstance(metadata,dict) and str(metadata.get('id'))==context.run_id
            and metadata.get('head_sha')==context.commit
            and metadata.get('head_branch')=='main'
            and metadata.get('event')=='workflow_dispatch'
            and metadata.get('run_attempt')==1
            and metadata.get('status')=='in_progress'
            and metadata.get('path') in (pre.WORKFLOW,pre.WORKFLOW+'@'+REF)
            and (metadata.get('head_repository') or {}).get('full_name')==pre.REPOSITORY
            and (metadata.get('repository') or {}).get('full_name')==pre.REPOSITORY
            and (metadata.get('repository') or {}).get('private') is False
            and (metadata.get('actor') or {}).get('id')==REVIEWER_ID
            and (metadata.get('triggering_actor') or {}).get('id')==REVIEWER_ID
            and isinstance(reviews,list)):
        reject('RUN_METADATA')
    relevant = [r for r in reviews if isinstance(r,dict) and any(
        e.get('name')==pre.ENVIRONMENT for e in r.get('environments',[]) if isinstance(e,dict))]
    if len(relevant)!=1:
        reject('REVIEW_IDENTITY')
    r=relevant[0]
    if (r.get('state')!='approved' or (r.get('user') or {}).get('login')!=REVIEWER
            or (r.get('user') or {}).get('id')!=REVIEWER_ID):
        reject('REVIEW_IDENTITY')
    comment=r.get('comment')
    # Exactly one line. No secret values in comments.
    if not isinstance(comment,str) or len(comment)>512:
        reject('REVIEW_COMMENT')
    if (reuse and target_day is None) or (diagnostic_only and not reuse):
        reject('REVIEW_COMMENT')
    if target_day is not None:
        prefix=('SEA_NHL_SHADOW_DIAG_V3 ' if diagnostic_only else 'SEA_NHL_SHADOW_V3 ' if reuse else 'SEA_NHL_SHADOW_V2 ')+target_day.isoformat()+' '
        if not comment.startswith(prefix):
            reject('REVIEW_COMMENT')
        comment='SEA_NHL_SHADOW_V1 '+comment[len(prefix):]
    # V3 explicitly authorizes the existing secret, not an externally attested
    # digest. Substitute only after matching its exact, fixed source token.
    if reuse:
        marker=' EXISTING_INPUT_SECRET FREE_NO_OVERAGE RESOURCES_OK OTHER_CLIENTS_CONTROLLED'
        if not comment.endswith(marker):
            reject('REVIEW_COMMENT')
        comment=comment[:-len(marker)]+' '+digest+' FREE_NO_OVERAGE RESOURCES_OK OTHER_CLIENTS_CONTROLLED'
    m=re.fullmatch(
        r'SEA_NHL_SHADOW_V1 ([0-9a-f]{40}) ([0-9]{1,20}) ([0-9]{4}-[0-9]{2}-[0-9]{2}) '
        r'([0-9]{1,4}) ([0-9]{1,4}) (\S{20,35}) ([0-9a-f]{64}) '
        r'FREE_NO_OVERAGE RESOURCES_OK OTHER_CLIENTS_CONTROLLED',comment.strip())
    if not m:
        reject('REVIEW_COMMENT')
    sha,run,day,limit,used,at,approved_digest=m.groups()
    limit,used=int(limit),int(used)
    stamp=odds.stamp(at)
    if (sha!=context.commit or run!=context.run_id or day!=now.date().isoformat()
            or approved_digest!=digest):
        reject('REVIEW_COMMENT')
    if (not stamp or limit!=1000
            or not shadow.valid_observation(limit,used,stamp,now) or limit-used<103):
        reject('REVIEW_QUOTA')
    approval=pre.Approval(sha,run,day,True,True,True,True,research_only=target_day is not None)
    gate('REVIEW_POLICY',pre.authorize,context,approval,now)
    return approval,(limit,used,stamp)


def pure_functions(filename, names, constants, ns):
    """Load only allowlisted function AST and literal constants from checkout."""
    path=Path(__file__).with_name(filename)
    tree=ast.parse(path.read_text(encoding='utf-8'))
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    if len(nodes)!=len(names) or {n.name for n in nodes}!=set(names):
        fail()
    for n in tree.body:
        if (isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Name)
                and n.targets[0].id in constants):
            ns[n.targets[0].id]=ast.literal_eval(n.value)
    if not set(constants)<=ns.keys():
        fail()
    exec(compile(ast.Module(body=nodes,type_ignores=[]),filename,'exec'),ns)
    return ns


def model_and_policy(bundle,now,research_only=False):
    """Actual production pure NHL features and rank functions, no DB imports."""
    trainer=pure_functions('weekly_trainer.py',('append_history','nhl_features','sigmoid'),
                           ('NHL_FEATURES',),dict(math=math,MIN_PRIOR=5))
    engine=pure_functions('prediction_engine.py',('trained_home_probability',),(),
                          dict(nhl_features=trainer['nhl_features'],trained_sigmoid=trainer['sigmoid']))
    # No production logging of prices, selections or model details.
    silent=SimpleNamespace(info=lambda *a,**k:None,warning=lambda *a,**k:None)
    policy=SimpleNamespace(**pure_functions('daily_top5.py',
        ('american_break_even','expected_value','no_vig_probability','value_adjustment','rank_candidates'),
        ('MAX_POSITIVE_AMERICAN_ODDS','MIN_NEGATIVE_AMERICAN_ODDS','MODEL_WEIGHT','UNCERTAINTY_HAIRCUT_PP'),
        dict(math=math,json=json,logging=silent)))
    model=bundle.get('model')
    if not isinstance(model,dict) or model.get('sport')!=odds.SPORT:
        fail()
    version=model.get('version')
    c=model.get('coefficients') or {}
    weights=c.get('weights')
    trained=odds.stamp(model.get('trained_at'))
    exported=odds.stamp(bundle['exported_at'])
    if research_only and (version!=RESEARCH_VERSION or trained!=odds.stamp(CANDIDATE_AT)
            or model.get('status')!='rejected_below_baseline_threshold'
            or model.get('train_games')!=5396 or model.get('test_games')!=1349
            or model.get('candidate_logloss')!=0.690566752468819
            or model.get('baseline_logloss')!=0.693147180559921):
        fail()
    if (not isinstance(version,str) or not (version==RESEARCH_VERSION if research_only else version.startswith(('nhl-context-v3-','rolling-homewin-v2-')))
            or not trained or trained>exported or c.get('features')!=trainer['NHL_FEATURES']
            or c.get('margin_scale')!=2.5 or not isinstance(weights,list)
            or len(weights)!=len(trainer['NHL_FEATURES'])
            or any(type(w) not in (int,float) or not math.isfinite(w) for w in weights)):
        fail()
    history=defaultdict(list)
    rows=bundle.get('history')
    if not isinstance(rows,list) or len(rows)>MAX_HISTORY:
        fail()
    checked=[]
    seen=set()
    for row in rows:
        t=odds.stamp(row.get('played_at'))
        eid=odds.identity(row.get('event_id'))
        h,a=odds.identity(row.get('home_team_id')),odds.identity(row.get('away_team_id'))
        hs,as_=row.get('home_score'),row.get('away_score')
        if (not t or t>=exported-dt.timedelta(hours=6) or not eid or eid in seen
                or not h or not a or h==a or type(hs) not in (int,float)
                or type(as_) not in (int,float) or not all(math.isfinite(x) and 0<=x<=30 for x in (hs,as_))
                or hs==as_):
            fail()
        seen.add(eid)
        checked.append((t,eid,h,a,hs,as_))
    for t,eid,h,a,hs,as_ in sorted(checked,key=lambda row:(row[0],row[1])):
        trainer['append_history'](history,t,h,a,float(hs),float(as_),odds.SPORT)
    boards={odds.identity(e.get('id')):e for e in bundle['espn_events']}
    def predict(game,asof):
        event=boards.get(game['espn_id'])
        if not event:
            return None
        prob=engine['trained_home_probability'](event,history,odds.SPORT,weights,asof)
        return (version,prob) if prob is not None else None
    return version,predict,policy


def validate_handoff(raw,now):
    if not isinstance(raw,str) or not raw or len(raw.encode('utf-8'))>MAX_HANDOFF:
        fail()
    raw=raw.strip()
    digest=hashlib.sha256(raw.encode('utf-8')).hexdigest()
    b=strict_json(raw)
    if not isinstance(b,dict) or b.get('source')!=SOURCE:
        fail()
    exported=odds.stamp(b.get('exported_at'))
    cache_at=odds.stamp(b.get('cache_at'))
    if (not exported or not 0<=(now-exported).total_seconds()<=MAX_HANDOFF_AGE
            or not cache_at or not 0<=(exported-cache_at).total_seconds()<=3*3600
            or b.get('pacific_day')!=now.astimezone(odds.PT).date().isoformat()
            or cache_at.astimezone(odds.PT).date()!=now.astimezone(odds.PT).date()
            or b.get('cache_present') is not True
            or not isinstance(b.get('primary'),list) or len(b['primary'])>pre.MAX_EVENTS
            or not isinstance(b.get('espn_events'),list) or len(b['espn_events'])>pre.MAX_EVENTS):
        fail()
    if any(not isinstance(e,dict) or e.get('sport_key')!=odds.SPORT for e in b['primary']):
        fail()
    if any(not isinstance(e,dict) for e in b['espn_events']):
        fail()
    games=pre.fixtures(b['espn_events'],now)
    if not games or len(games)!=len(b['espn_events']):
        fail()
    version,predict,policy=model_and_policy(b,now)
    # Every independently verified gap must have a real usable promoted model.
    # Do not spend a credit merely to discover model history is absent.
    gaps=[g for g in games if odds.needs_fallback(b['primary'],[g],now)]
    if any(predict(g,odds.stamp(g['commence_time'])) is None for g in gaps):
        fail()
    return b,digest,version,predict,policy,len(games),len(gaps)


def execute(env, *, clock=utcnow, get=github_get, transport=None, board_fetch=None):
    mode=env.get('SEA_NHL_SHADOW_MODE','live')
    if mode not in ('live','diagnostic'):
        reject('MODE')
    context=gate('RUNTIME_CONTEXT',context_from_env,env)
    now=shadow.utc(clock())
    raw=env.get('SEA_NHL_SHADOW_INPUT_JSON','')
    if not isinstance(raw,str) or not raw or len(raw.encode('utf-8'))>MAX_HANDOFF:
        reject('INPUT_SIZE')
    parsed=gate('INPUT_JSON',strict_json,raw)
    if isinstance(parsed,dict) and parsed.get('source')==RESEARCH_SOURCE:
        return execute_research(env,context,raw,clock=clock,get=get,transport=transport,board_fetch=board_fetch,diagnostic_only=mode=='diagnostic')
    if mode=='diagnostic':
        reject('INPUT_SOURCE')
    if not 6<=now.astimezone(odds.PT).hour<=7:
        fail()
    key=env.get('SEA_NHL_SHADOW_KEY','')
    token=env.get('SEA_SHADOW_GH_TOKEN','')
    if not key or not token:
        fail()
    bundle,digest,version,predict,policy,verified,gaps=validate_handoff(
        env.get('SEA_NHL_SHADOW_INPUT_JSON',''),now)
    path='/repos/'+pre.REPOSITORY+'/actions/runs/'+context.run_id
    metadata=get(path,token)
    reviews=get(path+'/approvals',token)
    now=shadow.utc(clock())
    approval,quota=exact_review(context,metadata,reviews,now,digest)
    if (now-odds.stamp(bundle['exported_at'])).total_seconds()>MAX_HANDOFF_AGE:
        fail()
    metrics={'verified_games':verified,'coverage_gaps':gaps,'requests':0,'response_bytes':0,
             'quota_before':quota[0]-quota[1],'quota_after':None,
             'status':'not_run','shadow_selections':0,'accepted_events':0,'accepted_moneylines':0}
    def bounded(slot,cap):
        metrics['requests']+=1
        if metrics['requests']!=1:
            fail()
        headers,raw=(transport or pre.bounded_transport)(slot,cap,key)
        metrics['response_bytes']=len(raw)
        h={k.lower():v for k,v in headers.items()}
        try: metrics['quota_after']=int(h['x-daily-remaining'])
        except (KeyError,TypeError,ValueError): pass
        return headers,raw
    # One exact reviewed run; GitHub re-run attempt != 1 is rejected.
    # SQLite is ephemeral here. It is not a shared production daily ledger.
    with tempfile.TemporaryDirectory(prefix='sea-nhl-shadow-') as directory:
        db=str(Path(directory)/'ledger.sqlite')
        ledger=shadow.Ledger(lambda:sqlite3.connect(db,timeout=5))
        with ledger.tx() as conn:
            conn.execute(shadow.SCHEMA)
        result=pre.run_shadow(context=context,approval=approval,ledger=ledger,
            clock=clock,quota=quota,primary=bundle['primary'],espn_events=bundle['espn_events'],
            promoted_version=version,predict=predict,policy=policy,transport=bounded)
    metrics['status']=result['status']
    metrics['shadow_selections']=len(result['picks'])
    metrics['accepted_events']=result.get('accepted_events',0)
    metrics['accepted_moneylines']=result.get('accepted_moneylines',0)
    if result['requests']!=metrics['requests']:
        fail()
    return metrics



def target_date(value,now):
    if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value):
        fail()
    day=dt.date.fromisoformat(value)
    today=now.astimezone(odds.PT).date()
    if day not in (today,today+dt.timedelta(days=1)):
        fail()
    return day


def research_handoff(raw,now,*,reuse=False):
    """Validate the bounded, digest-bound read-only handoff before any network."""
    if not isinstance(raw,str) or len(raw.encode('utf-8'))>MAX_HANDOFF:
        reject('HANDOFF_FORMAT')
    raw=raw.strip()
    bundle=gate('HANDOFF_FORMAT',strict_json,raw)
    if not isinstance(bundle,dict) or bundle.get('source')!=RESEARCH_SOURCE:
        reject('HANDOFF_FORMAT')
    target=gate('INPUT_TARGET',target_date,bundle.get('target_day'),now)
    exported=odds.stamp(bundle.get('exported_at'))
    max_age=MAX_RESEARCH_REUSE_AGE if reuse else MAX_HANDOFF_AGE
    if not exported or not 0<=(now-exported).total_seconds()<=max_age:
        reject('HANDOFF_AGE')
    if bundle.get('espn_events') not in (None,[]):
        reject('HANDOFF_FORMAT')  # No caller-supplied fixture claims in research mode.
    primary=bundle.get('primary')
    present=bundle.get('cache_present')
    cache_at=odds.stamp(bundle.get('cache_at'))
    if (not isinstance(primary,list) or len(primary)>pre.MAX_EVENTS or type(present) is not bool
            or any(not isinstance(e,dict) or e.get('sport_key')!=odds.SPORT for e in primary)):
        reject('HANDOFF_CACHE')
    if present:
        if not cache_at or not 0<=(exported-cache_at).total_seconds()<=10800:
            reject('HANDOFF_CACHE')
    elif primary or bundle.get('cache_at') is not None:
        reject('HANDOFF_CACHE')
    # Reuse mode is intentionally provider-only: no snapshot prices, even
    # if apparently fresh, may masquerade as an independently current baseline.
    if reuse:
        bundle.update(primary=[],cache_present=False,cache_at=None)
    if not isinstance(bundle.get('history'),list) or not bundle['history']:
        reject('HANDOFF_HISTORY')
    # Validate candidate/history before public ESPN request, then rebuild board closure later.
    bundle['espn_events']=[]
    gate('HANDOFF_MODEL',model_and_policy,bundle,now,research_only=True)
    return bundle,target,hashlib.sha256(raw.encode('utf-8')).hexdigest()


def espn_board(target,*,factory=http.client.HTTPSConnection,clock=time.monotonic):
    """Exactly one public ESPN NHL scoreboard GET, no credentials, redirects or retries.

    The site scoreboard rejects date ranges with HTTP 400. Query the approved
    date only; coverage may be incomplete around calendar boundaries. The
    fixture filter still accepts only the approved Pacific slate.
    """
    if type(target) is not dt.date:
        reject('ESPN_TARGET')
    path='/apis/site/v2/sports/hockey/nhl/scoreboard?'+urlencode({
        'dates':target.strftime('%Y%m%d'),
        'limit':128})
    deadline=clock()+20
    conn=gate('ESPN_CONNECT',lambda: factory(ESPN_HOST,timeout=5,context=ssl.create_default_context()))
    try:
        gate('ESPN_SEND',conn.request,'GET',path,headers={
            'Accept':'application/json','Accept-Encoding':'identity','User-Agent':'sea-nhl-shadow'})
        response=gate('ESPN_READ_HEADERS',conn.getresponse)
        if response.status!=200:
            code=str(response.status) if response.status in (301,302,307,308,400,401,403,404,429,500,502,503,504) else 'OTHER'
            reject('ESPN_HTTP_'+code)
        if clock()>=deadline:
            reject('ESPN_DEADLINE')
        h={}
        for name,value in gate('ESPN_HEADERS',response.getheaders):
            name=name.lower()
            if name not in ('content-encoding','content-length','transfer-encoding'):
                continue
            if name in h:
                reject('ESPN_HEADERS')
            h[name]=value.strip()
        if h.get('content-encoding','identity').lower()!='identity':
            reject('ESPN_ENCODING')
        declared=h.get('content-length')
        if declared is not None:
            if not re.fullmatch(r'[0-9]{1,10}',declared) or int(declared)>MAX_ESPN_BODY:
                reject('ESPN_DECLARED_SIZE')
            declared=int(declared)
        if 'transfer-encoding' in h and (h['transfer-encoding'].lower()!='chunked' or declared is not None):
            reject('ESPN_HEADERS')
        body=bytearray()
        while True:
            if clock()>=deadline:
                reject('ESPN_DEADLINE')
            chunk=gate('ESPN_BODY_READ',response.read1,min(65536,MAX_ESPN_BODY+1-len(body)))
            if not isinstance(chunk,bytes):
                reject('ESPN_BODY_READ')
            if clock()>=deadline:
                reject('ESPN_DEADLINE')
            body.extend(chunk)
            if len(body)>MAX_ESPN_BODY:
                reject('ESPN_BODY_SIZE')
            if not chunk:
                break
        if declared is not None and declared!=len(body):
            reject('ESPN_TRUNCATED')
        data=gate('ESPN_JSON',strict_json,bytes(body))
        events=data.get('events') if isinstance(data,dict) else None
        if not isinstance(events,list) or len(events)>pre.MAX_EVENTS:
            reject('ESPN_EVENT_LIST')
        return events,len(body)
    finally:
        conn.close()


def compact_board(events,now,target):
    """Only valid regular-season future games on the selected Pacific date."""
    if not isinstance(events,list) or len(events)>pre.MAX_EVENTS:
        fail()
    result=[]
    seen=set()
    for event in events:
        if not isinstance(event,dict):
            fail()
        try:
            g=pre.espn_fixture(event,now,target_day=target)
        except (TypeError,KeyError,AttributeError,ValueError):
            fail()
        if g is None:
            continue
        status=(event['competitions'][0].get('status') or event.get('status') or {}).get('type') or {}
        if status.get('name')!='STATUS_SCHEDULED':
            continue
        if g['espn_id'] in seen:
            fail()
        seen.add(g['espn_id'])
        result.append(dict(id=g['espn_id'],date=g['commence_time'],season={'type':2},
            competitions=[dict(status={'type':{'state':'pre','completed':False}},
                competitors=[dict(homeAway=side,team={'id':g[side+'_team_id'],
                    'displayName':g[side+'_team']}) for side in ('home','away')])]))
    if len(pre.fixtures(result,now,target))!=len(result):
        fail()
    return result


def execute_research(env,context,raw,*,clock,get,transport,board_fetch,diagnostic_only=False):
    now=shadow.utc(clock())
    key=env.get('SEA_NHL_SHADOW_KEY','')
    token=env.get('SEA_SHADOW_GH_TOKEN','')
    if not key or not token:
        reject('CREDENTIAL_PRESENCE')
    # Inspect the input's declared target, but do not trust it as approval.
    # Only an authenticated exact V3 review permits the longer age limit.
    parsed=gate('INPUT_JSON',strict_json,raw)
    if not isinstance(parsed,dict) or parsed.get('source')!=RESEARCH_SOURCE:
        reject('INPUT_SOURCE')
    target=gate('INPUT_TARGET',target_date,parsed.get('target_day'),now)
    digest=hashlib.sha256(raw.strip().encode('utf-8')).hexdigest()
    path='/repos/'+pre.REPOSITORY+'/actions/runs/'+context.run_id
    metadata=gate('GITHUB_RUN_READ',get,path,token)
    reviews=gate('GITHUB_APPROVALS_READ',get,path+'/approvals',token)
    now=shadow.utc(clock())
    reuse=isinstance(reviews,list) and any(isinstance(r,dict)
        and isinstance(r.get('comment'),str) and r['comment'].startswith('SEA_NHL_SHADOW_DIAG_V3 ' if diagnostic_only else 'SEA_NHL_SHADOW_V3 ')
        and any(isinstance(e,dict) and e.get('name')==pre.ENVIRONMENT for e in r.get('environments',[]))
        for r in reviews)
    approval,quota=gate('REVIEW_COMMENT',exact_review,context,metadata,reviews,now,digest,target,reuse=reuse,diagnostic_only=diagnostic_only)
    bundle,checked_target,checked_digest=gate('HANDOFF_FORMAT',research_handoff,raw,now,reuse=reuse)
    if checked_target!=target or checked_digest!=digest:
        reject('HANDOFF_RECEIPT')
    max_age=MAX_RESEARCH_REUSE_AGE if reuse else MAX_HANDOFF_AGE
    def check_fresh(at):
        if (target_date(target.isoformat(),at)!=target
                or not 0<=(at-odds.stamp(bundle['exported_at'])).total_seconds()<=max_age
                or not shadow.valid_observation(*quota,at)):
            fail()
        if bundle['cache_present'] and not 0<=(at-odds.stamp(bundle['cache_at'])).total_seconds()<=10800:
            fail()
    gate('PRE_ESPN_FRESHNESS',check_fresh,now)
    # Terminal branch: diagnostic authorization can never reach sports IO.
    # This checks credential presence, not validity at the vendor.
    if diagnostic_only:
        return dict(mode='diagnostic_only',status='diagnostic_validated',
                    target_day=target.isoformat(),historical_input_reused=True,
                    input_sha256=digest,input_bytes=len(raw.strip().encode('utf-8')),
                    input_age_seconds=int((now-odds.stamp(bundle['exported_at'])).total_seconds()),
                    quota_before=quota[0]-quota[1],quota_after=None,
                    espn_requests=0,requests=0,model_promoted=False,
                    primary_baseline_available=False,coverage_gaps=None)
    # No network until exact review and handoff/credit evidence pass. ESPN is
    # independent public data, not a second paid odds-provider request.
    events,espn_bytes=gate('ESPN_REQUEST',board_fetch or espn_board,target)
    now=shadow.utc(clock())
    gate('POST_ESPN_FRESHNESS',check_fresh,now)
    if type(espn_bytes) is not int or not 0<=espn_bytes<=MAX_ESPN_BODY:
        reject('ESPN_RESPONSE')
    bundle['espn_events']=gate('ESPN_FIXTURES',compact_board,events,now,target)
    version,predict,policy=gate('RESEARCH_FEATURES',model_and_policy,bundle,now,research_only=True)
    games=gate('ESPN_FIXTURES',pre.fixtures,bundle['espn_events'],now,target)
    # With no baseline, all verified fixtures are provider-only opportunities,
    # not proof of incremental coverage. Never report gaps or uplift.
    opportunities=[g for g in games if odds.needs_fallback(bundle['primary'],[g],now,target)]
    metrics={'mode':'research_only','model':RESEARCH_VERSION,'model_promoted':False,
             'target_day':target.isoformat(),'primary_baseline_available':bundle['cache_present'],
             'historical_input_reused':reuse,'input_sha256':digest,
             'input_bytes':len(raw.strip().encode('utf-8')),
             'input_age_seconds':int((now-odds.stamp(bundle['exported_at'])).total_seconds()),
             'coverage_gaps':len(opportunities) if bundle['cache_present'] else None,
             'verified_games':len(games),'provider_opportunities':len(opportunities),
             'espn_requests':1,'espn_response_bytes':espn_bytes,'requests':0,'response_bytes':0,
             'espn_query_date':target.isoformat(),'espn_full_slate_verified':False,
             'quota_before':quota[0]-quota[1],'quota_after':None,'status':'not_run',
             'shadow_selections':0,'accepted_events':0,'accepted_moneylines':0}
    if not opportunities:
        metrics['status']='no_eligible_games' if not games else 'no_gap'
        return metrics
    if any(predict(g,odds.stamp(g['commence_time'])) is None for g in opportunities):
        reject('RESEARCH_FEATURES')
    def bounded(slot,cap):
        try:
            gate('PRE_PROPLINE_FRESHNESS',check_fresh,shadow.utc(clock()))
        except StageFailure:
            raise shadow.OptionalFailure('PRE_PROPLINE_FRESHNESS') from None
        metrics['requests']+=1
        if metrics['requests']!=1:
            fail()
        headers,body=(transport or pre.bounded_transport)(slot,cap,key)
        metrics['response_bytes']=len(body)
        h={k.lower():v for k,v in headers.items()}
        try:
            limit,used,left=(int(h['x-daily-'+k]) for k in ('limit','used','remaining'))
            metrics['quota_after']=left
            # The protected research run permits exactly one account request.
            # A different increment is evidence of concurrent activity or mismatch.
            if limit!=quota[0] or used!=quota[1]+1 or left!=limit-used or left<102:
                raise ValueError('quota mismatch')
            if 'x-daily-reset' in h:
                next_day=dt.datetime.combine(quota[2].date()+dt.timedelta(days=1),dt.time(),tzinfo=dt.timezone.utc)
                if int(h['x-daily-reset'])!=int(next_day.timestamp()):
                    raise ValueError('quota reset mismatch')
        except (KeyError,TypeError,ValueError):
            raise shadow.OptionalFailure('PROPLINE_QUOTA') from None
        return headers,body
    with tempfile.TemporaryDirectory(prefix='sea-nhl-shadow-') as directory:
        db=str(Path(directory)/'ledger.sqlite')
        ledger=shadow.Ledger(lambda:sqlite3.connect(db,timeout=5))
        with ledger.tx() as conn:
            conn.execute(shadow.SCHEMA)
        result=gate('SHADOW_EXECUTION',pre.run_shadow,context=context,approval=approval,ledger=ledger,clock=clock,quota=quota,
            primary=bundle['primary'],espn_events=bundle['espn_events'],promoted_version=version,
            predict=predict,policy=policy,transport=bounded,target_day=target)
    if result['requests']!=metrics['requests'] and not (
            result['status']=='optional_stopped' and result.get('failure_stage')=='PRE_PROPLINE_FRESHNESS'
            and result['requests']==1 and metrics['requests']==0):
        fail()
    if result['status']=='optional_stopped':
        stage=result.get('failure_stage')
        metrics['failure_stage']=stage if stage in shadow.OPTIONAL_STAGES else 'PROPLINE_UNCLASSIFIED'
    if any(p.get('research_only') is not True or p.get('model_promoted') is not False
           or p.get('quality')!='research_candidate' for p in result['picks']):
        fail()
    metrics.update(status=result['status'],shadow_selections=len(result['picks']),
                   accepted_events=result.get('accepted_events',0),
                   accepted_moneylines=result.get('accepted_moneylines',0))
    return metrics


def main():
    # The only live entry point is the reviewed protected workflow.
    # Never print exceptions (including provider strings or secret values).
    try:
        metrics=execute(os.environ)
        print('SEA_SHADOW_SUMMARY '+json.dumps(metrics,separators=(',',':'),sort_keys=True))
        return 0 if metrics['status'] in ('shadow_only','no_gap','no_eligible_games','diagnostic_validated') else 2
    except StageFailure as exc:
        print('SEA_SHADOW_STOP stage='+exc.stage+'; do not rerun')
        return 2
    except Exception:
        print('SEA_SHADOW_STOP stage=UNCLASSIFIED; do not rerun')
        return 2


if __name__=='__main__':
    sys.exit(main())

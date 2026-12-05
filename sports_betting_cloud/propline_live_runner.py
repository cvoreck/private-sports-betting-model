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
MAX_HISTORY = 320
SOURCE = 'sea-readonly-nhl-v1'


def fail():
    raise shadow.Refused('shadow gate rejected')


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
        if response.status != 200 or response.getheader('Content-Encoding','identity').lower() != 'identity':
            fail()
        raw = response.read(MAX_GH_RESPONSE+1)
        if len(raw)>MAX_GH_RESPONSE:
            fail()
        return strict_json(raw)
    finally:
        conn.close()


def exact_review(context, metadata, reviews, now, digest):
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
        fail()
    relevant = [r for r in reviews if isinstance(r,dict) and any(
        e.get('name')==pre.ENVIRONMENT for e in r.get('environments',[]) if isinstance(e,dict))]
    if len(relevant)!=1:
        fail()
    r=relevant[0]
    if (r.get('state')!='approved' or (r.get('user') or {}).get('login')!=REVIEWER
            or (r.get('user') or {}).get('id')!=REVIEWER_ID):
        fail()
    comment=r.get('comment')
    # Exactly one line. No secret values in comments.
    if not isinstance(comment,str) or len(comment)>512:
        fail()
    m=re.fullmatch(
        r'SEA_NHL_SHADOW_V1 ([0-9a-f]{40}) ([0-9]{1,20}) ([0-9]{4}-[0-9]{2}-[0-9]{2}) '
        r'([0-9]{1,4}) ([0-9]{1,4}) (\S{20,35}) ([0-9a-f]{64}) '
        r'FREE_NO_OVERAGE RESOURCES_OK OTHER_CLIENTS_CONTROLLED',comment.strip())
    if not m:
        fail()
    sha,run,day,limit,used,at,approved_digest=m.groups()
    limit,used=int(limit),int(used)
    stamp=odds.stamp(at)
    if (sha!=context.commit or run!=context.run_id or day!=now.date().isoformat()
            or approved_digest!=digest or not stamp or limit!=1000
            or not shadow.valid_observation(limit,used,stamp,now) or limit-used<103):
        fail()
    approval=pre.Approval(sha,run,day,True,True,True,True)
    pre.authorize(context,approval,now)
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


def model_and_policy(bundle,now):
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
    if (not isinstance(version,str) or not version.startswith(('nhl-context-v3-','rolling-homewin-v2-'))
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


def execute(env, *, clock=utcnow, get=github_get, transport=None):
    context=context_from_env(env)
    now=shadow.utc(clock())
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


def main():
    # The only live entry point is the reviewed protected workflow.
    # Never print exceptions (including provider strings or secret values).
    try:
        metrics=execute(os.environ)
        print('SEA_SHADOW_SUMMARY '+json.dumps(metrics,separators=(',',':'),sort_keys=True))
        return 0 if metrics['status'] in ('shadow_only','no_gap') else 2
    except Exception:
        print('SEA_SHADOW_STOP: a gate failed or execution was uncertain; do not rerun')
        return 2


if __name__=='__main__':
    sys.exit(main())

"""Review-only runner glue; do not run against production without approval."""
import json, os
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen
from sea_publisher_recovery import PT, decision, timestamp, eligible_schedule, never_executed
from sea_guarded_retry import schedule_slot, guarded_schedule, refuse, unexpected_refusal

PRIMARY='daily-top5.yml'
LEGACY='daily-top5-fixed.yml'
REPOSITORY='cvoreck/private-sports-betting-model'
MAX_METADATA_BYTES=2*1024*1024
CONTROL_PR=54
CONTROL_OWNER='cvoreck'


def get_json(path):
    if os.environ.get('GH_REPOSITORY')!=REPOSITORY or not path.startswith('/actions/'):
        raise ValueError('unexpected repository/path')
    req=Request('https://api.github.com/repos/'+REPOSITORY+path,headers={'Authorization':'Bearer '+os.environ['GH_TOKEN'],'Accept':'application/vnd.github+json','User-Agent':'sea-publisher-gate'})
    with urlopen(req,timeout=10) as response:
        raw=response.read(MAX_METADATA_BYTES+1)
    if len(raw)>MAX_METADATA_BYTES:
        raise ValueError('oversized metadata')
    result=json.loads(raw)
    if not isinstance(result,dict): raise ValueError('invalid metadata')
    return result


def history(now, run_id, fetch):
    """Bounded four workflow listings and eight prior-job requests. No pagination guessing.

    Owner-only event filter prevents arbitrary public comments from occupying the
    trusted same-day history budget. Schedule/manual histories remain separate.
    """
    if fetch('/actions/workflows/'+LEGACY).get('state') != 'disabled_manually':
        raise ValueError('legacy duplicate workflow not confirmed disabled')
    rows=[]; jobs={}
    listings=[(PRIMARY,'primary','&event=schedule'),
              (PRIMARY,'primary','&event=workflow_dispatch'),
              (PRIMARY,'primary','&event=issue_comment&actor='+CONTROL_OWNER),
              (LEGACY,'legacy','')]
    for workflow,tag,query in listings:
        response=fetch('/actions/workflows/'+workflow+'/runs?per_page=50'+query)
        batch=response.get('workflow_runs')
        if not isinstance(batch,list) or len(batch)>50 or type(response.get('total_count')) is not int or response['total_count']<len(batch):
            raise ValueError('missing run history')
        times=[timestamp(r.get('created_at')) for r in batch]
        if any(t is None for t in times) or any(a<b for a,b in zip(times,times[1:])):
            raise ValueError('unordered run history')
        if response['total_count']>len(batch) and (not times or times[-1].astimezone(PT).date()>=now.astimezone(PT).date()):
            raise ValueError('same-day history incomplete')
        for row,t in zip(batch,times):
            if t.astimezone(PT).date()!=now.astimezone(PT).date(): continue
            rid=str(row.get('id',''))
            if not rid.isdigit() or row.get('head_branch')!='main' or row.get('event') not in ('schedule','workflow_dispatch','issue_comment'):
                raise ValueError('untrusted run history')
            if query and row.get('event') != query.split('&')[1].split('=')[1]:
                raise ValueError('unexpected history event')
            if row.get('event')=='issue_comment' and (tag!='primary' or (row.get('actor') or {}).get('login')!=CONTROL_OWNER):
                raise ValueError('untrusted external run history')
            rows.append(dict(row,_workflow=tag))
            if rid==run_id or row.get('status')!='completed':continue
            if len(jobs)>=8: raise ValueError('prior-job request budget exceeded')
            data=fetch('/actions/runs/'+rid+'/jobs?filter=all&per_page=100')
            found=data.get('jobs')
            if not isinstance(found,list) or data.get('total_count')!=len(found): raise ValueError('incomplete job attempts')
            jobs[rid]=found
    return rows,jobs


def control_signal(now, env, event):
    """Exact dated owner command from trusted GitHub event file; no shell expansion."""
    if not isinstance(event,dict):
        return None
    issue, comment, sender = event.get('issue') or {}, event.get('comment') or {}, event.get('sender') or {}
    if (event.get('action')!='created' or (event.get('repository') or {}).get('full_name')!=REPOSITORY
        or issue.get('number')!=CONTROL_PR or not isinstance(issue.get('pull_request'),dict)
        or env.get('GITHUB_ACTOR')!=CONTROL_OWNER or env.get('GITHUB_TRIGGERING_ACTOR')!=CONTROL_OWNER
        or sender.get('login')!=CONTROL_OWNER or (comment.get('user') or {}).get('login')!=CONTROL_OWNER
        or comment.get('author_association')!='OWNER' or type(comment.get('id')) is not int or comment['id']<=0):
        return None
    created=timestamp(comment.get('created_at'))
    if created is None or created>now or created.astimezone(PT).date()!=now.astimezone(PT).date():
        return None
    body=comment.get('body')
    if body=='SEA_PUBLISHER_PROBE':
        return 'probe'
    if (body=='SEA_PUBLISHER_RUN '+now.astimezone(PT).date().isoformat()
        and 6<=created.astimezone(PT).hour<18):
        return 'run'
    return None


def gate(now,env,fetch,card_exists,collection_exists=None,event_payload=None):
    if env.get('GH_REPOSITORY')!=REPOSITORY or env.get('GITHUB_REF')!='refs/heads/main':
        raise ValueError('wrong repository/ref')
    rid=env.get('GH_RUN_ID','')
    if not rid.isdigit():raise ValueError('missing run ID')
    if env.get('EVENT_NAME')=='workflow_dispatch':
        # A manual replacement must use the same same-day spend and duplicate gates.
        # No optional-provider calls, even if manually dispatched in the morning.
        mode=env.get('RUN_MODE')
        if mode not in ('cached','full'):raise ValueError('invalid manual mode')
        meta=fetch('/actions/runs/'+rid)
        if (env.get('GITHUB_ACTOR')!='cvoreck' or env.get('GITHUB_TRIGGERING_ACTOR')!='cvoreck'
            or str(meta.get('id'))!=rid or meta.get('head_sha')!=env.get('GITHUB_SHA')
            or meta.get('head_branch')!='main' or meta.get('event')!='workflow_dispatch'
            or meta.get('path') not in ('.github/workflows/'+PRIMARY,'.github/workflows/'+PRIMARY+'@refs/heads/main')
            or meta.get('status')!='in_progress' or meta.get('run_attempt')!=1 or env.get('GITHUB_RUN_ATTEMPT')!='1'
            or (meta.get('repository') or {}).get('full_name')!=REPOSITORY
            or (meta.get('actor') or {}).get('login')!='cvoreck'):
            raise ValueError('unverified manual run')
        window=eligible_schedule(now,meta.get('created_at'),1)
        if window not in ('MORNING','LATE_RECOVERY'):
            return dict(run=False,collect=False,optional=False,reason=window)
        rows,jobs=history(now,rid,fetch)
        d=decision(now,meta.get('created_at'),1,rows,jobs,rid)
        d['collect']=d['collect'] and mode=='full'
        d['optional']=False
        d['settle']=d['run'] and all(never_executed(j) or any(s.get('name')=='Settle unresolved picks from previous days (ESPN only)' and s.get('conclusion')=='skipped' for s in (j.get('steps') or [])) for group in jobs.values() for j in group)
        d['reason']='MANUAL_'+mode.upper()+':'+d['reason']
    elif env.get('EVENT_NAME') in ('schedule','issue_comment'):
        event_name=env['EVENT_NAME']
        signal=None
        if event_name=='issue_comment':
            signal=control_signal(now,env,event_payload)
            if signal is None:
                return refuse('UNAUTHORIZED_CONTROL_SIGNAL')
            kind='external'
        else:
            kind, reason=schedule_slot(env,now.astimezone(PT))
            if kind is None:
                return refuse(reason)
        if not callable(collection_exists):
            return refuse('COLLECTION_STATE_UNVERIFIED')
        meta=fetch('/actions/runs/'+rid)
        if (str(meta.get('id'))!=rid or meta.get('head_sha')!=env.get('GITHUB_SHA') or meta.get('head_branch')!='main'
            or meta.get('event')!=event_name or meta.get('path') not in ('.github/workflows/'+PRIMARY,'.github/workflows/'+PRIMARY+'@refs/heads/main')
            or meta.get('status')!='in_progress' or meta.get('run_attempt')!=1 or env.get('GITHUB_RUN_ATTEMPT')!='1'
            or (meta.get('repository') or {}).get('full_name')!=REPOSITORY):
            raise ValueError('unverified scheduled run')
        if event_name=='issue_comment':
            if (meta.get('actor') or {}).get('login')!=CONTROL_OWNER:
                raise ValueError('unverified external actor')
            if signal=='probe':
                return refuse('EXTERNAL_TRANSPORT_PROBE')
            sent=timestamp(event_payload['comment']['created_at'])
            created=timestamp(meta.get('created_at'))
            if created is None or not timedelta(0)<=created-sent<=timedelta(hours=2):
                return refuse('EXTERNAL_SIGNAL_EXPIRED')
        window=eligible_schedule(now,meta.get('created_at'),1)
        if window not in ('MORNING','LATE_RECOVERY'):
            return dict(run=False,collect=False,optional=False,reason=window)
        rows,jobs=history(now,rid,fetch)
        d=decision(now,meta.get('created_at'),1,rows,jobs,rid)
        return guarded_schedule(d,kind,rows,jobs,rid,now.astimezone(PT).date().isoformat(),card_exists,collection_exists)
    else:raise ValueError('unsupported trigger')
    if d['run'] and card_exists(now.astimezone(PT).date().isoformat()):
        return refuse('ALREADY_PRESENT')
    return d


def main():
    import psycopg
    now=datetime.now(timezone.utc)
    state={}
    def read_state(day):
        if day in state: return state[day]
        with psycopg.connect(os.environ['DATABASE_URL'],connect_timeout=5) as conn:
            conn.execute('SET TRANSACTION READ ONLY')
            conn.execute("SET LOCAL statement_timeout='5s'")
            conn.execute("SET LOCAL lock_timeout='500ms'")
            conn.execute("SET LOCAL idle_in_transaction_session_timeout='10s'")
            row=conn.execute("""SELECT (EXISTS (SELECT 1 FROM picks WHERE date=%s AND kind='Hypothetical' AND rank IS NOT NULL) OR EXISTS (SELECT 1 FROM daily_card_runs WHERE card_date=%s::date)), (EXISTS (SELECT 1 FROM historical_collection_runs WHERE run_date=%s::date) OR EXISTS (SELECT 1 FROM historical_snapshots WHERE source='the-odds-api' AND category='daily_odds_cache' AND item_key=%s))""",(day,day,day,day)).fetchone()
            if row is None or len(row)!=2 or any(type(v) is not bool for v in row): raise ValueError('unverified database state')
            state[day]=row
            return row
    def card_exists(day): return read_state(day)[0]
    def collection_exists(day): return read_state(day)[1]
    try:
        event_payload=None
        if os.environ.get('EVENT_NAME')=='issue_comment':
            with open(os.environ['GITHUB_EVENT_PATH'],'rb') as event_file:
                raw=event_file.read(MAX_METADATA_BYTES+1)
            if len(raw)>MAX_METADATA_BYTES:
                raise ValueError('oversized event file')
            event_payload=json.loads(raw)
        d=gate(now,os.environ,get_json,card_exists,collection_exists,event_payload)
        # A manual full collection is also subject to the durable daily state check.
        if d['collect'] and collection_exists(now.astimezone(PT).date().isoformat()):
            d=refuse('COLLECTION_CLAIM_EXISTS')
        if 'settle' not in d: d['settle']=False
    except Exception:
        # Never log arbitrary upstream error messages or response contents.
        d=refuse('GATE_UNVERIFIED')
    # Refuse a run whose metadata work crosses the allowed day/window boundary.
    local=datetime.now(timezone.utc).astimezone(PT)
    if local.date()!=now.astimezone(PT).date() or (d['run'] and local.hour>=18):
        d=refuse('GATE_EXPIRED')
    if local.hour>=8: d['optional']=False
    with open(os.environ['GITHUB_OUTPUT'],'a',encoding='utf-8') as f:
        for key in ('run','collect','optional','settle'):f.write(f'{key}={str(d.get(key,False)).lower()}\n')
        f.write('day='+now.astimezone(PT).date().isoformat()+'\n')
        f.write('reason='+d['reason']+'\n')
    print('Run publishing pipeline:',d['run'],'; reason:',d['reason'])
    if not d['run'] and d['reason'] not in ('EARLY_SKIP','ALREADY_PRESENT') and 'DUPLICATE_PUBLISH_ATTEMPT' not in d['reason']:
        print('::warning::SEA publication not attempted: '+d['reason'])
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as f:
            f.write(f'### SEA publication gate\nPacific: {local.isoformat()}\n\nDecision: `{d["reason"]}`. This is not a committed publication receipt.\n')

    if os.environ.get('EVENT_NAME') in ('schedule','issue_comment') and unexpected_refusal(d['reason']):
        raise SystemExit(1)

if __name__=='__main__':main()

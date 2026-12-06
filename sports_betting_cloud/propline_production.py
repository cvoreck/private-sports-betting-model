"""Inactive production preparation. No automatic IO, secrets, imports by publisher, or DDL.
Only an authenticated scheduled caller may supply actual run and fresh quota evidence.
Do not wire until the account-wide caller inventory and quota observation are verified.
"""
import datetime as dt
import math
import re
import http.client
import ssl
import time
from dataclasses import dataclass

import propline_odds as odds
import propline_shadow as shadow
import propline_preflight as pre
import injury_fallbacks as injuries

WORKFLOW = '.github/workflows/daily-top5.yml'
PATHS = {'nhl_odds': odds.PATH,
         'cbb_injuries': '/v1/sports/basketball_ncaab/injuries',
         'cfb_injuries': '/v1/sports/football_ncaaf/injuries'}
COLLEGE = {'College Basketball':'cbb_injuries','College Football':'cfb_injuries'}
PROMOTED = ('nhl-context-v3-', 'rolling-homewin-v2-')


@dataclass(frozen=True)
class Evidence:
    limit: int
    used: int
    observed_at: dt.datetime
    free_no_overage: bool = False
    other_clients_controlled: bool = False
    resources_ok: bool = False
    # Attestation from a trusted observation source; not a dashboard API.
    authenticated: bool = False


def authorize(env, metadata, evidence, now):
    """Verify supplied actual GitHub metadata. Caller must fetch it via trusted API."""
    now=shadow.utc(now)
    sha=env.get('GITHUB_SHA','')
    run=env.get('GITHUB_RUN_ID','')
    if not (env.get('GITHUB_ACTIONS')=='true'
            and env.get('GITHUB_REPOSITORY')==pre.REPOSITORY
            and env.get('GITHUB_REF')=='refs/heads/main'
            and env.get('GITHUB_WORKFLOW_REF')==pre.REPOSITORY+'/'+WORKFLOW+'@refs/heads/main'
            and env.get('GITHUB_WORKFLOW_SHA')==sha
            and env.get('GITHUB_EVENT_NAME')=='schedule'
            and env.get('GITHUB_RUN_ATTEMPT')=='1'
            and re.fullmatch(r'[0-9a-f]{40}',sha)
            and re.fullmatch(r'[0-9]{1,20}',run)
            and isinstance(metadata,dict)
            and str(metadata.get('id'))==run
            and metadata.get('head_sha')==sha
            and metadata.get('head_branch')=='main'
            and metadata.get('path') in (WORKFLOW,WORKFLOW+'@refs/heads/main')
            and metadata.get('event')=='schedule'
            and metadata.get('run_attempt')==1
            and metadata.get('status')=='in_progress'
            and (metadata.get('repository') or {}).get('full_name')==pre.REPOSITORY
            and (metadata.get('head_repository') or {}).get('full_name')==pre.REPOSITORY
            and 6<=now.astimezone(odds.PT).hour<=7
            and isinstance(evidence,Evidence)
            and evidence.authenticated is True
            and evidence.free_no_overage is True
            and evidence.other_clients_controlled is True
            and evidence.resources_ok is True
            and evidence.limit==1000
            and shadow.valid_observation(evidence.limit,evidence.used,evidence.observed_at,now)
            and evidence.limit-evidence.used>=103):
        raise shadow.Refused('production optional calls unavailable')
    return shadow.Run('scheduled:'+run,approved=True,first_scheduled=True)


class PersistentLedger(shadow.Ledger):
    """PostgreSQL only. One daily row; claims commit before network, no refund."""
    def __init__(self,connect):
        super().__init__(connect,'postgres')

    def finish(self,run,slot,day,headers,now):
        now=shadow.utc(now)
        h={k.lower():v for k,v in headers.items()}
        limit,used,left=(int(h['x-daily-'+k]) for k in ('limit','used','remaining'))
        minimum=102 if slot=='nhl_odds' else 100
        if (slot not in shadow.SLOTS or now.date().isoformat()!=day or limit!=1000
                or not shadow.valid_observation(limit,used,now,now)
                or left!=limit-used or left<minimum):
            raise shadow.Refused('quota response rejected')
        if 'x-daily-reset' in h:
            reset=dt.datetime.combine(now.date()+dt.timedelta(days=1),dt.time(),tzinfo=dt.timezone.utc)
            if int(h['x-daily-reset'])!=int(reset.timestamp()):
                raise shadow.Refused('quota reset rejected')
        with self.tx() as c:
            n=self.sql(c,"""UPDATE propline_daily_budget SET used_n=?,observed_at=?,inflight=''
               WHERE utc_day=? AND run_id=? AND inflight=? AND blocked=0 AND limit_n=?
               AND used_n=?""",(used,now.isoformat(),day,run.run_id,slot,limit,used-1)).rowcount
            if n!=1:
                raise shadow.Refused('quota increment or lost claim')


def transport(slot,cap,key,*,factory=http.client.HTTPSConnection,clock=time.monotonic):
    """One fixed request, never retries, no raw logging; caller must own a claim."""
    if slot not in PATHS or type(cap) is not int or not 0<cap<=shadow.CAPS[slot]:
        raise shadow.OptionalFailure('PROPLINE_SCOPE')
    if not isinstance(key,str) or not 1<=len(key)<=512 or any(not 33<=ord(c)<=126 for c in key):
        raise shadow.OptionalFailure('PROPLINE_CREDENTIAL')
    conn=None
    deadline=clock()+20
    try:
        conn=factory(odds.HOST,timeout=5,context=ssl.create_default_context())
        conn.request('GET',PATHS[slot],headers={'X-API-Key':key,'Accept':'application/json','Accept-Encoding':'identity'})
        r=conn.getresponse()
        if r.status!=200:
            raise shadow.OptionalFailure('PROPLINE_HTTP_'+str(r.status))
        if clock()>=deadline:
            raise shadow.OptionalFailure('PROPLINE_TRANSPORT')
        # Retain the conservative >=102 header threshold for all three slots.
        # This may skip optional injuries early rather than weaken the reserve.
        try:
            headers,length=pre.strict_headers(r,cap)
        except Exception:
            raise shadow.OptionalFailure('PROPLINE_HEADERS') from None
        raw=bytearray()
        while True:
            if clock()>=deadline:
                raise shadow.OptionalFailure('PROPLINE_BODY')
            chunk=r.read1(min(65536,cap+1-len(raw)))
            if not isinstance(chunk,bytes) or clock()>=deadline:
                raise shadow.OptionalFailure('PROPLINE_BODY')
            raw.extend(chunk)
            if len(raw)>cap:
                raise shadow.OptionalFailure('PROPLINE_BODY')
            if not chunk:
                break
        if length is not None and len(raw)!=length:
            raise shadow.OptionalFailure('PROPLINE_BODY')
        return headers,bytes(raw)
    except shadow.OptionalFailure:
        raise
    except Exception:
        raise shadow.OptionalFailure('PROPLINE_TRANSPORT') from None
    finally:
        if conn is not None:
            conn.close()


def eligible_nhl(primary,board,promoted,predictions,now):
    """Initial production scope: existing primary IDs only, verified and predicted.
    predictions is a trusted in-memory mapping of existing publisher rows by
    (primary event ID, team name). No extra collection or model inference here.
    """
    if not (isinstance(promoted,str) and promoted.startswith(PROMOTED)
            and isinstance(primary,list) and len(primary)<=pre.MAX_EVENTS
            and isinstance(predictions,dict)):
        return []
    games=pre.fixtures(board,now)
    # Require actual scheduled status, not merely a pregame state.
    scheduled={odds.identity(e.get('id')) for e in board if isinstance(e,dict)
               and len(e.get('competitions') or [])==1
               and ((e['competitions'][0].get('status') or e.get('status') or {}).get('type') or {}).get('name')=='STATUS_SCHEDULED'}
    result=[]
    for g in games:
        if g['espn_id'] not in scheduled or any(odds.reversed_game(p,g) for p in primary if isinstance(p,dict)):
            continue
        matches=odds.primary_matches(primary,g)
        if len(matches)!=1:
            continue
        p=matches[0]; eid=odds.identity(p.get('id'))
        if (not eid or p.get('sport_key')!=odds.SPORT or not odds.current(p,now)
                or sum(isinstance(x,dict) and odds.identity(x.get('id'))==eid for x in primary)!=1
                or not odds.BOOKS.keys()-odds.occupied(p)):
            continue
        values=[]
        for team in (p['home_team'],p['away_team']):
            pred=predictions.get((eid,team))
            if not isinstance(pred,dict) or pred.get('model_version')!=promoted:
                break
            at=odds.stamp(pred.get('generated_at')); prob=pred.get('estimated_prob')
            if (not at or not 0<=(now-at).total_seconds()<=3600
                    or type(prob) not in (int,float) or not math.isfinite(prob) or not 0<prob<1):
                break
            values.append(prob)
        if len(values)==2 and abs(sum(values)-1)<=1e-6:
            result.append(g)
    return result


class PreparedFallback:
    """Single scheduled caller seam, inactive until wired. Fail open to primary.
    Raw provider data remains ephemeral. Any uncertain error stops optional IO.
    """
    def __init__(self,ledger,run,clock,send):
        self.ledger,self.run,self.clock,self.send=ledger,run,clock,send
        self.session=shadow.Session(ledger,run,clock)
        self.stopped=False
        self.injury_cache={}

    @classmethod
    def start(cls,*,connect,env,metadata,evidence,clock,send):
        try:
            now=shadow.utc(clock())
            run=authorize(env,metadata,evidence,now)
            ledger=PersistentLedger(connect)
            ledger.open_day(run,now,evidence.limit,evidence.used,evidence.observed_at)
            return cls(ledger,run,clock,send)
        except Exception:
            return None

    def nhl_delta(self,primary,board,promoted,predictions):
        if self.stopped:
            return []
        try:
            games=eligible_nhl(primary,board,promoted,predictions,shadow.utc(self.clock()))
            if not games:
                return []
            delta=self.session.nhl(primary,games,self.send)
            now=shadow.utc(self.clock())
            # Revalidate at consumption; no provider-only identities in this stage.
            still=eligible_nhl(primary,board,promoted,predictions,now)
            ids={g['espn_id'] for g in still}
            result=[]
            for e in delta:
                if e['new_event'] or e['espn_id'] not in ids or not odds.current(e,now):
                    continue
                e['bookmakers']=[b for b in e['bookmakers'] if all(
                    odds.stamp(m.get('last_update')) and -120<=(now-odds.stamp(m['last_update'])).total_seconds()<=900
                    for m in b['markets'])]
                if e['bookmakers']:
                    result.append(e)
            # Collision check only; primary is never mutated.
            shadow.combined_events(primary,result)
            return result
        except Exception:
            self.stopped=True
            return []

    def college_reports(self,sport,event,start):
        if self.stopped or sport not in COLLEGE:
            return {}
        try:
            now=shadow.utc(self.clock())
            if not injuries.conference_event_eligible(event,start,now):
                return {}
            slot=COLLEGE[sport]
            if slot not in self.injury_cache:
                def consume(headers,raw):
                    obj=odds.strict_json(raw)
                    if not isinstance(obj,dict) or not isinstance(obj.get('players'),list):
                        raise shadow.Refused('invalid injury data')
                    return tuple(x for x in obj['players'] if isinstance(x,dict))
                self.injury_cache[slot]=self.session.request(slot,self.send,consume)
            return injuries.college_reports(event,self.injury_cache[slot],start,shadow.utc(self.clock()))
        except Exception:
            self.stopped=True
            return {}

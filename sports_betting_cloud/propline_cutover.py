"""Inactive atomic cutover seam. No credential lookup, quota probe, or production IO.
Caller must supply authenticated quota/resource evidence and verified metadata.
"""
import datetime as dt
import math
import re
from dataclasses import dataclass

import propline_odds as odds
import propline_preflight as pre
import propline_shadow as shadow
import propline_production as prod
import injury_fallbacks as injuries


@dataclass(frozen=True)
class Handoff:
    run_id: str
    commit: str
    generated_at: dt.datetime
    board: list
    predictions: dict


def build_handoff(rows, env, now):
    """Compact same-process handoff of already verified and saved predictions."""
    now=shadow.utc(now)
    run_id=env.get('GITHUB_RUN_ID','')
    commit=env.get('GITHUB_SHA','')
    if not (re.fullmatch(r'[0-9]{1,20}',run_id) and re.fullmatch(r'[0-9a-f]{40}',commit)
            and len(rows)<=pre.MAX_EVENTS):
        return None
    board=[]; predictions={}; seen=set(); event_ids=set()
    for event,e,version,p,generated in rows:
        g=pre.espn_fixture(e,now)
        if not g or not odds.same_game(event,g):
            continue
        status=((e['competitions'][0].get('status') or e.get('status') or {}).get('type') or {})
        eid=odds.identity(event.get('id'))
        if (status.get('name')!='STATUS_SCHEDULED' or not eid
                or not isinstance(version,str) or not version.startswith(prod.PROMOTED)
                or type(p) not in (int,float) or not math.isfinite(p) or not 0<p<1
                or shadow.utc(generated)!=now):
            continue
        if eid in event_ids or g['espn_id'] in seen:
            return None
        event_ids.add(eid); seen.add(g['espn_id'])
        board.append(dict(id=g['espn_id'],date=g['commence_time'],season={'type':2},
            competitions=[dict(status={'type':{'state':'pre','completed':False,'name':'STATUS_SCHEDULED'}},
                competitors=[dict(homeAway=side,team={'id':g[side+'_team_id'],
                    'displayName':g[side+'_team']}) for side in ('home','away')])]))
        for team,prob in ((event['home_team'],p),(event['away_team'],1-p)):
            predictions[(eid,team)]=dict(model_version=version,estimated_prob=prob,generated_at=now.isoformat())
    return Handoff(run_id,commit,now,board,predictions)


def merge_nhl(primary,promoted,handoff,fallback,now):
    """No mutation or source spoofing: trust only validated delta provenance."""
    try:
        if (not isinstance(handoff,Handoff)
                or fallback.run.run_id!='scheduled:'+handoff.run_id
                or not 0<=(shadow.utc(now)-handoff.generated_at).total_seconds()<=3600
                or not handoff.board):
            return primary,set()
        delta=fallback.nhl_delta(primary,handoff.board,promoted,handoff.predictions)
        if not delta:
            return primary,set()
        if any(e.get('new_event') is not False for e in delta):
            raise shadow.Refused('provider-only production event')
        slots={(e['id'],b['key'],m['key']) for e in delta for b in e['bookmakers'] for m in b['markets']}
        if any(m.get('source')!='propline' or m.get('key')!='h2h'
               for e in delta for b in e['bookmakers'] for m in b['markets']):
            raise shadow.Refused('unexpected optional source')
        return shadow.combined_events(primary,delta),slots
    except Exception:
        fallback.stopped=True
        return primary,set()


def merge_college(fallback,sport,event,existing,home,away,start):
    """Existing ESPN reports win; no legacy direct provider fetch."""
    out={team:list((existing or {}).get(team) or [])[:8] for team in (home,away)}
    try:
        reports=fallback.college_reports(sport,event,start)
        for team in (home,away):
            seen={injuries.norm(x.get('player')) for x in out[team]}
            for entry in reports.get(team,[]):
                identity=injuries.norm(entry.get('player'))
                if identity and identity not in seen and len(out[team])<8:
                    out[team].append(entry);seen.add(identity)
        return out
    except Exception:
        fallback.stopped=True
        return {team:list((existing or {}).get(team) or [])[:8] for team in (home,away)}


def staged_run(*,generate,publish,start_optional,env):
    """Future same-run orchestration; no current workflow calls this.
    start_optional must authenticate actual run metadata and fresh account/resource
    observations. It is NOT implemented as a midnight assumption.
    """
    handoffs=[]
    generate(nhl_handoff_sink=handoffs.append)
    handoff=handoffs[0] if len(handoffs)==1 else None
    fallback=None
    try:
        fallback=start_optional()
        if handoff is not None and (handoff.run_id!=env.get('GITHUB_RUN_ID')
                or handoff.commit!=env.get('GITHUB_SHA')):
            handoff=None
    except Exception:
        fallback=None; handoff=None
    return publish(fallback=fallback,nhl_handoff=handoff)

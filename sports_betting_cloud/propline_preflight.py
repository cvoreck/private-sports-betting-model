"""Inactive, bounded NHL shadow caller; no CLI, secret lookup or workflow entry point.

The caller must supply independently authenticated GitHub context, quota and
free-plan evidence. Dataclasses are not themselves a security boundary.
Nothing here writes picks or reads a production database.
"""
import datetime as dt
import http.client
import json
import re
import ssl
import time
from dataclasses import dataclass

import propline_odds as odds
import propline_shadow as shadow

REPOSITORY = 'cvoreck/private-sports-betting-model'
ENVIRONMENT = 'sea-propline-shadow'
WORKFLOW = '.github/workflows/propline-live-shadow.yml'  # proposed, not installed
MAX_BODY = odds.MAX_RESPONSE
MAX_INPUT = 512 * 1024
MAX_EVENTS = 128
MAX_OUTPUT = odds.MAX_COMPACT
CRITICAL = ('x-daily-limit', 'x-daily-used', 'x-daily-remaining',
            'content-length', 'content-encoding', 'transfer-encoding', 'x-daily-reset')


@dataclass(frozen=True)
class Context:
    repository: str
    workflow: str
    environment: str
    commit: str
    run_id: str
    event: str
    attempt: int


@dataclass(frozen=True)
class Approval:
    commit: str
    run_id: str
    day: str
    approved: bool = False
    free_plan_confirmed: bool = False
    isolated_ledger_confirmed: bool = False
    no_paid_overage_confirmed: bool = False
    research_only: bool = False


def authorize(context, approval, now):
    """Requires a single explicitly reviewed manual run, not a fake schedule."""
    now = shadow.utc(now)
    if not (approval.approved is True and approval.free_plan_confirmed is True
            and approval.isolated_ledger_confirmed is True
            and approval.no_paid_overage_confirmed is True
            and context.repository == REPOSITORY and context.workflow == WORKFLOW
            and context.environment == ENVIRONMENT
            and context.event == 'workflow_dispatch' and type(context.attempt) is int
            and context.attempt == 1
            and isinstance(context.commit, str) and re.fullmatch(r'[0-9a-f]{40}', context.commit)
            and context.commit == approval.commit
            and isinstance(context.run_id, str) and re.fullmatch(r'[0-9]{1,20}', context.run_id)
            and context.run_id == approval.run_id
            and approval.day == now.date().isoformat()
            and (approval.research_only is True or 6 <= now.astimezone(odds.PT).hour <= 7)):
        raise shadow.Refused('protected single-run approval unavailable')
    return shadow.Run('shadow:' + context.run_id, approved=True, manual_shadow=True, research_shadow=approval.research_only)


def strict_headers(response, cap):
    """Reject ambiguous framing or quota data before body reads."""
    h = {}
    for name, value in response.getheaders():
        name = name.lower()
        if name not in CRITICAL:
            continue
        if name in h or not isinstance(value, str):
            raise shadow.Refused('ambiguous header')
        h[name] = value.strip()
    nums = []
    for name in CRITICAL[:3]:
        if not re.fullmatch(r'[0-9]{1,4}', h.get(name, '')):
            raise shadow.Refused('invalid quota header')
        nums.append(int(h[name]))
    limit, used, left = nums
    if not (0 < limit <= 1000 and 0 <= used <= limit and left == limit-used and left >= 102):
        raise shadow.Refused('quota reserve unavailable')
    if h.get('content-encoding', 'identity').lower() != 'identity':
        raise shadow.Refused('encoding rejected')
    length = h.get('content-length')
    if length is not None:
        if not re.fullmatch(r'[0-9]{1,10}', length) or int(length) > cap:
            raise shadow.Refused('declared body exceeds cap')
        length = int(length)
    transfer = h.get('transfer-encoding')
    if transfer is not None and (transfer.lower() != 'chunked' or length is not None):
        raise shadow.Refused('ambiguous transfer framing')
    return h, length


def bounded_transport(slot, cap, key, *, connection_factory=None, clock=time.monotonic):
    """Exactly one fixed HTTPS GET. No redirects, retries, proxy or raw logging.

    Socket timeout plus cooperative elapsed-time checks, not a hard wall-clock
    deadline on DNS/TLS. Application body cap, not a network billing guarantee.
    """
    if slot != 'nhl_odds' or type(cap) is not int or not 0 < cap <= MAX_BODY:
        raise shadow.OptionalFailure('PROPLINE_SCOPE')
    if not isinstance(key, str) or not 1 <= len(key) <= 512 or any(not 33 <= ord(c) <= 126 for c in key):
        raise shadow.OptionalFailure('PROPLINE_CREDENTIAL')
    factory = connection_factory or http.client.HTTPSConnection
    deadline = clock() + 20
    conn = None
    try:
        conn = factory(odds.HOST, timeout=5, context=ssl.create_default_context())
        conn.request('GET', odds.PATH, headers={'X-API-Key': key,
                     'Accept': 'application/json', 'Accept-Encoding': 'identity'})
        response = conn.getresponse()
        if response.status != 200:
            raise shadow.OptionalFailure('PROPLINE_HTTP_'+str(response.status))
        if clock() >= deadline:
            raise shadow.OptionalFailure('PROPLINE_TRANSPORT')
        try:
            headers, length = strict_headers(response, cap)
        except Exception:
            raise shadow.OptionalFailure('PROPLINE_HEADERS') from None
        body = bytearray()
        while True:
            if clock() >= deadline:
                raise shadow.OptionalFailure('PROPLINE_BODY')
            chunk = response.read1(min(65536, cap + 1 - len(body)))
            if not isinstance(chunk, bytes) or clock() >= deadline:
                raise shadow.OptionalFailure('PROPLINE_BODY')
            body.extend(chunk)
            if len(body) > cap:
                raise shadow.OptionalFailure('PROPLINE_BODY')
            if not chunk:
                break
        if length is not None and len(body) != length:
            raise shadow.OptionalFailure('PROPLINE_BODY')
        return headers, bytes(body)
    except shadow.OptionalFailure:
        raise
    except Exception:
        raise shadow.OptionalFailure('PROPLINE_TRANSPORT') from None
    finally:
        if conn is not None:
            conn.close()


def espn_fixture(event, now, final=False, target_day=None):
    """Construct oriented identity from a supplied independently sourced NHL board."""
    if not isinstance(event, dict) or (event.get('season') or {}).get('type') != 2:
        return None
    eid = odds.identity(event.get('id'))
    start = odds.stamp(event.get('date'))
    if not eid or not re.fullmatch(r'[0-9]{1,20}', eid) or not start:
        return None
    comps = event.get('competitions') or []
    if len(comps) != 1:
        return None
    comp = comps[0]
    status = (comp.get('status') or event.get('status') or {}).get('type') or {}
    if final:
        if (status.get('completed') is not True or status.get('state') != 'post'
                or status.get('name') not in ('STATUS_FINAL','STATUS_FINAL_OVERTIME','STATUS_FINAL_SHOOTOUT')):
            return None
    elif status.get('completed') is not False or status.get('state') != 'pre':
        return None
    teams = comp.get('competitors') or []
    if len(teams) != 2 or {t.get('homeAway') for t in teams} != {'home','away'}:
        return None
    home, away = (next(t for t in teams if t['homeAway'] == side)['team']
                  for side in ('home','away'))
    hid, aid = odds.identity(home.get('id')), odds.identity(away.get('id'))
    hn, an = home.get('displayName'), away.get('displayName')
    if (not hid or not aid or hid == aid or not odds.norm(hn) or not odds.norm(an)
            or odds.norm(hn) == odds.norm(an)):
        return None
    result = dict(espn_id=eid, sport_key=odds.SPORT, regular_season=True,
                  verification_source='espn', home_team=hn, away_team=an,
                  home_team_id=hid, away_team_id=aid, commence_time=start.isoformat())
    if not final and not odds.current(result, now, target_day):
        return None
    return result


def fixtures(events, now, target_day=None):
    if not isinstance(events, list) or len(events) > MAX_EVENTS:
        raise shadow.Refused('ESPN fixture input limit')
    rows = []
    for event in events:
        try:
            row = espn_fixture(event, now, target_day=target_day)
        except (TypeError, KeyError, AttributeError, ValueError):
            continue
        if row:
            rows.append(row)
    return odds.verified_games(rows, now, target_day)


def grade_shadow(pick, identity, finals, now, settlement):
    """Use actual ESPN ID + team IDs + date before existing pure grading.
    Return a result only, never update the production ledger.
    """
    try:
        if pick.get('shadow_only') is not True or pick.get('market') != 'h2h':
            return None
        if odds.identity(pick.get('espn_id')) != identity['espn_id']:
            return None
        if pick.get('selection') not in (identity['home_team'], identity['away_team']):
            return None
        if not isinstance(finals,list) or len(finals)>MAX_EVENTS:
            return None
        matches = [e for e in finals if odds.identity(e.get('id')) == identity['espn_id']]
        if len(matches) != 1:
            return None
        final = espn_fixture(matches[0], now, final=True)
        if final is None or any(final[k] != identity[k] for k in
                                ('home_team_id','away_team_id','espn_id')):
            return None
        original_start = odds.stamp(identity['commence_time'])
        final_start = odds.stamp(final['commence_time'])
        if (not original_start or not final_start or final_start > now
                or abs((final_start-original_start).total_seconds()) > 3600
                or final_start.astimezone(odds.PT).date() != original_start.astimezone(odds.PT).date()):
            return None
        if not odds.same_game(final,identity):
            return None
        parsed = settlement.teams_and_scores(matches[0])
        return settlement.grade_pick(pick,parsed) if parsed else None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


def run_shadow(*, context, approval, ledger, clock, quota, primary, espn_events,
               promoted_version, predict, policy, transport, target_day=None):
    """No production IO. Injected transport is called only after explicit gates.
    Caller must use an isolated ledger and reviewed inputs; no secret discovery.
    """
    now = shadow.utc(clock())
    run = authorize(context,approval,now)
    if approval.research_only:
        if (type(target_day) is not dt.date or target_day not in (now.astimezone(odds.PT).date(),now.astimezone(odds.PT).date()+dt.timedelta(days=1))
                or promoted_version != 'nhl-research-candidate-20261130'):
            raise shadow.Refused('research target or model rejected')
    elif target_day is not None:
        raise shadow.Refused('target override requires research approval')
    if (not isinstance(primary,list) or len(primary)>MAX_EVENTS
            or len(json.dumps([primary,espn_events],separators=(',', ':')).encode())>MAX_INPUT
            or any(not isinstance(e,dict) or e.get('sport_key',odds.SPORT)!=odds.SPORT for e in primary)):
        raise shadow.Refused('input cap or sport rejected')
    games = fixtures(espn_events,now,target_day)
    if not odds.needs_fallback(primary,games,now,target_day):
        return {'status':'no_gap','requests':0,'picks':[],'identities':[]}
    ledger.open_day(run,now,*quota)
    session = shadow.Session(ledger,run,clock)
    attempts = 0
    def counted(slot,cap):
        nonlocal attempts
        attempts += 1
        return transport(slot,cap)
    try:
        delta = session.nhl(primary,games,counted,target_day)
    except shadow.Refused as exc:
        # Uncertain response or denied claim: no retry and no optional data.
        stage=exc.stage if isinstance(exc,shadow.OptionalFailure) else 'PROPLINE_UNCLASSIFIED'
        return {'status':'optional_stopped','requests':attempts,'picks':[],'identities':[],
                'failure_stage':stage}
    now = shadow.utc(clock())
    # Recheck provider quote freshness at ranking, not only at request start.
    for d in delta:
        for b in d['bookmakers']:
            b['markets'] = [m for m in b['markets'] if
                odds.stamp(m.get('last_update')) is not None and
                -120 <= (now-odds.stamp(m['last_update'])).total_seconds() <= 900]
        d['bookmakers'] = [b for b in d['bookmakers'] if b['markets']]
    delta = [d for d in delta if d['bookmakers'] and (not approval.research_only or odds.current(d,now,target_day))]
    picks = shadow.rehearse(primary,delta,games,now,promoted_version,predict,policy,target_day=target_day,research_only=approval.research_only)
    # Retain only provider-derived shadow selections and corresponding ESPN identity.
    picks = [p for p in picks if p.get('odds_source') == 'PropLine']
    ids = [g for g in games if g['espn_id'] in {p['espn_id'] for p in picks}]
    result = {'status':'shadow_only','requests':attempts,'picks':picks,'identities':ids,
              'accepted_events':len(delta),
              'accepted_moneylines':sum(len(b['markets']) for d in delta for b in d['bookmakers'])}
    if len(json.dumps(result,separators=(',', ':')).encode())>MAX_OUTPUT:
        raise shadow.Refused('shadow report cap exceeded')
    return result

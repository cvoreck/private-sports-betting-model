"""Offline-only shared credit ledger and NHL prediction/publication rehearsal.
No environment credentials, network transport, workflow or production DB setup.
A trusted caller must provide the connection factory and simulated transports.
"""
import copy
import datetime as dt
import json
import math
from contextlib import contextmanager
from dataclasses import dataclass
import propline_odds as odds

SLOTS = {'nhl_odds': 1, 'cbb_injuries': 2, 'cfb_injuries': 4}
CAPS = {'nhl_odds': odds.MAX_RESPONSE, 'cbb_injuries': 2*1024**2, 'cfb_injuries': 2*1024**2}
SCHEMA = '''CREATE TABLE IF NOT EXISTS propline_daily_budget (
 utc_day TEXT PRIMARY KEY, pacific_day TEXT UNIQUE NOT NULL, run_id TEXT NOT NULL,
 mask INTEGER NOT NULL, inflight TEXT NOT NULL, blocked INTEGER NOT NULL,
 limit_n INTEGER NOT NULL, used_n INTEGER NOT NULL, observed_at TEXT NOT NULL)'''


class Refused(odds.Refused):
    pass


# Public diagnostics carry only fixed categories, never raw exception text.
OPTIONAL_STAGES = frozenset((
    'PROPLINE_SCOPE', 'PROPLINE_CREDENTIAL', 'PROPLINE_TRANSPORT',
    'PROPLINE_HEADERS', 'PROPLINE_BODY', 'PROPLINE_JSON',
    'PROPLINE_MATCHING', 'PROPLINE_QUOTA', 'PROPLINE_CLAIM',
    'PRE_PROPLINE_FRESHNESS', 'PROPLINE_UNCLASSIFIED',
)) | frozenset('PROPLINE_HTTP_' + str(n) for n in
    (301, 302, 307, 308, 400, 401, 403, 404, 429, 500, 502, 503, 504)) | {'PROPLINE_HTTP_OTHER'}


class OptionalFailure(Refused):
    def __init__(self, stage):
        self.stage = stage if stage in OPTIONAL_STAGES else 'PROPLINE_UNCLASSIFIED'
        super().__init__('optional provider stopped')


def utc(t):
    if not isinstance(t, dt.datetime) or t.tzinfo is None:
        raise Refused('aware timestamp required')
    return t.astimezone(dt.timezone.utc)


def valid_observation(limit, used, at, now):
    return (type(limit) is int and type(used) is int and 0 < limit <= 1000
            and 0 <= used <= limit and utc(at).date() == utc(now).date()
            and 0 <= (utc(now)-utc(at)).total_seconds() <= 300)


@dataclass(frozen=True)
class Run:
    run_id: str
    approved: bool = False
    first_scheduled: bool = False
    manual_shadow: bool = False
    research_shadow: bool = False


def run_allowed(run, slot=None):
    if run.approved is not True or (run.research_shadow and (not run.manual_shadow or run.first_scheduled)):
        return False
    if run.first_scheduled is True and run.manual_shadow is False:
        return True
    return (run.manual_shadow is True and run.first_scheduled is False
            and slot in (None, 'nhl_odds'))


class Ledger:
    """DB-API transactional reference. SQLite tests; PostgreSQL dialect staged.
    Provisioning is explicit in tests only. One shared table/account, no retries.
    Production role, schema, authoritative clock/run identity and actual cross-run
    DB integration must be separately approved and tested before activation.
    """
    def __init__(self, connect, dialect='sqlite'):
        if dialect not in ('sqlite', 'postgres'):
            raise ValueError('unsupported dialect')
        self.connect, self.dialect = connect, dialect

    @contextmanager
    def tx(self):
        c = self.connect()
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def sql(self, c, query, args=()):
        if self.dialect == 'postgres':
            query = query.replace('propline_daily_budget', 'sea_propline_internal.propline_daily_budget').replace('?', '%s')
        return c.execute(query, args)

    def open_day(self, run, now, limit, used, at):
        now = utc(now)
        local = now.astimezone(odds.PT)
        if (not run_allowed(run) or not isinstance(run.run_id, str)
                or not run.run_id or len(run.run_id)>128 or not (run.research_shadow or 6 <= local.hour <= 7)
                or not valid_observation(limit, used, at, now) or limit-used < 103):
            raise Refused('day authorization unavailable')
        day = now.date().isoformat()
        with self.tx() as c:
            self.sql(c, 'INSERT INTO propline_daily_budget VALUES (?,?,?,0,\'\',0,?,?,?) ON CONFLICT DO NOTHING',
                     (day, local.date().isoformat(), run.run_id, limit, used, utc(at).isoformat()))
            row = self.sql(c, 'SELECT run_id, blocked FROM propline_daily_budget WHERE utc_day=?', (day,)).fetchone()
            if row is None or tuple(row) != (run.run_id, 0):
                raise Refused('day already reserved or blocked')
        return day

    def claim(self, run, slot, now):
        now = utc(now)
        if (slot not in SLOTS or not run_allowed(run, slot)
                or not (run.research_shadow or 6 <= now.astimezone(odds.PT).hour <= 7)):
            raise Refused('slot not authorized')
        day = now.date().isoformat()
        with self.tx() as c:
            row = self.sql(c, 'SELECT limit_n,used_n,observed_at FROM propline_daily_budget WHERE utc_day=? AND run_id=?', (day,run.run_id)).fetchone()
            if row is None or not valid_observation(row[0],row[1],odds.stamp(row[2]),now):
                raise Refused('no fresh shared quota')
            minimum = 103 if slot == 'nhl_odds' else 101
            n = self.sql(c, '''UPDATE propline_daily_budget SET mask=mask|?,inflight=?
                WHERE utc_day=? AND run_id=? AND blocked=0 AND inflight='' AND (mask & ?)=0
                AND limit_n=? AND used_n=? AND observed_at=? AND limit_n-used_n>=?''',
                (SLOTS[slot],slot,day,run.run_id,SLOTS[slot],*row,minimum)).rowcount
            if n != 1:
                raise Refused('shared slot unavailable')
        return day

    def finish(self, run, slot, day, headers, now):
        now = utc(now)
        h = {k.lower():v for k,v in headers.items()}
        vals = [int(h['x-daily-'+k]) for k in ('limit','used','remaining')]
        limit,used,left = vals
        if now.date().isoformat()!=day or not valid_observation(limit,used,now,now) or left!=limit-used or left<100:
            raise Refused('quota response rejected')
        with self.tx() as c:
            n = self.sql(c, '''UPDATE propline_daily_budget SET used_n=?,observed_at=?,inflight=''
                 WHERE utc_day=? AND run_id=? AND inflight=? AND blocked=0 AND limit_n=? AND used_n<?''',
                 (used,now.isoformat(),day,run.run_id,slot,limit,used)).rowcount
            if n!=1:
                raise Refused('quota regression or lost claim')

    def block(self, run, day):
        with self.tx() as c:
            self.sql(c,'UPDATE propline_daily_budget SET blocked=1 WHERE utc_day=? AND run_id=?',(day,run.run_id))


class Session:
    """One shared ledger for all three request types; transport must be injected."""
    def __init__(self, ledger, run, clock):
        self.ledger,self.run,self.clock = ledger,run,clock

    def request(self, slot, transport, consume):
        try:
            day=self.ledger.claim(self.run,slot,self.clock())
        except Refused:
            raise OptionalFailure('PROPLINE_CLAIM') from None
        stage='PROPLINE_TRANSPORT'
        try:
            headers,raw=transport(slot,CAPS[slot])
            stage='PROPLINE_BODY'
            if not isinstance(raw,bytes) or len(raw)>CAPS[slot]:
                raise Refused('response exceeds cap')
            stage='PROPLINE_JSON'
            result=consume(headers,raw)
            stage='PROPLINE_QUOTA'
            self.ledger.finish(self.run,slot,day,headers,self.clock())
            return result
        except Exception as exc:
            # If persisting the block fails, the committed in-flight marker still
            # prevents subsequent claims. Never retry transport or refund a slot.
            self.ledger.block(self.run,day)
            raise OptionalFailure(exc.stage if isinstance(exc,OptionalFailure) else stage) from None

    def nhl(self, primary, games, transport, target_day=None):
        now=utc(self.clock())
        if not odds.needs_fallback(primary,games,now,target_day):
            return []
        def consume(headers,raw):
            h={k.lower():v for k,v in headers.items()}
            try:
                if int(h['x-daily-remaining'])<102:
                    raise Refused('odds reserve unavailable')
            except Exception:
                raise OptionalFailure('PROPLINE_QUOTA') from None
            try:
                data=odds.strict_json(raw)
            except Exception:
                raise OptionalFailure('PROPLINE_JSON') from None
            try:
                return odds.fallback_delta(primary,data,games,now,target_day)
            except Exception:
                raise OptionalFailure('PROPLINE_MATCHING') from None
        return self.request('nhl_odds',transport,consume)

    def injuries(self, slot, transport):
        if slot not in ('cbb_injuries','cfb_injuries'):
            raise Refused('unsupported injury slot')
        def consume(headers,raw):
            obj=json.loads(raw)
            if not isinstance(obj,dict) or not isinstance(obj.get('players'),list):
                raise Refused('invalid injury response')
            return tuple(row for row in obj['players'] if isinstance(row,dict))
        return self.request(slot,transport,consume)


def combined_events(primary,delta):
    """Transient copy; never persist or overwrite primary market slots."""
    result=copy.deepcopy(primary)
    for d in delta:
        matches=[e for e in result if e.get('id')==d['id']]
        if d['new_event']:
            if matches: raise Refused('new event ID collision')
            result.append(copy.deepcopy(d)); continue
        if len(matches)!=1 or not odds.same_game(matches[0],d):
            raise Refused('lost primary identity')
        e=matches[0]
        for b in d['bookmakers']:
            if b['key'] in odds.occupied(e): raise Refused('primary slot collision')
            found=[x for x in e.get('bookmakers',[]) if x.get('key')==b['key']]
            if len(found)>1: raise Refused('ambiguous primary book')
            if found: found[0]['markets'].extend(copy.deepcopy(b['markets']))
            else: e.setdefault('bookmakers',[]).append(copy.deepcopy(b))
    return result


def rehearse(primary,delta,games,now,promoted_version,predict,policy,*,target_day=None,research_only=False):
    """Pure shadow pipeline. `predict` is the independent promoted-model seam.
    `policy` supplies existing publisher EV/no-vig/ranking functions. No DB writes.
    Provider-only identities are shadow-only; never settle or publish these rows.
    """
    candidates=[]
    verified=odds.verified_games(games,now,target_day)
    combined=combined_events(primary,delta)
    for e in combined:
        matches=[g for g in verified if odds.same_game(e,g)]
        if len(matches)!=1 or not odds.current(e,now,target_day): continue
        g=matches[0]
        if sum(odds.same_game(x,g) or odds.reversed_game(x,g) for x in combined)!=1: continue
        eid=e.get('id')
        if not odds.identity(eid) or sum(x.get('id')==eid for x in combined)!=1: continue
        pred=predict(g,odds.stamp(g['commence_time']))
        if pred is None: continue
        version,p=pred
        if (not isinstance(version,str) or version!=promoted_version or not (version == 'nhl-research-candidate-20261130' if research_only else version.startswith(('rolling-homewin-v2-','nhl-context-v3-')))
                or type(p) not in (int,float) or not math.isfinite(p) or not 0<p<1): continue
        for b in e.get('bookmakers',[]):
            for m in b.get('markets',[]):
                if m.get('key')!='h2h': continue
                for o in m.get('outcomes',[]):
                    price=o.get('price'); name=o.get('name')
                    if type(price) is not int or not 100<=abs(price)<=200 or name not in (e['home_team'],e['away_team']): continue
                    prob=p if name==e['home_team'] else 1-p
                    fair=policy.no_vig_probability(m,o)
                    ev=policy.expected_value(prob,price)
                    if fair is None or ev<=0: continue
                    source='PropLine' if m.get('source')=='propline' else 'The Odds API'
                    candidates.append(dict(event_id=eid,market='h2h',selection=name,point=None,quality='trained',odds=price,
                        prob=prob,ev=ev,market_fair_prob=fair,model_version=version,bookmaker=b.get('title',b['key']),
                        odds_source=source,source=f"Shadow: {source} / {b.get('title',b['key'])}",espn_id=g['espn_id'],
                        new_event=bool(e.get('new_event')),shadow_only=True))
    ranked=policy.rank_candidates(candidates,target_day or now.astimezone(odds.PT).date())
    if research_only:
        ranked=[dict(p,quality='research_candidate',research_only=True,model_promoted=False) for p in ranked]
    return ranked

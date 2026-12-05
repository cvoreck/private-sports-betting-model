"""Inactive PropLine odds adapter. No DB, publisher or scheduler dependency.

Pilot: NHL moneylines only. An approved caller must supply verified games and
primary cache, a fresh quota observation and a shared one-shot permit. Nothing
invokes this module in production. Other markets/sports stay disabled.
"""
import datetime as dt
import http.client
import json
import math
import ssl
import unicodedata
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

PT = ZoneInfo('America/Los_Angeles')
HOST = 'api.prop-line.com'
SPORT = 'icehockey_nhl'
BOOKS = {'draftkings': 'DraftKings', 'fanduel': 'FanDuel'}
PATH = '/v1/sports/hockey_nhl/odds?' + urlencode({'markets': 'h2h', 'bookmakers': 'draftkings,fanduel', 'max_age': '900'})
MAX_RESPONSE = 1024 * 1024
MAX_COMPACT = 64 * 1024
RESERVE = 100
INJURY_ALLOWANCE = 2


class Refused(ValueError):
    pass


def strict_json(raw):
    """Provider payloads cannot silently overwrite duplicate fields or use NaN."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise Refused('duplicate JSON field')
            result[key] = value
        return result
    def invalid(_):
        raise Refused('nonfinite JSON constant')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def norm(value):
    if not isinstance(value, str):
        return ''
    return ''.join(c for c in unicodedata.normalize('NFKD', value).encode('ascii', 'ignore').decode().lower() if c.isalnum())


def stamp(value):
    try:
        t = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return t.astimezone(dt.timezone.utc) if t.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def current(event, now, target_day=None):
    t = stamp(event.get('commence_time'))
    return bool(t and t > now and t.astimezone(PT).date() == (target_day or now.astimezone(PT).date())
                and event.get('is_outright') in (None, False)
                and event.get('live') in (None, False)
                and event.get('completed') in (None, False)
                and event.get('status') in (None, 'scheduled', 'upcoming', 'not_started', 'pre_game'))


def same_game(a, b):
    ta, tb = stamp(a.get('commence_time')), stamp(b.get('commence_time'))
    return bool(ta and tb and abs((ta-tb).total_seconds()) <= 3600
                and norm(a.get('home_team')) and norm(a.get('away_team'))
                and norm(a.get('home_team')) != norm(a.get('away_team'))
                and all(norm(a.get(k)) == norm(b.get(k)) for k in ('home_team', 'away_team')))


def identity(value):
    return str(value) if type(value) in (str, int) and 0 < len(str(value)) <= 128 else ''


def verified_games(games, now, target_day=None):
    """Caller provides independently verified ESPN identity and regular season.
    A provider's claimed ESPN ID is never accepted as verification by itself.
    """
    rows = [g for g in games if isinstance(g, dict) and g.get('sport_key') == SPORT
            and g.get('regular_season') is True and g.get('verification_source') == 'espn'
            and identity(g.get('espn_id')) and current(g, now, target_day)]
    return [g for g in rows if sum(identity(h['espn_id']) == identity(g['espn_id']) or same_game(h, g)
                                     for h in rows) == 1]


def primary_matches(primary, game):
    return [p for p in primary if isinstance(p, dict) and same_game(p, game)]


def reversed_game(a, b):
    return same_game(dict(a, home_team=a.get('away_team'), away_team=a.get('home_team')), b)


def occupied(event):
    # Never overwrite even an unusable primary quote; stale replacement requires
    # a separately reviewed policy. Only absent book/market slots are filled.
    return {b.get('key') for b in event.get('bookmakers', []) if isinstance(b, dict)
            and any(isinstance(m, dict) and m.get('key') == 'h2h' for m in b.get('markets', []))}


def needs_fallback(primary, games, now, target_day=None):
    for g in verified_games(games, now, target_day):
        if any(isinstance(p, dict) and reversed_game(p, g) for p in primary):
            continue
        matches = primary_matches(primary, g)
        if not matches or (len(matches) == 1 and current(matches[0], now, target_day)
                           and identity(matches[0].get('id')) and BOOKS.keys() - occupied(matches[0])):
            return True
    return False


def moneyline_pairs(event, game, now):
    """One complete fresh two-way main-game market per approved book."""
    names = {norm(game[k]): game[k] for k in ('home_team', 'away_team')}
    pairs = {}
    conflicts = set()
    if not isinstance(event.get('bookmakers'), list):
        raise Refused('invalid bookmaker collection')
    for b in event['bookmakers']:
        if not isinstance(b, dict) or b.get('key') not in BOOKS:
            continue
        book = b['key']
        if not isinstance(b.get('markets'), list):
            raise Refused('invalid market collection')
        for m in b['markets']:
            if (not isinstance(m, dict) or m.get('key') != 'h2h' or m.get('period') not in (None, 'full', 'game')
                    or m.get('team') or m.get('line_type') not in (None, 'main') or m.get('suspended') or m.get('suspended_at') is not None or m.get('live')):
                continue
            t = stamp(m.get('last_update') or b.get('last_update'))
            if t is None or not -120 <= (now-t).total_seconds() <= 900:
                continue
            outcomes = m.get('outcomes')
            if not isinstance(outcomes, list) or len(outcomes) != 2:
                continue
            if any(not isinstance(o, dict) or type(o.get('price')) not in (int, float)
                   or not math.isfinite(o['price']) or abs(o['price']) < 100 or abs(o['price']) > 100000
                   or o['price'] != int(o['price']) or o.get('point') is not None
                   or o.get('line_type') not in (None, 'main') or o.get('suspended') for o in outcomes):
                continue
            if any(o.get('suspended_at') is not None or
                   (o.get('last_seen_at') is not None and
                    (stamp(o['last_seen_at']) is None or stamp(o['last_seen_at']) < t
                     or not -120 <= (now-stamp(o['last_seen_at'])).total_seconds() <= 900))
                   for o in outcomes):
                continue
            if {norm(o.get('name')) for o in outcomes} != set(names):
                continue
            if book in pairs:
                conflicts.add(book)
            pairs[book] = {'key': 'h2h', 'last_update': t.isoformat(), 'source': 'propline',
                           'outcomes': [{'name': names[norm(o['name'])], 'price': int(o['price'])} for o in outcomes]}
    return {k: v for k, v in pairs.items() if k not in conflicts}


def fallback_delta(primary, secondary, games, now, target_day=None):
    """Additive delta only. Existing primary IDs/labels preserved; new games
    use a separate ESPN namespace and require model generation before publishing.
    """
    if not isinstance(secondary, list):
        raise Refused('unexpected provider response shape')
    rows = [e for e in secondary if isinstance(e, dict) and e.get('sport_key') in ('hockey_nhl', SPORT)
            and identity(e.get('id')) and current(e, now, target_day)]
    result = []
    eligible = verified_games(games, now, target_day)
    for g in eligible:
        if any(isinstance(p, dict) and reversed_game(p, g) for p in primary):
            continue
        matches = primary_matches(primary, g)
        if any(reversed_game(e, g) for e in rows):
            continue
        provider = [e for e in rows if same_game(e, g)]
        if len(matches) > 1 or len(provider) != 1:
            continue
        e = provider[0]
        if sum(same_game(e, h) for h in eligible) != 1:
            continue
        if matches and sum(same_game(matches[0], h) for h in eligible) != 1:
            continue
        if sum(identity(x['id']) == identity(e['id']) for x in rows) != 1:
            continue
        if e.get('espn_event_id') is not None and identity(e['espn_event_id']) != identity(g['espn_id']):
            continue
        base = matches[0] if matches else g
        if matches and (not current(base, now, target_day) or not identity(base.get('id'))
                        or sum(isinstance(p, dict) and identity(p.get('id')) == identity(base['id']) for p in primary) != 1):
            continue
        event_id = identity(base['id']) if matches else 'espn:' + SPORT + ':' + identity(g['espn_id'])
        if not matches and any(isinstance(p, dict) and identity(p.get('id')) == event_id for p in primary):
            continue
        pairs = moneyline_pairs(e, base, now)
        missing = set(pairs) - (occupied(base) if matches else set())
        if missing:
            result.append({'id': event_id, 'sport_key': SPORT, 'espn_id': identity(g['espn_id']),
                           'propline_id': identity(e['id']), 'new_event': not bool(matches),
                           'home_team': base['home_team'], 'away_team': base['away_team'],
                           'commence_time': base['commence_time'], 'source': 'propline',
                           'bookmakers': [{'key': k, 'title': BOOKS[k], 'markets': [pairs[k]]} for k in sorted(missing)]})
    if len(json.dumps(result, separators=(',', ':')).encode()) > MAX_COMPACT:
        raise Refused('compact output exceeds budget')
    return result


class PilotPermit:
    """One attempt for a single authorized run; not a cross-process ledger."""
    def __init__(self, *, enabled=False, scheduled_first_attempt=False, quota_remaining=0, quota_at=None):
        self.enabled = enabled
        self.scheduled_first_attempt = scheduled_first_attempt
        self.quota_remaining = quota_remaining
        self.quota_at = quota_at
        self.attempted = False

    def claim(self, now):
        if (self.attempted or self.enabled is not True or self.scheduled_first_attempt is not True
                or not isinstance(self.quota_at, dt.datetime) or self.quota_at.tzinfo is None
                or not 0 <= (now-self.quota_at).total_seconds() <= 300
                or now.date() != self.quota_at.astimezone(dt.timezone.utc).date()
                or type(self.quota_remaining) is not int
                or not RESERVE+INJURY_ALLOWANCE+1 <= self.quota_remaining <= 1000):
            raise Refused('pilot permit or preflight quota unavailable')
        self.attempted = True


def _https(key):
    """Fixed host, TLS validation, no redirects/retries, bounded response."""
    conn = http.client.HTTPSConnection(HOST, timeout=12, context=ssl.create_default_context())
    try:
        conn.request('GET', PATH, headers={'X-API-Key': key, 'Accept': 'application/json', 'Accept-Encoding': 'identity'})
        r = conn.getresponse()
        if r.status != 200 or r.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise Refused('provider status or encoding rejected')
        size = r.getheader('Content-Length')
        if size is not None and (not size.isdecimal() or int(size) > MAX_RESPONSE):
            raise Refused('declared response exceeds budget')
        return dict(r.getheaders()), r.read(MAX_RESPONSE + 1)
    finally:
        conn.close()


def collect_nhl(primary, games, now, permit, key='', transport=_https):
    """Call once only when an actual verified gap exists; fail closed.
    No secret discovery, database access, logging of raw data or persistence.
    """
    if now.tzinfo is None:
        raise Refused('timezone required')
    now = now.astimezone(dt.timezone.utc)
    if not needs_fallback(primary, games, now):
        return []
    if not isinstance(key, str) or not key or any(c in key for c in '\r\n'):
        raise Refused('credential unavailable')
    permit.claim(now)
    try:
        headers, raw = transport(key)
        h = {k.lower(): v for k, v in headers.items()}
        limit, used, left = [int(h['x-daily-'+k]) for k in ('limit', 'used', 'remaining')]
        if not (0 < limit <= 1000 and 0 <= used <= limit and left == limit-used
                and left >= RESERVE+INJURY_ALLOWANCE):
            raise Refused('provider quota guard')
        if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE:
            raise Refused('response exceeds budget')
        return fallback_delta(primary, strict_json(raw), games, now)
    except Refused:
        raise
    except Exception:
        raise Refused('provider transport or response rejected') from None

"""Conservative ESPN/Odds event matching; never guesses from mascot alone."""
import re
import unicodedata
from datetime import datetime, timezone


def norm(value):
    text = unicodedata.normalize('NFKD', str(value or '')).encode('ascii', 'ignore').decode('ascii').lower()
    text = re.sub(r"\bst[.]?\b", 'state', text) if False else text
    return re.sub(r'[^a-z0-9]+', '', text)


def team_keys(team):
    """Only complete team names; short mascot-only ESPN names are excluded."""
    names = [team.get('displayName'), team.get('shortDisplayName')]
    location, mascot = team.get('location'), team.get('name')
    if location and mascot:
        names.append(f'{location} {mascot}')
    return {norm(name) for name in names if name and len(norm(name)) >= 7}


def _start(event):
    try:
        return datetime.fromisoformat(event['date'].replace('Z', '+00:00')).astimezone(timezone.utc)
    except (KeyError, ValueError, TypeError):
        return None


def _source_alias(team):
    """ESPN-supplied school short name plus mascot, never guessed abbreviations."""
    short, mascot = team.get('shortDisplayName'), team.get('name')
    if not team.get('id') or not short or not mascot:
        return None
    school, nick = norm(short), norm(mascot)
    if not school or not nick or school == nick or school.endswith(nick):
        return None
    key = norm(f'{short} {mascot}')
    return key if len(key) >= 7 else None


def build_index(events):
    """Deduplicate repeated scoreboard days by ESPN event ID."""
    index = {}
    seen = set()
    # An added alias must belong to exactly one team ID throughout the supplied
    # scoreboard, including conflicts with existing complete-name keys.
    events = list(events)
    owners = {}
    for event in events:
        for comp in (event.get('competitions') or [{}])[0].get('competitors') or []:
            team = comp.get('team') or {}
            keys = team_keys(team)
            alias = _source_alias(team)
            if alias:
                keys.add(alias)
            for key in keys:
                owners.setdefault(key, set()).add(str(team.get('id') or 'unknown'))
    def keys_for(team):
        keys = team_keys(team)
        alias = _source_alias(team)
        if alias and owners.get(alias) == {str(team['id'])}:
            keys.add(alias)
        return keys

    for event in events:
        event_id = str(event.get('id') or '')
        if not event_id or event_id in seen:
            continue
        seen.add(event_id)
        comps = (event.get('competitions') or [{}])[0].get('competitors') or []
        home = next((c for c in comps if c.get('homeAway') == 'home'), None)
        away = next((c for c in comps if c.get('homeAway') == 'away'), None)
        if not home or not away:
            continue
        for hk in keys_for(home.get('team') or {}):
            for ak in keys_for(away.get('team') or {}):
                index.setdefault((hk, ak), []).append((event, home, away))
    return index


def lookup(index, home, away, start=None, tolerance_hours=4):
    """Return a match only when one distinct ESPN event fits orientation/time."""
    matches = index.get((norm(home), norm(away)), [])
    if start is not None:
        matches = [m for m in matches if _start(m[0]) is not None
                   and abs((_start(m[0]) - start).total_seconds()) <= tolerance_hours * 3600]
    unique = {str(m[0].get('id')): m for m in matches}
    return next(iter(unique.values())) if len(unique) == 1 else None


def diagnose(index, home, away, start=None):
    """Classification for logs only, never relaxes the selection standard."""
    exact = index.get((norm(home), norm(away)), [])
    if not exact:
        return 'team_names_not_found_in_espn_scoreboards'
    if start is not None and not lookup(index, home, away, start):
        return 'start_time_mismatch_or_ambiguous'
    return 'ambiguous_event'

def scoreboard_params(league, day, limit=200):
    """Retrieve the full Division I men's college basketball slate.

    ESPN's default men's CBB scoreboard can omit unranked games, including
    games involving a ranked opponent. This only expands coverage; match
    orientation, start time, regular season and AP eligibility remain strict.
    """
    params = {'dates': day, 'limit': max(500, limit) if league == 'mens-college-basketball' else limit}
    if league == 'mens-college-basketball':
        params['groups'] = '50'
    return params

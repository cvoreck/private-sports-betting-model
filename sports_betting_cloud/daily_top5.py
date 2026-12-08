"""Daily sports card publisher. Requires verified event eligibility and independent model probabilities.
No synthetic picks, no guessed rankings, no-vig market probability is NOT treated as a model.
"""
import os
import sys
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
import requests

import matchup_research as mr
import injury_fallbacks as injury_extra
from espn_event_match import scoreboard_params
from sea_publisher_recovery import quote_current, market_stamp

PT = ZoneInfo('America/Los_Angeles')
SPORT_KEYS = {
    'americanfootball_nfl': 'NFL', 'basketball_nba': 'NBA',
    'baseball_mlb': 'MLB', 'americanfootball_ncaaf': 'College Football',
    'icehockey_nhl': 'NHL', 'basketball_ncaab': 'College Basketball',
}
COLLEGE = {'College Football', 'College Basketball'}
# Maximum age of the prediction at publication. This is NOT a freshness
# guarantee for cached sportsbook prices, which are timestamped separately.
MAX_PREDICTION_AGE_HOURS = 3
EXPERIMENTAL_PREFIX = 'archive-market-shrink-v1-experimental'
TRAINED_PREFIXES = ('rolling-homewin-v2-', 'nhl-context-v3-')
MAX_POSITIVE_AMERICAN_ODDS = 200  # +200 allowed; +201 and above excluded
MIN_NEGATIVE_AMERICAN_ODDS = -200  # -200 allowed; -201 and below excluded

# Provisional market-aware estimate, NOT a validated calibration.
# Use only same-bookmaker, same-market two-way quotes already cached.
# 35% independent model + 65% no-vig market, minus 1 pp uncertainty.
MODEL_WEIGHT = 0.35
UNCERTAINTY_HAIRCUT_PP = 1.0

ODDS_URL = 'https://api.the-odds-api.com/v4/sports/{sport}/odds/'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS prediction_context (event_id TEXT PRIMARY KEY, home_team TEXT, away_team TEXT, home_logo TEXT, away_logo TEXT, rationale TEXT, warnings TEXT, updated_at TIMESTAMPTZ NOT NULL);
CREATE TABLE IF NOT EXISTS model_predictions (
  event_id TEXT NOT NULL, market TEXT NOT NULL, selection TEXT NOT NULL,
  point_key TEXT NOT NULL DEFAULT '', estimated_prob DOUBLE PRECISION NOT NULL CHECK (estimated_prob > 0 AND estimated_prob < 1),
  generated_at TIMESTAMPTZ NOT NULL, model_version TEXT NOT NULL,
  PRIMARY KEY (event_id, market, selection, point_key)
);
CREATE TABLE IF NOT EXISTS verified_events (
  event_id TEXT PRIMARY KEY, sport TEXT NOT NULL,
  is_preseason BOOLEAN NOT NULL,
  ap_top25_team_in_match BOOLEAN,
  verified_at TIMESTAMPTZ NOT NULL,
  verification_source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_card_runs (
  card_date DATE PRIMARY KEY, status TEXT NOT NULL,
  candidates INTEGER NOT NULL DEFAULT 0, published INTEGER NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), detail TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS picks_automated_daily_rank
 ON picks (date, kind, rank)
 WHERE kind='Hypothetical' AND rank IS NOT NULL AND source LIKE 'Auto:%%';
'''

def american_break_even(odds):
    return 100 / (odds + 100) if odds > 0 else abs(odds) / (abs(odds) + 100)

def expected_value(p, odds):
    profit_per_unit = odds / 100 if odds > 0 else 100 / abs(odds)
    return p * profit_per_unit - (1 - p)

def no_vig_probability(market, outcome):
    """Two-way, same-bookmaker no-vig probability; never a standalone model."""
    outcomes = market.get('outcomes') or []
    if len(outcomes) != 2:
        return None
    prices = [o.get('price') for o in outcomes]
    if any(not isinstance(x, (int, float)) or isinstance(x, bool) or
           not math.isfinite(x) or x == 0 or -100 < x < 100 for x in prices):
        return None
    probs = [american_break_even(x) for x in prices]
    total = sum(probs)
    if total <= 0:
        return None
    for o, implied in zip(outcomes, probs):
        if o.get('name') == outcome.get('name') and o.get('point') == outcome.get('point'):
            return implied / total
    return None


def suggested_units(edge_pp):
    """Experimental 1u–5u stake tier from *unrounded* estimated edge (pp).

    This is a research label, not a validated bankroll recommendation.
    A pick's assigned stake is frozen at publication for correct settlement.
    """
    if not isinstance(edge_pp, (int, float)) or not math.isfinite(edge_pp):
        raise ValueError('Suggested units require a finite estimated edge')
    if edge_pp >= 15.0:
        return 5
    if edge_pp >= 10.0:
        return 4
    if edge_pp >= 6.0:
        return 3
    if edge_pp >= 3.0:
        return 2
    return 1


def odds_events(conn, key, today):
    row=conn.execute('''SELECT payload, collected_at FROM historical_snapshots
      WHERE source='the-odds-api' AND sport=%s AND category='daily_odds_cache'
        AND item_key=%s ORDER BY collected_at DESC LIMIT 1''',
        (key,today.isoformat())).fetchone()
    return [dict(e, _sea_snapshot_at=row['collected_at']) for e in (row['payload'].get('events') or [])] if row else []

def find_candidates(conn, today, now):
    candidates = []
    approved_diagnostics = {}
    closest_trained = {}
    market_diagnostics = {}
    per_sport_funnel = {}
    counts = dict(events=0, upcoming_today=0, verified=0, predictions=0,
                  positive_ev=0, above_odds_cap=0, stale_or_unapproved=0, trained=0, experimental=0, excluded_unvalidated=0)
    # Active promoted versions are authoritative. Reject stale superseded
    # moneyline predictions, even when their generated_at is recent.
    promoted = {row['sport']: row['version'] for row in conn.execute(
        'SELECT sport, version FROM sports_edge_trained_models').fetchall()}
    for key, sport in SPORT_KEYS.items():
        try:
            events = odds_events(conn, key, today)
        except requests.HTTPError as exc:
            # Missing subscription coverage is visible in logs, not silently invented.
            logging.warning('Odds unavailable for %s: %s', sport, exc)
            continue
        logging.info('%s: read %s cached odds events', sport, len(events))
        # Diagnostics only. Reuse events, verification rows, and prediction rows
        # already read by the publisher; NO extra SQL or vendor/API calls.
        event_funnel = dict(cached_events=len(events), upcoming_events=0,
                            no_verified_event=0, ap_top25_not_eligible=0,
                            verified_events=0)
        quote_keys = ('seen', 'invalid_price', 'outside_price_limits',
                      'missing_fresh_prediction', 'unapproved_or_old_model',
                      'invalid_probability', 'no_two_way_no_vig_quote',
                      'nonpositive_raw_ev', 'positive_raw_ev',
                      'shadow_only_not_publishable', 'stale_quote_or_prediction')
        h2h_funnel = dict.fromkeys(quote_keys, 0)
        shadow_funnel = dict.fromkeys(quote_keys, 0)
        per_sport_funnel[sport] = {
            'promoted_moneyline_model': bool(
                promoted.get(key) and promoted[key].startswith(TRAINED_PREFIXES)),
            'events': event_funnel,
            'moneyline_quotes': h2h_funnel,
            'spread_total_quotes': shadow_funnel,
        }
        counts['events'] += len(events)
        for event in events:
            event_id = event.get('id')
            try:
                start = datetime.fromisoformat(event['commence_time'].replace('Z', '+00:00'))
            except (ValueError, KeyError):
                continue
            if start.astimezone(PT).date() != today or start <= now:
                continue
            counts['upcoming_today'] += 1
            event_funnel['upcoming_events'] += 1
            verified = conn.execute('''SELECT * FROM verified_events WHERE event_id=%s
              AND sport=%s AND is_preseason=FALSE AND verified_at >= %s''',
              (event_id, sport, now - timedelta(days=7))).fetchone()
            if not verified:
                event_funnel['no_verified_event'] += 1
                continue
            if sport in COLLEGE and verified['ap_top25_team_in_match'] is not True:
                event_funnel['ap_top25_not_eligible'] += 1
                continue
            counts['verified'] += 1
            event_funnel['verified_events'] += 1
            matchup = f"{event.get('away_team','Away')} @ {event.get('home_team','Home')}"
            context = conn.execute('SELECT * FROM prediction_context WHERE event_id=%s', (event_id,)).fetchone()
            for bookmaker in event.get('bookmakers', []):
                for market in bookmaker.get('markets', []):
                    mkey = market.get('key')
                    if mkey not in ('h2h', 'spreads', 'totals'):
                        continue
                    for outcome in market.get('outcomes', []):
                        # All quote counters count bookmaker OUTCOMES, not games.
                        quote_funnel = h2h_funnel if mkey == 'h2h' else shadow_funnel
                        quote_funnel['seen'] += 1
                        odds = outcome.get('price')
                        if not isinstance(odds, (int, float)) or (-100 < odds < 100):
                            quote_funnel['invalid_price'] += 1
                            continue
                        if odds > MAX_POSITIVE_AMERICAN_ODDS or odds < MIN_NEGATIVE_AMERICAN_ODDS:
                            counts['above_odds_cap'] += 1
                            quote_funnel['outside_price_limits'] += 1
                            continue
                        selection = outcome.get('name')
                        point = outcome.get('point')
                        prediction = conn.execute('''SELECT * FROM model_predictions
                          WHERE event_id=%s AND market=%s AND selection=%s
                            AND point_key=%s
                            AND generated_at >= %s''',
                          (event_id, mkey, selection, str(point) if point is not None else '', now - timedelta(hours=MAX_PREDICTION_AGE_HOURS))).fetchone()
                        if not prediction:
                            quote_funnel['missing_fresh_prediction'] += 1
                            continue
                        counts['predictions'] += 1
                        provenance = dict(odds_source='The Odds API',
                            quote_at=market_stamp(market, bookmaker),
                            snapshot_at=event.get('_sea_snapshot_at'),
                            prediction_at=prediction.get('generated_at'))
                        if not quote_current(provenance, datetime.now(timezone.utc)):
                            quote_funnel['stale_quote_or_prediction'] += 1
                            continue
                        version = prediction['model_version']
                        if (mkey == 'h2h' and version == promoted.get(key)
                                and version.startswith(TRAINED_PREFIXES)):
                            quality = 'trained'
                        elif (mkey in ('spreads', 'totals')
                              and version == EXPERIMENTAL_PREFIX):
                            quality = 'experimental'
                        else:
                            counts['stale_or_unapproved'] += 1
                            quote_funnel['unapproved_or_old_model'] += 1
                            continue
                        p = prediction['estimated_prob']
                        if not isinstance(p, (int, float)) or not math.isfinite(p) or not 0 < p < 1:
                            quote_funnel['invalid_probability'] += 1
                            continue
                        ev = expected_value(p, odds)
                        diag = approved_diagnostics.setdefault(quality, {'quotes': 0, 'raw_positive': 0, 'raw_nonpositive': 0, 'events': set()})
                        diag['quotes'] += 1
                        diag['events'].add(event_id)
                        diag['raw_positive' if ev > 0 else 'raw_nonpositive'] += 1
                        group = market_diagnostics.setdefault((sport, mkey, quality),
                            {'quotes': 0, 'raw_positive': 0, 'raw_nonpositive': 0,
                             'best_raw_ev': None, 'events': set()})
                        group['quotes'] += 1
                        group['events'].add(event_id)
                        group['raw_positive' if ev > 0 else 'raw_nonpositive'] += 1
                        if group['best_raw_ev'] is None or ev > group['best_raw_ev']:
                            group['best_raw_ev'] = ev
                        if quality == 'trained':
                            # The nearest-to-break-even trained line per game; log no probabilities or picks as fabricated edges.
                            prev = closest_trained.get(event_id)
                            if prev is None or ev > prev['raw_ev']:
                                closest_trained[event_id] = {'sport': sport, 'matchup': matchup, 'market': mkey,
                                                            'selection': selection, 'odds': int(odds),
                                                            'raw_ev': round(ev, 5),
                                                            'edge_pp': round(100 * (p - american_break_even(odds)), 3)}
                        # Spreads/totals remain stored as shadow predictions by the
                        # engine, but are not eligible for live Top 5 publication.
                        if mkey != 'h2h':
                            counts['excluded_unvalidated'] += 1
                            quote_funnel['shadow_only_not_publishable'] += 1
                            continue
                        fair_prob = no_vig_probability(market, outcome)
                        if fair_prob is None:
                            counts['excluded_unvalidated'] += 1
                            quote_funnel['no_two_way_no_vig_quote'] += 1
                            continue
                        if ev <= 0:
                            quote_funnel['nonpositive_raw_ev'] += 1
                            continue
                        quote_funnel['positive_raw_ev'] += 1
                        counts['positive_ev'] += 1
                        counts[quality] += 1
                        candidates.append({
                            'quality': quality,
                            'event_id': event_id, 'sport': sport, 'matchup': matchup,
                            'market': mkey, 'selection': selection, 'point': point,
                            'odds': int(odds), 'prob': p, 'edge_pp': 100*(p-american_break_even(odds)),
                            'ev': ev, 'market_fair_prob': fair_prob, 'start': start, 'bookmaker': bookmaker.get('title','Unknown'),
                            'model_version': prediction['model_version'],
                            **provenance,
                            'verification_source': verified['verification_source'],
                            'context': dict(context) if context else {}
                        })
    logging.info('Per-sport publisher rejection funnel (events=games; quotes=bookmaker outcomes): %s',
                 json.dumps(per_sport_funnel, sort_keys=True))
    logging.info('Candidate funnel: %s', json.dumps(counts, sort_keys=True))
    logging.info('Approved model quote diagnostics: %s', json.dumps({q: dict(v, events=len(v['events'])) for q, v in approved_diagnostics.items()}, sort_keys=True))
    logging.info('Per-sport/market model diagnostics (raw EV, before provisional adjustment): %s',
                 json.dumps([{'sport': sport, 'market': market, 'quality': quality,
                              'quotes': d['quotes'], 'events': len(d['events']),
                              'raw_positive': d['raw_positive'],
                              'raw_nonpositive': d['raw_nonpositive'],
                              'best_raw_ev': round(d['best_raw_ev'], 5) if d['best_raw_ev'] is not None else None}
                             for (sport, market, quality), d in sorted(market_diagnostics.items())],
                            sort_keys=True))
    logging.info('Closest trained moneylines (diagnostic only, including negative EV): %s',
                 json.dumps(sorted(closest_trained.values(), key=lambda row: -row['raw_ev'])[:5], sort_keys=True))
    return candidates

def value_adjustment(candidate):
    """Provisional market-aware estimate used for ranking AND publication.

    This is a conservative heuristic, not proven calibration or betting edge.
    Preserve original model probability in notes for retrospective audits.
    """
    odds = candidate['odds']
    implied = american_break_even(odds)
    fair = candidate.get('market_fair_prob')
    if fair is None or not 0 < fair < 1:
        return None
    model = candidate['prob']
    adjusted_prob = max(0.001, min(0.999,
        fair + MODEL_WEIGHT * (model - fair) - UNCERTAINTY_HAIRCUT_PP / 100))
    return {
        'adjusted_prob': adjusted_prob,
        'adjusted_edge_pp': 100 * (adjusted_prob - implied),
        'adjusted_ev': expected_value(adjusted_prob, odds),
    }


def rank_candidates(candidates, card_date=None):
    """Beta card: up to five distinct trained moneylines, strict tier before raw-EV tier.

    Tier 1 passes positive market-aware adjusted EV. Tier 2 has positive
    *raw* modeled EV but non-positive adjusted EV. Tier 2 is research-only
    and NOT a validated betting edge. Both tiers are published into the
    existing hypothetical ledger and settle in the same W-L-P record.

    No fabricated odds or forced fifth pick; spreads/totals remain shadow-only.
    """
    best = {}
    diagnostics = dict(raw_candidates=len(candidates), rejected_odds=0,
                       rejected_raw_ev=0, rejected_adjustment_unavailable=0,
                       rejected_market=0, strict_quotes=0, provisional_quotes=0)
    for candidate in candidates:
        odds = candidate['odds']
        if not MIN_NEGATIVE_AMERICAN_ODDS <= odds <= MAX_POSITIVE_AMERICAN_ODDS:
            diagnostics['rejected_odds'] += 1
            continue
        if candidate.get('market') != 'h2h' or candidate.get('quality') != 'trained':
            diagnostics['rejected_market'] += 1
            continue
        if candidate['ev'] <= 0:
            diagnostics['rejected_raw_ev'] += 1
            continue
        adjusted = value_adjustment(candidate)
        if adjusted is None:
            diagnostics['rejected_adjustment_unavailable'] += 1
            continue
        c = dict(candidate, **adjusted)
        c['selection_tier'] = 1 if c['adjusted_ev'] > 0 else 2
        diagnostics['strict_quotes' if c['selection_tier'] == 1 else 'provisional_quotes'] += 1
        # Same outcome across sportsbooks: one quote, best raw estimated value.
        key = (c['event_id'], c['market'], c['selection'], str(c['point']))
        if key not in best or (c['ev'], c['adjusted_ev']) > (best[key]['ev'], best[key]['adjusted_ev']):
            best[key] = c

    strict = sorted((c for c in best.values() if c['selection_tier'] == 1),
                    key=lambda c: (-c['adjusted_ev'], -c['ev'], c['event_id'], c['selection']))
    provisional = sorted((c for c in best.values() if c['selection_tier'] == 2),
                         key=lambda c: (-c['ev'], -c['adjusted_ev'], c['event_id'], c['selection']))
    selected, used_events = [], set()
    for tier, pool in ((1, strict), (2, provisional)):
        for candidate in pool:
            if candidate['event_id'] in used_events:
                continue
            picked = dict(candidate)
            picked['selection_tier'] = tier
            picked['same_game_exposure'] = False
            selected.append(picked)
            used_events.add(candidate['event_id'])
            if len(selected) == 5:
                break
        if len(selected) == 5:
            break
    strict_count = sum(c['selection_tier'] == 1 for c in selected)
    provisional_count = len(selected) - strict_count
    logging.info('Unified beta Top 5: day=%s unique_quotes=%s distinct_games=%s '
                 'strict=%s provisional=%s total=%s',
                 card_date, len(best), len(used_events), strict_count,
                 provisional_count, len(selected))
    logging.info('Unified beta candidate diagnostics: %s',
                 json.dumps(diagnostics, sort_keys=True))
    if provisional_count:
        logging.warning('PROVISIONAL BETA SELECTIONS: %s raw-positive-EV moneylines '
                        'failed the conservative adjusted-EV threshold. '
                        'These are unvalidated research picks and share the official '
                        'testing-period W-L record.', provisional_count)
    if len(selected) < 5:
        logging.warning('FEWER THAN FIVE AVAILABLE BETA PICKS: %s distinct '
                        'positive-raw-EV trained moneylines; no fabricated selections.',
                        len(selected))
    return selected


def research_notes(context, selection, market, model_version=None, edge_pp=None, ev=None, bookmaker=None, verification_source=None, quality=None):
    # Prefix each line to preserve the separate dashboard columns.
    ctx = context or {}
    why = [x.strip() for x in (ctx.get('rationale') or '').splitlines() if x.strip()]
    risks = [x.strip() for x in (ctx.get('warnings') or '').splitlines() if x.strip()]
    if not why:
        why = ['Recent-game evidence is not available for this matchup.']
    if not risks:
        risks = ['Injury, lineup and venue-specific weather checks are unavailable.']
    if quality == 'experimental' or market in ('spreads', 'totals'):
        why.append('MODEL QUALITY: EXPERIMENTAL spread/total heuristic; not historically validated or calibrated; market-anchored probability.')
        risks.append('Estimated edge and EV are unvalidated research estimates, not proven sportsbook advantages.')
    else:
        why.append('MODEL QUALITY: TRAINED moneyline; promoted after chronological holdout evaluation, not independently betting-validated.')
    if model_version and edge_pp is not None and ev is not None:
        why.append(f'Model {model_version}: estimated edge {edge_pp:+.1f} pp; estimated EV {ev:+.3f} units per unit at {bookmaker or "listed sportsbook"}.')
    image = (ctx.get('home_logo') if selection == ctx.get('home_team') else
             ctx.get('away_logo') if selection == ctx.get('away_team') else ctx.get('home_logo')) or ''
    lines = [f'Why: {x}' for x in why] + [f'Watch out for: {x}' for x in risks]
    if image:
        lines.append(f'Image URL: {image}')
    if verification_source:
        lines.append(f'Source: {verification_source}')
    return '\n'.join(lines)

# ESPN scoreboard endpoints used to research picks already saved in the ledger.
ESPN_LEAGUES = {
    'NFL': ('football', 'nfl'), 'NBA': ('basketball', 'nba'),
    'MLB': ('baseball', 'mlb'), 'NHL': ('hockey', 'nhl'),
    'College Football': ('football', 'college-football'),
    'College Basketball': ('basketball', 'mens-college-basketball'),
}


def _espn_event_teams(event):
    comps = (event.get('competitions') or [{}])[0].get('competitors') or []
    home = next((c for c in comps if c.get('homeAway') == 'home'), None)
    away = next((c for c in comps if c.get('homeAway') == 'away'), None)
    if not home or not away:
        return None
    return ((home.get('team') or {}).get('displayName') or '',
            (away.get('team') or {}).get('displayName') or '')


def _fetch_research_events(sport, day):
    domain, league = ESPN_LEAGUES[sport]
    url = f'https://site.api.espn.com/apis/site/v2/sports/{domain}/{league}/scoreboard'
    board = mr.get_json(url, scoreboard_params(league, day.strftime('%Y%m%d')))
    return board.get('events') or []


def _match_saved_event(row, events):
    # Match both teams and the exact home/away orientation; do not guess a game.
    saved = row.get('matchup') or ''
    if ' @ ' not in saved:
        return None
    away, home = saved.rsplit(' @ ', 1)
    matches = []
    for event in events:
        teams = _espn_event_teams(event)
        if teams and mr.norm(teams[0]) == mr.norm(home) and mr.norm(teams[1]) == mr.norm(away):
            matches.append(event)
    return matches[0] if len(matches) == 1 else None


def _existing_note_lines(notes, prefix):
    return [line[len(prefix):].strip() for line in (notes or '').splitlines()
            if line.startswith(prefix) and line[len(prefix):].strip()]


def refresh_existing_card_research(conn, today):
    """Research existing picks from ESPN by matchup, without changing bet details.

    Previous code only joined prediction_context rows generated for the *current*
    event pool. A saved NHL pick could therefore never receive research if the
    prediction engine happened to process only NBA games in a later run.
    """
    rows = conn.execute("""SELECT id, sport, matchup, selection, market, notes FROM picks
      WHERE date=%s AND kind='Hypothetical' AND rank IS NOT NULL AND source LIKE 'Auto:%%'""",
      (today.isoformat(),)).fetchall()
    if not rows:
        return 0

    by_sport = {}
    for row in rows:
        by_sport.setdefault(row['sport'], []).append(dict(row))

    updated = matched = missing = 0
    summary_cache = {}
    for sport, sport_rows in by_sport.items():
        if sport not in ESPN_LEAGUES:
            logging.warning('Research: unsupported sport %s (%s saved picks)', sport, len(sport_rows))
            missing += len(sport_rows)
            continue
        domain, league = ESPN_LEAGUES[sport]
        try:
            events = _fetch_research_events(sport, today)
        except (requests.RequestException, ValueError, KeyError) as exc:
            logging.warning('Research: ESPN scoreboard unavailable for %s: %s', sport, exc)
            missing += len(sport_rows)
            continue
        logging.info('Research: %s ESPN scoreboard events=%s; saved picks=%s',
                     sport, len(events), len(sport_rows))
        found = [(row, _match_saved_event(row, events)) for row in sport_rows]
        found = [(row, event) for row, event in found if event is not None]
        missing += len(sport_rows) - len(found)
        if not found:
            logging.warning('Research: no saved %s matchups matched ESPN scoreboard; preserving old notes', sport)
            continue
        try:
            recent = mr.completed_games(domain, league, today, lookback=24)
        except Exception as exc:
            logging.warning('Research: recent-game retrieval failed for %s: %s', sport, exc)
            recent = {}
        # One informational ESPN injury request per represented sport, not per pick.
        # A failed or incomplete feed is not treated as proof of no injuries.
        try:
            league_injuries = mr.fetch_espn_injuries(sport)
        except Exception as exc:
            logging.warning('Research: injury lookup failed for %s: %s', sport, exc)
            league_injuries = None
        for row, event in found:
            matched += 1
            home, away = _espn_event_teams(event)
            try:
                start = datetime.fromisoformat(event['date'].replace('Z', '+00:00'))
                event_injuries = mr.supplement_event_injuries(
                    event, sport, league_injuries, home, away, summary_cache)
                if sport in ('College Football', 'College Basketball'):
                    event_injuries = injury_extra.supplement_college(
                        sport, event, event_injuries, home, away, start)
                why, risks = mr.research(event, sport, home, away, recent, start,
                                         injury_reports=event_injuries)
            except (ValueError, KeyError, TypeError, requests.RequestException) as exc:
                logging.warning('Research: failed to analyze %s: %s', row['matchup'], exc)
                continue
            # Preserve previously saved image URLs and metadata, if present.
            old = row.get('notes') or ''
            # Keep model provenance, estimated EV, uncertainty labels and
            # source URLs. Refresh only matchup-specific research lines.
            extra = [line for line in old.splitlines()
                     if line.startswith(('Image URL:', 'Source:'))
                     or ('MODEL QUALITY:' in line)
                     or ('estimated edge' in line)
                      or ('MARKET-AWARE ESTIMATE' in line)
                     or ('PROVISIONAL BETA PICK' in line)
                     or ('STRICT BETA PICK' in line)
                     or ('unvalidated research estimates' in line)
                     or ('not historically validated' in line)]
            notes = '\n'.join([f'Why: {x}' for x in why] +
                              [f'Watch out for: {x}' for x in risks] + extra)
            if notes != old:
                conn.execute('UPDATE picks SET notes=%s WHERE id=%s', (notes, row['id']))
                updated += 1
            logging.info('Research: matched %s; recent games home=%s away=%s; updated=%s',
                         row['matchup'], len(recent.get(mr.norm(home), [])),
                         len(recent.get(mr.norm(away), [])), notes != old)
    logging.info('Research refresh summary: saved=%s matched=%s updated=%s unmatched=%s',
                 len(rows), matched, updated, missing)
    return updated

def record_card_run(conn, card_date, status, candidates, published):
    """Record actual publication outcomes, including zero-pick days.

    This is a small database write with no Odds API requests.
    """
    detail = ('Unified beta Top 5: strictly qualified trained moneylines first; '
              'positive raw-EV provisional trained moneylines may fill remaining '
              'slots even when market-aware adjusted EV is nonpositive. '
              'Both tiers count in the same hypothetical W-L-P record with '
              'flat 1u stakes and clear research labels; never force five. '
              'Spreads/totals remain shadow-only and Phase 6B is unchanged.')
    conn.execute('''INSERT INTO daily_card_runs (card_date,status,candidates,published,detail)
      VALUES (%s,%s,%s,%s,%s) ON CONFLICT(card_date) DO UPDATE SET
      status=EXCLUDED.status,candidates=EXCLUDED.candidates,published=EXCLUDED.published,
      detail=EXCLUDED.detail,updated_at=NOW()''',
      (card_date, status, candidates, published, detail))


def upcoming_at_publication(candidates, card_date, now):
    """Fail closed for elapsed starts, including time spent ranking or waiting for locks.

    Leave a small two-minute buffer for the final database insert/commit.
    No extra vendor requests or database reads.
    """
    cutoff = now + timedelta(minutes=2)
    return [c for c in candidates
            if isinstance(c.get('start'), datetime)
            and c['start'].tzinfo is not None
            and c['start'].astimezone(PT).date() == card_date
            and c['start'] > cutoff
            and quote_current(c, now, buffer=timedelta(minutes=2))]


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    now = datetime.now(timezone.utc)
    local = now.astimezone(PT)
    if os.environ.get('REQUIRE_SIX_AM', '0') == '1' and local.hour != 6:
        logging.info('Not 06:00 Pacific; exiting (%s). Set REQUIRE_SIX_AM=0 for a manual run.', local.isoformat())
        return
    today = local.date()
    scheduled = os.environ.get('GITHUB_EVENT_NAME') == 'schedule'
    managed_run = os.environ.get('GITHUB_EVENT_NAME') in ('schedule','workflow_dispatch')
    if managed_run and not 6 <= local.hour < 18:
        raise RuntimeError('Publication outside approved recovery window')
    database_url = os.environ['DATABASE_URL']
    
    with psycopg.connect(database_url, row_factory=dict_row, connect_timeout=15) as conn:
        with conn.transaction():
            # Don't create picks table here: existing app/storage.py owns its schema.
            conn.execute(SCHEMA)
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (20261027,))
            existing = conn.execute('''SELECT count(*) AS n FROM picks
              WHERE date=%s AND kind='Hypothetical' AND rank IS NOT NULL''', (today.isoformat(),)).fetchone()['n']
            if existing:
                refreshed = refresh_existing_card_research(conn, today)
                logging.info('Already have %s ranked hypothetical picks for %s; refreshed research on %s, preserved picks', existing, today, refreshed)
                return
        candidates = find_candidates(conn, today, now)
        top = rank_candidates(upcoming_at_publication(candidates, today, datetime.now(timezone.utc)), today)
        # Diagnostic summary reflects the chosen card, not merely eligible quotes.
        # Computed from in-memory selections; no extra SQL and no ranking changes.
        selected_by_sport = {
            sport: {
                'selected_before_publication': sum(c['sport'] == sport for c in top),
                'strict': sum(c['sport'] == sport and c['selection_tier'] == 1 for c in top),
                'provisional': sum(c['sport'] == sport and c['selection_tier'] == 2 for c in top),
            }
            for sport in SPORT_KEYS.values()
        }
        logging.info('Per-sport Top 5 selections (in-memory, before publication): %s',
                     json.dumps(selected_by_sport, sort_keys=True))
        status = ('published' if len(top) == 5 else
                  'partial_card' if top else 'insufficient_verified_candidates')
        # Unified beta card: strict selections first, then raw-positive provisional
        # moneylines. Both settle into the same testing W-L-P ledger. Do not
        # invent odds, use unvalidated spreads/totals, or force five selections.
        if not top:
            logging.warning('NO QUALIFYING PICKS: zero verified trained '
                            'moneylines with positive raw modeled EV; no card published.')
            with conn.transaction():
                conn.execute('SELECT pg_advisory_xact_lock(%s)', (20261027,))
                existing = conn.execute('''SELECT count(*) AS n FROM picks
                  WHERE date=%s AND kind='Hypothetical' AND rank IS NOT NULL''',
                  (today.isoformat(),)).fetchone()['n']
                if existing:
                    logging.info('Another run already published %s picks; preserving card', existing)
                    return
                final_local = (datetime.now(timezone.utc) + timedelta(minutes=2)).astimezone(PT)
                if final_local.date() != today or (managed_run and final_local.hour >= 18):
                    raise RuntimeError('Publication window expired; rolling back zero-card receipt')
                record_card_run(conn, today, status, len(candidates), 0)
            return
        if len(top) < 5:
            logging.warning('PARTIAL BETA CARD: %s of 5 verified trained '
                            'moneyline selections; not forcing additional bets.', len(top))
        with conn.transaction():
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (20261027,))
            existing = conn.execute('''SELECT count(*) AS n FROM picks
              WHERE date=%s AND kind='Hypothetical' AND rank IS NOT NULL''', (today.isoformat(),)).fetchone()['n']
            if existing:
                logging.info('Another run published; skipping')
                return
            # Recheck after taking the publication lock. If a candidate has
            # elapsed, rerank the still-upcoming pool, not just the old top five.
            publish_now = datetime.now(timezone.utc)
            fresh = upcoming_at_publication(candidates, today, publish_now)
            if len(upcoming_at_publication(top, today, publish_now)) != len(top):
                top = rank_candidates(fresh, today)
                status = ('published' if len(top) == 5 else
                          'partial_card' if top else 'insufficient_verified_candidates')
                logging.info('Publication time recheck: %s still-eligible picks', len(top))
            if top:
                for rank, c in enumerate(top, 1):
                    pick_label = c['selection']
                    if c['point'] is not None:
                        pick_label += f" ({c['point']:+g})" if isinstance(c['point'], (int,float)) else f" ({c['point']})"
                    ctx = c.get('context') or {}
                    notes = research_notes(ctx, c['selection'], c['market'], c['model_version'],
                                           c['adjusted_edge_pp'], c['adjusted_ev'], c['bookmaker'], c['verification_source'], c['quality'])
                    if c['selection_tier'] == 2:
                        notes += ('\nWatch out for: PROVISIONAL BETA PICK: positive raw trained-model '
                                  'estimated EV but nonpositive conservative market-aware adjusted EV. '
                                  'Research selection only; adjusted expected value is not positive. '
                                  'Included in the same testing-period W-L-P record as strict picks.')
                    else:
                        notes += ('\nWhy: STRICT BETA PICK: positive conservative '
                                  'market-aware adjusted expected value.')
                    if status == 'partial_card':
                        notes += (f'\nWatch out for: PARTIAL CARD ({len(top)}/5): '
                                  'fewer than five unique positive-raw-EV trained '
                                  'moneylines were eligible; no slots were fabricated.')
                    # Flat 1u hypothetical research stake for both beta tiers.
                    # The displayed probability and edge always use the conservative
                    # estimate; provisional picks can have NEGATIVE adjusted edge.
                    # The positive raw-model EV is identified only in notes.
                    units = 1
                    notes += (f'\nWhy: MARKET-AWARE ESTIMATE (provisional, not calibrated): '
                              f'published probability {c["adjusted_prob"]:.4f}; '
                              f'published edge {c["adjusted_edge_pp"]:+.2f} pp; '
                              f'published EV {c["adjusted_ev"]:+.3f} units/unit. '
                              f'Raw trained-model probability {c["prob"]:.4f}; '
                              f'same-bookmaker no-vig probability {c["market_fair_prob"]:.4f}. '
                              f'35% model / 65% market minus 1 pp uncertainty; '
                              'heuristic, not independently validated. Flat 1u stake.')
                    conn.execute('''INSERT INTO picks
                      (date,sport,matchup,market,selection,odds,stake,kind,result,source,
                       notes,rank,start_pt,estimated_prob)
                      VALUES (%s,%s,%s,%s,%s,%s,%s,'Hypothetical','Pending',%s,%s,%s,%s,%s)''',
                      (today.isoformat(),c['sport'],c['matchup'],c['market'],pick_label,c['odds'],units,
                       f"Auto: The Odds API / {c['bookmaker']}",notes,rank,
                       c['start'].astimezone(PT).strftime('%Y-%m-%d %I:%M %p PT'),c['adjusted_prob']))
                    logging.info('Published rank=%s tier=%s selection=%s adjusted_edge_pp=%.3f '
                                 'raw_edge_pp=%.3f stake_units=%s',
                                 rank, c['selection_tier'], pick_label,
                                 c['adjusted_edge_pp'], c['edge_pp'], units)
            final_now = datetime.now(timezone.utc)
            final_local = (final_now + timedelta(minutes=2)).astimezone(PT)
            if final_local.date() != today or (managed_run and final_local.hour >= 18):
                raise RuntimeError('Publication window expired; rolling back entire card')
            if top and len(upcoming_at_publication(top, today, final_now)) != len(top):
                raise RuntimeError('Publication freshness expired; rolling back entire card')
            record_card_run(conn, today, status, len(candidates), len(top))
        # Enrich newly published picks on the first daily run; the 6 AM workflow
        # normally runs only once, so waiting for a second invocation is unsafe.
        # Keep the card intact if optional ESPN research is unavailable.
        try:
            with conn.transaction():
                refreshed = refresh_existing_card_research(conn, today)
            logging.info('Post-publication research refreshed %s picks', refreshed)
        except Exception:
            logging.exception('Optional post-publication research failed; published picks preserved')
        logging.info('%s: %s; candidates=%s; published=%s', today,status,len(candidates),len(top))

if __name__ == '__main__':
    try:
        main()
    except Exception:
        logging.exception('Daily card failed')
        sys.exit(1)

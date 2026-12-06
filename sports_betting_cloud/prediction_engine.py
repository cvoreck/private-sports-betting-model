"""Sports prediction engine preserving raw trained moneylines for independent audits.
ESPN scoreboard regular-season verification and W/L record model for NFL/NBA/NHL.
NBA/NHL spread and total models require >=4 recent final games per team.
Research only: not calibrated or backtested; missing data means no prediction.
"""
import json, logging, math, os, re, statistics, unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests, psycopg
from matchup_research import research
from weekly_trainer import MARGIN_SCALE, NHL_FEATURES, LEGACY_FEATURES, append_history, nhl_features, features as trained_features, sigmoid as trained_sigmoid, parse_game
from psycopg.rows import dict_row
from ap_rankings_verifier import verify_college_events
from espn_event_match import build_index, lookup, diagnose, scoreboard_params
from nhl_elo_shadow import SCHEMA as NHL_SHADOW_SCHEMA, train_shadow, save_shadow

PT=ZoneInfo('America/Los_Angeles')
SPORTS={'basketball_nba':('NBA','basketball','nba',6), 'icehockey_nhl':('NHL','hockey','nhl',6), 'americanfootball_nfl':('NFL','football','nfl',4), 'baseball_mlb':('MLB','baseball','mlb',4), 'americanfootball_ncaaf':('College Football','football','college-football',4), 'basketball_ncaab':('College Basketball','basketball','mens-college-basketball',4)}
SCHEMA='''
CREATE TABLE IF NOT EXISTS model_predictions (event_id TEXT NOT NULL, market TEXT NOT NULL, selection TEXT NOT NULL, point_key TEXT NOT NULL DEFAULT '', estimated_prob DOUBLE PRECISION NOT NULL CHECK (estimated_prob>0 AND estimated_prob<1), generated_at TIMESTAMPTZ NOT NULL, model_version TEXT NOT NULL, PRIMARY KEY(event_id,market,selection,point_key));
CREATE TABLE IF NOT EXISTS verified_events (event_id TEXT PRIMARY KEY, sport TEXT NOT NULL, is_preseason BOOLEAN NOT NULL, ap_top25_team_in_match BOOLEAN, verified_at TIMESTAMPTZ NOT NULL, verification_source TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS prediction_context (event_id TEXT PRIMARY KEY, home_team TEXT, away_team TEXT, home_logo TEXT, away_logo TEXT, rationale TEXT, warnings TEXT, updated_at TIMESTAMPTZ NOT NULL);
'''
HEADERS={'User-Agent':'sports-edge-research/0.2'}
def norm(s): return re.sub(r'[^a-z0-9]+','',unicodedata.normalize('NFKD',str(s or '')).encode('ascii','ignore').decode('ascii').lower())
def fetch(url,params):
    r=requests.get(url,params=params,headers=HEADERS,timeout=25);r.raise_for_status();return r.json()
def record(c):
    for r in c.get('records') or []:
        if r.get('type') in ('total','overall') or r.get('name') in ('overall','Overall'):
            m=re.match(r'^(\d+)-(\d+)(?:-\d+)?$',r.get('summary',''))
            if m:return tuple(map(int,m.groups()))
    return None
def win_prob(h,a,min_games):
    if not h or not a or sum(h)<min_games or sum(a)<min_games:return None
    hp=(h[0]+5)/(sum(h)+10);ap=(a[0]+5)/(sum(a)+10)
    z=math.log(hp/(1-hp))-math.log(ap/(1-ap))+0.12
    return max(.25,min(.75,1/(1+math.exp(-z))))
def cdf(x):return .5*(1+math.erf(x/math.sqrt(2)))
def logo(c):
    logos=(c.get('team') or {}).get('logos') or []
    u=logos[0].get('href','') if logos else ''
    return u if u.startswith('https://') and (u.split('/')[2].endswith('espn.com') or u.split('/')[2].endswith('espncdn.com')) else ''
def match_info(events):
    result={}
    for e in events:
        cs=((e.get('competitions') or [{}])[0]).get('competitors') or []
        if len(cs)!=2:continue
        h=next((x for x in cs if x.get('homeAway')=='home'),None)
        a=next((x for x in cs if x.get('homeAway')=='away'),None)
        if h and a:
            hn=(h.get('team') or {}).get('displayName');an=(a.get('team') or {}).get('displayName')
            if hn and an:result[(norm(hn),norm(an))]=(e,h,a)
    return result
def recent_scoring(sport,league,day,days=15):
    """Fetch actual completed regular-season games. Do not substitute sportsbook lines."""
    data={}
    for offset in range(1,days+1):
        date=(day-timedelta(days=offset)).strftime('%Y%m%d')
        try: board=fetch(f'https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard',{'dates':date,'limit':200})
        except (requests.RequestException,ValueError) as exc:
            logging.warning('Historical ESPN scoreboard unavailable %s: %s',date,exc);continue
        for e in board.get('events') or []:
            if (e.get('season') or {}).get('type')!=2:continue
            if not (e.get('status') or {}).get('type',{}).get('completed'):continue
            cs=((e.get('competitions') or [{}])[0]).get('competitors') or []
            if len(cs)!=2:continue
            try: scores=[float(c['score']) for c in cs]
            except (ValueError,KeyError,TypeError):continue
            for i,c in enumerate(cs):
                name=(c.get('team') or {}).get('displayName')
                if name:data.setdefault(norm(name),[]).append((scores[i],scores[1-i]))
    return {k:v[:10] for k,v in data.items()}

def archived_completed_games(conn, sport_key, before, max_games=30):
    """Read completed games from compact history by default."""
    if os.getenv('CANONICAL_HISTORY', '1') == '1':
        rows = conn.execute("""SELECT event_id, played_at, home_team, away_team,
                 home_score, away_score FROM canonical_completed_games
                 WHERE sport=%s AND season_type=2 AND played_at < %s
                 ORDER BY played_at DESC, event_id DESC""",
                 (sport_key, datetime.combine(before, datetime.min.time(), PT).astimezone(timezone.utc))).fetchall()
        if not rows:
            raise RuntimeError(f'Canonical completed games missing for {sport_key}; refusing silent fallback')
        data = {}
        for r in rows:
            for name, scored, allowed, home in (
                (r['home_team'], r['home_score'], r['away_score'], True),
                (r['away_team'], r['away_score'], r['home_score'], False),
            ):
                key = norm(name)
                if len(data.get(key, [])) >= max_games:
                    continue
                data.setdefault(key, []).append({
                    'scored': float(scored), 'allowed': float(allowed),
                    'win': scored > allowed, 'home': home,
                    'game_id': r['event_id'], 'date': r['played_at'],
                })
        return data
    from archive_dependency_guard import refuse_incomplete_raw_history
    refuse_incomplete_raw_history()
    data, seen = {}, set()
    rows = conn.execute("""SELECT event_id,payload FROM historical_snapshots
        WHERE source='espn' AND sport=%s AND category='game'
        ORDER BY collected_at DESC LIMIT 30000""", (sport_key,)).fetchall()
    for row in rows:
        eid = row['event_id']
        if eid in seen: continue
        seen.add(eid)
        e = row['payload']
        if (e.get('season') or {}).get('type') != 2: continue
        if not ((e.get('status') or {}).get('type') or {}).get('completed'): continue
        try:
            played = datetime.fromisoformat(e['date'].replace('Z','+00:00')).astimezone(PT).date()
            if played >= before: continue
            cs = (e.get('competitions') or [{}])[0].get('competitors') or []
            if len(cs) != 2: continue
            scores = [float(c['score']) for c in cs]
        except (ValueError, TypeError, KeyError, IndexError): continue
        for i, c in enumerate(cs):
            name = (c.get('team') or {}).get('displayName')
            if name:
                data.setdefault(norm(name), []).append({
                    'scored': scores[i], 'allowed': scores[1-i],
                    'win': scores[i] > scores[1-i],
                    'home': c.get('homeAway') == 'home',
                    'game_id': eid,
                    'date': datetime.fromisoformat(e['date'].replace('Z', '+00:00')),
                })
    for key in data:
        data[key].sort(key=lambda x:x['date'], reverse=True)
        data[key] = data[key][:max_games]
    return data

def merge_games(live, archived, limit=30):
    """Prefer archive, then fill missing history with ESPN live results."""
    merged = {k:list(v) for k,v in archived.items()}
    for team, games in live.items():
        if len(merged.get(team, [])) >= 4:
            continue  # Avoid double counting games also returned by live ESPN.
        existing = merged.setdefault(team, [])
        ids = {g.get('game_id') for g in existing if g.get('game_id')}
        for game in games:
            gid = game.get('game_id') or game.get('id')
            if gid and gid in ids: continue
            if gid: ids.add(gid)
            existing.append(game)
        merged[team] = existing[:limit]
    return merged

def implied(odds):
    if not isinstance(odds,(float,int)) or odds == 0: return None
    return 100/(100+odds) if odds > 0 else -odds/(100-odds)

def fair_market_probability(market, outcome):
    """Remove proportional vig for two-sided markets at the same sportsbook."""
    outcomes = market.get('outcomes') or []
    if len(outcomes) != 2: return None
    raw = [implied(x.get('price')) for x in outcomes]
    if any(x is None for x in raw): return None
    total = sum(raw)
    if total <= 0: return None
    for x, p in zip(outcomes, raw):
        if x.get('name') == outcome.get('name') and x.get('point') == outcome.get('point'):
            return p/total
    return None

def conservative_probability(raw, market, outcome, sample_size):
    baseline = fair_market_probability(market, outcome)
    if baseline is None: return None
    # Explicit heuristic, NOT trained or calibrated: 4 games/team -> 10% weight;
    # 20 games/team -> 30% weight. Protect against tiny-sample false certainty.
    weight = min(0.30, max(0.10, 0.10 + 0.0125 * max(0, sample_size-4)))
    return max(0.02, min(0.98, baseline + weight*(raw-baseline)))

def save_prediction(conn,event,market,selection,point,p,now,version):
    if not 0<p<1:return False
    conn.execute('''INSERT INTO model_predictions(event_id,market,selection,point_key,estimated_prob,generated_at,model_version)
    VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(event_id,market,selection,point_key) DO UPDATE SET
    estimated_prob=EXCLUDED.estimated_prob,generated_at=EXCLUDED.generated_at,model_version=EXCLUDED.model_version''',
    (event,market,selection,str(point) if point is not None else '',p,now,version))
    return True

def cached_odds_events(conn, sport, today):
    # Read cached daily odds; never call paid API.
    row=conn.execute('''SELECT payload FROM historical_snapshots
       WHERE source='the-odds-api' AND sport=%s AND category='daily_odds_cache'
       AND item_key=%s ORDER BY collected_at DESC LIMIT 1''',
       (sport,today.isoformat())).fetchone()
    if not row: return []
    payload=row['payload'] if isinstance(row,dict) else row[0]
    return payload.get('events',[]) if isinstance(payload,dict) else []


def load_promoted_models(conn):
    """Only use models promoted by the weekly chronological evaluation."""
    rows = conn.execute("SELECT sport, version, coefficients FROM sports_edge_trained_models").fetchall()
    models = {}
    for row in rows:
        c = row['coefficients'] or {}
        w = c.get('weights')
        expected = NHL_FEATURES if row['sport'] == 'icehockey_nhl' else LEGACY_FEATURES
        if (row['sport'] in MARGIN_SCALE and isinstance(w, list) and len(w) == len(expected)
                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in w)
                and c.get('margin_scale') == MARGIN_SCALE[row['sport']]
                and c.get('features') == expected):
            models[row['sport']] = (row['version'], w)
        else:
            logging.warning('Skipping incompatible trained model: %s (version=%s, margin_scale=%r, features=%r)',
                            row['sport'], row['version'], c.get('margin_scale'), c.get('features'))
    return models


def archived_training_history(conn, sport, cutoff):
    """Build pregame trainer history from compact rows by default."""
    if os.getenv('CANONICAL_HISTORY', '1') == '1':
        rows = conn.execute("""SELECT played_at, event_id, home_team_id,
                away_team_id, home_score, away_score
                FROM canonical_completed_games
                WHERE sport=%s AND season_type=2 AND played_at < %s
                ORDER BY played_at ASC, event_id ASC""",
                (sport, cutoff - timedelta(hours=6))).fetchall()
        if not rows:
            raise RuntimeError(f'Canonical training history missing for {sport}')
        history = defaultdict(list)
        for r in rows:
            append_history(history, r['played_at'], str(r['home_team_id']),
                           str(r['away_team_id']), float(r['home_score']),
                           float(r['away_score']), sport)
        return history
    from archive_dependency_guard import refuse_incomplete_raw_history
    refuse_incomplete_raw_history()
    rows = conn.execute("""SELECT event_id,payload FROM historical_snapshots
       WHERE source='espn' AND sport=%s AND category='game'
       ORDER BY collected_at DESC LIMIT 30000""", (sport,)).fetchall()
    games = {}
    for row in rows:
        if not isinstance(row['payload'], dict): continue
        parsed = parse_game(row['payload'], sport)
        if parsed and parsed[0] + timedelta(hours=6) < cutoff and parsed[1] and parsed[1] not in games:
            games[parsed[1]] = parsed
    history = defaultdict(list)
    for dt, eid, h, a, hs, aa in sorted(games.values(), key=lambda x: (x[0], x[1])):
        append_history(history, dt, h, a, hs, aa, sport)
    return history

def trained_home_probability(event, history, sport, weights, asof):
    cs = (event.get('competitions') or [{}])[0].get('competitors') or []
    home = next((x for x in cs if x.get('homeAway') == 'home'), None)
    away = next((x for x in cs if x.get('homeAway') == 'away'), None)
    if not home or not away:
        return None
    ht, at = home.get('team') or {}, away.get('team') or {}
    hid = str(ht.get('id') or norm(ht.get('displayName')))
    aid = str(at.get('id') or norm(at.get('displayName')))
    x = (nhl_features(hid, aid, history, asof) if sport == 'icehockey_nhl'
         else trained_features(hid, aid, history, sport))
    return trained_sigmoid(sum(a*b for a,b in zip(weights, x))) if x and len(x) == len(weights) else None

def main(nhl_handoff_sink=None):
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    now=datetime.now(timezone.utc);today=now.astimezone(PT).date()
    counts={'events':0,'matched':0,'regular':0,'moneyline_predictions':0,'spread_predictions':0,'total_predictions':0,'trained_moneyline_events':0,'no_trained_model':0,'insufficient_team_history':0,'college_events_awaiting_ap_verification':0,'trained_noncollege_events':0,'cached_odds_events':0,'missing_commence_time':0,'already_started':0,'other_pacific_date':0,'unmatched_espn':0,'non_regular_season':0,'missing_event_id':0}
    nhl_capture = []
    with psycopg.connect(os.environ['DATABASE_URL'],row_factory=dict_row) as conn:
        conn.execute(SCHEMA)
        conn.execute(NHL_SHADOW_SCHEMA)
        models=load_promoted_models(conn)
        logging.info('Promoted models available: %s', sorted(models))
        college_odds = {key: cached_odds_events(conn, key, today) for key in ('americanfootball_ncaaf', 'basketball_ncaab')}
        verify_college_events(conn, now, today, college_odds, fetch_json=fetch)
        for sport_key,(sport,esport,league,min_games) in SPORTS.items():
            try:
                odds=college_odds[sport_key] if sport_key in college_odds else cached_odds_events(conn,sport_key,today)
            except (requests.RequestException,ValueError) as exc:
                logging.warning('%s cached odds unavailable: %s',sport,exc);continue
            counts['cached_odds_events']+=len(odds)
            # Observability only: count existing loop outcomes, no additional
            # ESPN fetches, database queries or odds vendor calls.
            sport_funnel = dict(
                sport=sport, cached_odds_events=len(odds), upcoming_events=0,
                unmatched_espn=0, matched_espn=0, non_regular_season=0,
                regular_events=0, no_promoted_moneyline_model=0,
                insufficient_model_history=0, trained_moneyline_events=0,
                college_ap_not_verified=0, passed_verification=0,
                moneyline_prediction_events=0)
            logging.info('%s cached odds events=%d for Pacific date %s',sport,len(odds),today)
            boards=[]
            for d in (-1,0,1):
                try:boards.extend(fetch(f'https://site.api.espn.com/apis/site/v2/sports/{esport}/{league}/scoreboard',scoreboard_params(league, (today+timedelta(days=d)).strftime('%Y%m%d'))).get('events') or [])
                except (requests.RequestException,ValueError) as exc:logging.warning('ESPN schedule unavailable: %s',exc)
            by_match=build_index(boards)
            archived=archived_completed_games(conn,sport_key,today) 
            shadow_model=train_shadow(conn, now) if sport_key == 'icehockey_nhl' else None
            trained_model=models.get(sport_key)
            trained_history=archived_training_history(conn,sport_key,now) if trained_model else {}
            # The compact table already contains completed games; do not refetch
            # 24-80 ESPN scoreboards per sport just to rebuild recent form.
            # Each team list is newest-first, with a maximum of 30 games.
            recent=archived
            logging.info('%s completed-game archive team histories=%d (no recent-scoreboard fetch)',sport,len(archived))
            for event in odds:
                try:start=datetime.fromisoformat(event['commence_time'].replace('Z','+00:00'))
                except (KeyError,ValueError,TypeError):
                    counts['missing_commence_time']+=1
                    continue
                if start<=now:
                    counts['already_started']+=1
                    continue
                if start.astimezone(PT).date()!=today:
                    counts['other_pacific_date']+=1
                    continue
                counts['events']+=1
                sport_funnel['upcoming_events']+=1
                pair=lookup(by_match, event.get('home_team'), event.get('away_team'), start)
                if not pair:
                    counts['unmatched_espn']+=1
                    sport_funnel['unmatched_espn']+=1
                    logging.info('Unmatched ESPN event sport=%s home=%r away=%r start=%s reason=%s',sport,event.get('home_team'),event.get('away_team'),start.isoformat(),diagnose(by_match,event.get('home_team'),event.get('away_team'),start))
                    continue
                counts['matched']+=1
                sport_funnel['matched_espn']+=1
                e,h,a=pair
                if (e.get('season') or {}).get('type')!=2:
                    counts['non_regular_season']+=1
                    sport_funnel['non_regular_season']+=1
                    continue
                counts['regular']+=1
                sport_funnel['regular_events']+=1
                eid=event.get('id');hn=event['home_team'];an=event['away_team']
                if not eid:
                    counts['missing_event_id']+=1
                    continue
                hr=record(h);ar=record(a)
                # Use each event's scheduled start as the feature cutoff, never future results.
                if trained_model:
                    p=trained_home_probability(e,trained_history,sport_key,trained_model[1],start)
                else:
                    p=None
                if not trained_model:
                    counts['no_trained_model']+=1
                    sport_funnel['no_promoted_moneyline_model']+=1
                elif p is None:
                    counts['insufficient_team_history']+=1
                    sport_funnel['insufficient_model_history']+=1
                else:
                    counts['trained_moneyline_events']+=1
                    sport_funnel['trained_moneyline_events']+=1
                    if not sport.startswith('College'):
                        counts['trained_noncollege_events']+=1
                home_games=recent.get(norm(hn),[]);away_games=recent.get(norm(an),[])
                rationale, warnings_list = research(e, sport, hn, an, recent, start, p) if sport in ('NBA','NHL','NFL') else ([], ['College AP Top 25 eligibility requires independent verification.'] if sport.startswith('College') else [])
                if hr and ar:
                    rationale.insert(0, f'ESPN overall records: {hn} {hr[0]}-{hr[1]}; {an} {ar[0]}-{ar[1]}.')
                warnings = '\n'.join(warnings_list)
                if sport.startswith('College'):
                    # Require pre-existing independent AP Top 25 verification.
                    verified = conn.execute("SELECT ap_top25_team_in_match, is_preseason FROM verified_events WHERE event_id=%s AND sport=%s AND verified_at >= %s", (eid, sport, now-timedelta(days=7))).fetchone()
                    if not verified or verified['ap_top25_team_in_match'] is not True or verified['is_preseason']:
                        counts['college_events_awaiting_ap_verification']+=1
                        sport_funnel['college_ap_not_verified']+=1
                        continue
                else:
                    conn.execute('''INSERT INTO verified_events(event_id,sport,is_preseason,ap_top25_team_in_match,verified_at,verification_source)
                VALUES(%s,%s,FALSE,NULL,%s,%s) ON CONFLICT(event_id) DO UPDATE SET sport=EXCLUDED.sport,is_preseason=FALSE,verified_at=EXCLUDED.verified_at,verification_source=EXCLUDED.verification_source''',
                (eid,sport,now,'ESPN scoreboard: regular season'))
                sport_funnel['passed_verification']+=1
                conn.execute('''INSERT INTO prediction_context(event_id,home_team,away_team,home_logo,away_logo,rationale,warnings,updated_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(event_id) DO UPDATE SET home_logo=EXCLUDED.home_logo,away_logo=EXCLUDED.away_logo,rationale=EXCLUDED.rationale,warnings=EXCLUDED.warnings,updated_at=EXCLUDED.updated_at''',
                (eid,hn,an,logo(h),logo(a),'\n'.join(rationale),warnings,now))
                if sport_key == 'icehockey_nhl':
                    save_shadow(conn, shadow_model, event, e, p, now)
                if p is not None:
                    sport_funnel['moneyline_prediction_events']+=1
                    # Keep the original trained estimate in model_predictions.
                    # The publisher applies its same-bookmaker market-aware
                    # adjustment to the published pick, avoiding double shrinkage
                    # and preserving a raw baseline for future audits.
                    saved = 0
                    for team,prob in ((hn,p),(an,1-p)):
                        if save_prediction(conn,eid,'h2h',team,None,prob,now,trained_model[0]):
                            counts['moneyline_predictions']+=1
                            saved += 1
                    if nhl_handoff_sink is not None and sport_key == 'icehockey_nhl' and saved == 2:
                        nhl_capture.append((event, e, trained_model[0], p, now))
                if sport not in ('NBA','NHL','NFL') or len(home_games)<4 or len(away_games)<4:continue
                # Independent expected scores: average own points scored and opponent points allowed.
                home_mean=(statistics.mean(x['scored'] for x in home_games)+statistics.mean(x['allowed'] for x in away_games))/2
                away_mean=(statistics.mean(x['scored'] for x in away_games)+statistics.mean(x['allowed'] for x in home_games))/2
                # Variance estimated from observed scoring and regularized to avoid overconfidence.
                all_scores=[x['scored'] for x in home_games+away_games]
                sigma=max(8.0 if sport=='NBA' else 1.6,statistics.stdev(all_scores) if len(all_scores)>1 else 0)
                diff_sigma=max(11.0 if sport=='NBA' else 2.0,sigma*1.35)
                total_sigma=max(15.0 if sport=='NBA' else 2.5,sigma*1.6)
                # A spread/total prediction is keyed by event/market/selection/line,
                # NOT sportsbook. Use one deterministic reference quote per line
                # instead of letting the final bookmaker silently overwrite it.
                seen_experimental_lines = set()
                for book in sorted(event.get('bookmakers',[]), key=lambda b: (b.get('key') or '', b.get('title') or '')):
                    for market in book.get('markets',[]):
                        m=market.get('key')
                        if m not in ('spreads','totals'):continue
                        for o in market.get('outcomes',[]):
                            point=o.get('point');sel=o.get('name')
                            if not isinstance(point,(float,int)) or not sel:continue
                            line_key = (m, sel, str(point))
                            if line_key in seen_experimental_lines: continue
                            if m=='spreads' and sel in (hn,an):
                                margin=home_mean-away_mean if sel==hn else away_mean-home_mean
                                # A discrete push possibility is not explicitly modeled; skip integer NHL lines.
                                if sport=='NHL' and float(point).is_integer():continue
                                prob=cdf((margin+point)/diff_sigma)
                            elif m=='totals' and sel in ('Over','Under'):
                                prob=1-cdf((point-(home_mean+away_mean))/total_sigma) if sel=='Over' else cdf((point-(home_mean+away_mean))/total_sigma)
                            else:continue
                            # Avoid extreme probabilities from fragile samples.
                            prob=conservative_probability(prob,market,o,min(len(home_games),len(away_games)))
                            if prob is None:continue
                            seen_experimental_lines.add(line_key)
                            if save_prediction(conn,eid,m,sel,point,prob,now,'archive-market-shrink-v1-experimental'):
                                counts['spread_predictions' if m=='spreads' else 'total_predictions']+=1
            logging.info('Prediction engine per-sport event funnel: %s',
                         json.dumps(sport_funnel, sort_keys=True))
        logging.info('Prediction engine funnel: %s',counts)
        logging.warning('Raw trained moneyline predictions are retained for auditing; publisher applies provisional market-aware adjustment. Experimental spreads/totals are generated for shadow evaluation only, not published. College requires AP Top 25 verification; no props or injury model.')
    # Only deliver after the prediction transaction has successfully committed.
    # No extra database reads or scoreboard requests; no on-disk artifact.
    if nhl_handoff_sink is not None:
        from propline_cutover import build_handoff
        try:
            nhl_handoff_sink(build_handoff(nhl_capture, os.environ, now))
        except Exception:
            logging.warning('Optional NHL handoff unavailable; primary remains usable')
if __name__=='__main__':main()

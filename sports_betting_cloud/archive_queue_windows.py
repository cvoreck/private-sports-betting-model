"""SQL diagnostic for compact historical boxscore queue coverage.

Keep these windows aligned with historical_backfill.season_window.
No database or network access occurs on import.
"""
from datetime import date

SPORT_WINDOWS = {
    'americanfootball_nfl': (8, 1, 1, 2, 20),
    'americanfootball_ncaaf': (8, 1, 1, 2, 1),
    'baseball_mlb': (3, 1, 0, 11, 15),
    'basketball_ncaab': (10, 15, 1, 5, 1),
    'basketball_nba': (10, 1, 1, 7, 1),
    'icehockey_nhl': (10, 1, 1, 7, 1),
}
START_SEASONS = tuple(range(2021, 2026))


def queue_window_sql():
    """Prove compact date eligibility and preserve the exact legacy date key."""
    ranges = []
    for sport, (sm, sd, delta, em, ed) in SPORT_WINDOWS.items():
        for year in START_SEASONS:
            lo = date(year, sm, sd)
            hi = date(year + delta, em, ed)
            ranges.append(f"('{sport}', DATE '{lo}', DATE '{hi}')")
    values = ', '.join(ranges)
    return (
        "c.season_type=2 AND c.played_at<now() "
        "AND h.item_key=to_char(c.played_at AT TIME ZONE 'America/New_York','YYYYMMDD') "
        "AND EXISTS (SELECT 1 FROM (VALUES " + values +
        ") AS w(sport,lo,hi) WHERE w.sport=c.sport "
        "AND (c.played_at AT TIME ZONE 'America/New_York')::date BETWEEN w.lo AND w.hi)"
    )

import copy
import datetime as dt
import json
import unittest
from unittest.mock import Mock, patch
import propline_odds as p

NOW = dt.datetime(2026, 12, 4, 14, tzinfo=dt.timezone.utc)
GAME = dict(sport_key=p.SPORT, espn_id='123', regular_season=True, verification_source='espn',
            home_team='Boston Bruins', away_team='New York Rangers', commence_time='2026-12-05T01:00:00Z')
PRIMARY = dict(id='primary-id', home_team=GAME['home_team'], away_team=GAME['away_team'],
               commence_time=GAME['commence_time'], bookmakers=[])
MARKET = dict(key='h2h', last_update='2026-12-04T13:58:00Z', outcomes=[
    dict(name=GAME['home_team'], price=-120), dict(name=GAME['away_team'], price=110)])
EVENT = dict(id='42', sport_key='hockey_nhl', home_team=GAME['home_team'], away_team=GAME['away_team'],
             commence_time=GAME['commence_time'], bookmakers=[dict(key='draftkings', markets=[MARKET])])
HEADERS = {'X-Daily-Limit':'1000','X-Daily-Used':'10','X-Daily-Remaining':'990'}

class TestPropLine(unittest.TestCase):
    def setUp(self):
        self.primary, self.game, self.event = copy.deepcopy((PRIMARY, GAME, EVENT))
        self.permit = p.PilotPermit(enabled=True, scheduled_first_attempt=True, quota_remaining=991, quota_at=NOW)
        self.transport = Mock(return_value=(HEADERS, json.dumps([self.event]).encode()))

    def delta(self, primary=None, events=None, games=None):
        return p.fallback_delta([self.primary] if primary is None else primary,
                                [self.event] if events is None else events,
                                [self.game] if games is None else games, NOW)

    def collect(self, permit=None, primary=None):
        return p.collect_nhl([self.primary] if primary is None else primary, [self.game], NOW,
                             self.permit if permit is None else permit, 'fixture-only', self.transport)

    def test_existing_id_and_labels_preserved(self):
        d = self.delta()[0]
        self.assertEqual(d['id'], 'primary-id')
        self.assertEqual(d['source'], 'propline')
        self.assertFalse(d['new_event'])
        self.assertEqual(self.primary, PRIMARY)

    def test_missing_game_namespaced(self):
        d = self.delta(primary=[])[0]
        self.assertEqual(d['id'], 'espn:icehockey_nhl:123')
        self.assertTrue(d['new_event'])

    def test_primary_never_overwritten(self):
        self.primary['bookmakers'] = copy.deepcopy(self.event['bookmakers'])
        self.assertEqual(self.delta(), [])

    def test_complete_primary_no_request(self):
        self.primary['bookmakers'] = [dict(key=k, markets=[MARKET]) for k in p.BOOKS]
        self.assertEqual(self.collect(), [])
        self.transport.assert_not_called()

    def test_default_disabled(self):
        with self.assertRaises(p.Refused): self.collect(p.PilotPermit())
        self.transport.assert_not_called()

    def test_single_attempt(self):
        self.assertEqual(len(self.collect()), 1)
        with self.assertRaises(p.Refused): self.collect()
        self.transport.assert_called_once()

    def test_failure_no_retry(self):
        self.transport.side_effect = OSError('fixture')
        for _ in range(2):
            with self.assertRaises(p.Refused): self.collect()
        self.transport.assert_called_once()

    def test_preflight_reserve(self):
        self.permit.quota_remaining = 102
        with self.assertRaises(p.Refused): self.collect()
        self.transport.assert_not_called()

    def test_stale_preflight(self):
        self.permit.quota_at = NOW-dt.timedelta(minutes=6)
        with self.assertRaises(p.Refused): self.collect()
        self.transport.assert_not_called()

    def test_bad_quota_headers(self):
        self.transport.return_value = ({}, b'[]')
        with self.assertRaises(p.Refused): self.collect()

    def test_after_request_reserve(self):
        self.transport.return_value = (dict(HEADERS, **{'X-Daily-Used':'899','X-Daily-Remaining':'101'}), b'[]')
        with self.assertRaises(p.Refused): self.collect()

    def test_response_cap(self):
        self.transport.return_value = (HEADERS, b'x'*(p.MAX_RESPONSE+1))
        with self.assertRaises(p.Refused): self.collect()

    def test_compact_cap(self):
        with patch.object(p, 'MAX_COMPACT', 1), self.assertRaises(p.Refused): self.delta()

    def test_reject_ambiguous_primary(self):
        self.assertEqual(self.delta(primary=[self.primary, dict(self.primary,id='other')]), [])

    def test_reject_duplicate_provider(self):
        self.assertEqual(self.delta(events=[self.event, dict(self.event,id='other')]), [])

    def test_reject_swapped_orientation(self):
        self.event['home_team'], self.event['away_team'] = self.event['away_team'], self.event['home_team']
        self.assertEqual(self.delta(), [])

    def test_reject_unverified(self):
        self.game['regular_season'] = False
        self.assertEqual(self.delta(), [])
        self.assertEqual(self.collect(), [])
        self.transport.assert_not_called()

    def test_reject_conflicting_crosswalk(self):
        self.event['espn_event_id'] = '999'
        self.assertEqual(self.delta(), [])

    def test_reject_stale(self):
        self.event['bookmakers'][0]['markets'][0]['last_update'] = '2026-12-04T13:40:00Z'
        self.assertEqual(self.delta(), [])

    def test_reject_non_moneyline(self):
        self.event['bookmakers'][0]['markets'][0]['key'] = 'spreads'
        self.assertEqual(self.delta(), [])

    def test_reject_one_sided_and_bad_prices(self):
        m=self.event['bookmakers'][0]['markets'][0]
        for outcomes in ([MARKET['outcomes'][0]], [dict(name=GAME['home_team'],price=True),MARKET['outcomes'][1]]):
            m['outcomes']=outcomes
            self.assertEqual(self.delta(), [])

    def test_duplicate_book_market_rejected(self):
        self.event['bookmakers'][0]['markets'].append(copy.deepcopy(MARKET))
        self.assertEqual(self.delta(), [])

    def test_reject_reversed_primary(self):
        self.primary['home_team'], self.primary['away_team'] = self.primary['away_team'], self.primary['home_team']
        self.assertEqual(self.delta(), [])
        self.assertEqual(self.collect(), [])
        self.transport.assert_not_called()

    def test_reject_provider_matching_two_verified_games(self):
        first = dict(self.game, commence_time='2026-12-05T00:15:00Z')
        second = dict(self.game, espn_id='456', commence_time='2026-12-05T01:45:00Z')
        self.assertEqual(self.delta(primary=[], games=[first, second]), [])

    def test_reject_live(self):
        self.event['live']=True
        self.assertEqual(self.delta(), [])

    def test_http_content_length_rejected_before_read(self):
        response=Mock(status=200)
        response.getheader.side_effect=lambda k,d=None: str(p.MAX_RESPONSE+1) if k=='Content-Length' else d
        with patch.object(p.http.client,'HTTPSConnection') as conn:
            conn.return_value.getresponse.return_value=response
            with self.assertRaises(p.Refused): p._https('fixture-only')
            response.read.assert_not_called()
            conn.return_value.close.assert_called_once()

if __name__=='__main__': unittest.main()

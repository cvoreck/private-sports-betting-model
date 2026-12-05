"""Offline verification of explicitly authorized historical secret reuse."""
import copy
import datetime as dt
import hashlib
import json
import unittest

import propline_live_runner as live
import propline_odds as odds
import propline_shadow as shadow
import test_propline_independent as ind
import test_propline_live_runner as old

NOW=ind.NIGHT
DAY=ind.TARGET

class TestResearchReuse(unittest.TestCase):
    def setUp(self):
        self.case=ind.TestIndependent()
        self.case.setUp()
        self.b=ind.research_bundle(NOW-dt.timedelta(hours=4),DAY)
        self.case.b=self.b
        self.bind()

    def bind(self,at=NOW,used=10,marker='EXISTING_INPUT_SECRET',target=DAY):
        self.case.bind(at=at,target=target,used=used)
        self.raw=self.case.env['SEA_NHL_SHADOW_INPUT_JSON']
        digest=hashlib.sha256(self.raw.encode()).hexdigest()
        self.case.review[0]['comment']=self.case.review[0]['comment'].replace(
            'SEA_NHL_SHADOW_V2','SEA_NHL_SHADOW_V3').replace(digest,marker)

    def run_it(self,clock=lambda:NOW):
        return self.case.run_it(clock=clock)

    def refuse(self):
        with self.assertRaises(shadow.Refused):self.run_it()
        self.case.board.assert_not_called()
        self.case.transport.assert_not_called()

    def test_existing_secret_older_than_ten_minutes(self):
        r=self.run_it()
        self.assertEqual((r['status'],r['requests'],r['accepted_events'],r['shadow_selections']),
                         ('shadow_only',1,1,1))
        self.assertEqual(r['input_sha256'],hashlib.sha256(self.raw.encode()).hexdigest())
        self.assertEqual(r['input_bytes'],len(self.raw.encode()))
        self.assertEqual(r['input_age_seconds'],14400)
        self.assertTrue(r['historical_input_reused'])
        self.assertFalse(r['model_promoted'])
        self.assertIsNone(r['coverage_gaps'])
        self.case.board.assert_called_once_with(DAY)
        self.case.transport.assert_called_once()

    def test_pacific_midnight_same_target(self):
        now=NOW+dt.timedelta(hours=5)
        self.case.secondary['bookmakers'][0]['markets'][0]['last_update']=now.isoformat()
        self.case.transport.return_value=(self.case.transport.return_value[0],
            json.dumps([self.case.secondary]).encode())
        self.bind(at=now)
        r=self.run_it(clock=lambda:now)
        self.assertEqual(r['target_day'],str(DAY))
        self.assertEqual(r['requests'],1)

    def test_exact_24h_boundary(self):
        self.b=ind.research_bundle(NOW-dt.timedelta(hours=24),DAY)
        self.case.b=self.b
        self.bind()
        self.assertEqual(self.run_it()['requests'],1)

    def test_expired_historical_input(self):
        self.b['exported_at']=(NOW-dt.timedelta(hours=24,seconds=1)).isoformat()
        self.bind()
        self.refuse()

    def test_future_export(self):
        self.b['exported_at']=(NOW+dt.timedelta(seconds=1)).isoformat()
        self.bind()
        self.refuse()

    def test_v2_does_not_inherit_longer_age(self):
        self.case.bind()
        self.refuse()

    def test_v3_requires_fixed_marker(self):
        self.bind(marker='a'*64)
        self.refuse()

    def test_v3_wrong_target(self):
        self.bind(target=DAY+dt.timedelta(days=1))
        self.refuse()

    def test_v3_wrong_run(self):
        self.case.review[0]['comment']=self.case.review[0]['comment'].replace(' 123 ',' 124 ')
        self.refuse()

    def test_v3_wrong_commit(self):
        self.case.review[0]['comment']=self.case.review[0]['comment'].replace(old.SHA,'b'*40)
        self.refuse()

    def test_v3_wrong_reviewer(self):
        self.case.review[0]['user']['id']=0
        self.refuse()

    def test_v3_no_review(self):
        self.case.review.clear()
        self.refuse()

    def test_v3_stale_quota(self):
        self.bind(at=NOW-dt.timedelta(minutes=6))
        self.refuse()

    def test_v3_insufficient_quota(self):
        self.bind(used=898)
        self.refuse()

    def test_v3_discard_all_old_primary(self):
        primary=dict(copy.deepcopy(old.PRIMARY),sport_key=odds.SPORT,
                     commence_time=self.case.event['date'])
        primary['bookmakers']=[dict(key=k,markets=[dict(key='h2h')]) for k in odds.BOOKS]
        self.b.update(cache_present=True,cache_at=self.b['exported_at'],primary=[primary])
        self.bind()
        r=self.run_it()
        self.assertEqual(r['requests'],1)
        self.assertFalse(r['primary_baseline_available'])
        self.assertIsNone(r['coverage_gaps'])

    def test_v3_even_fresh_primary_not_a_baseline(self):
        self.b=ind.research_bundle(NOW,DAY)
        self.case.b=self.b
        self.b.update(cache_present=True,cache_at=NOW.isoformat(),
                      primary=[dict(copy.deepcopy(old.PRIMARY),sport_key=odds.SPORT)])
        self.bind()
        r=self.run_it()
        self.assertFalse(r['primary_baseline_available'])
        self.assertIsNone(r['coverage_gaps'])

    def test_invalid_candidate_refused(self):
        self.b['model']['coefficients']['weights']=[]
        self.bind()
        self.refuse()

    def test_duplicate_keys_refused(self):
        self.case.env['SEA_NHL_SHADOW_INPUT_JSON']=self.raw[:-1]+',"source":"sea-readonly-nhl-research-v2"}'
        # JSON parser raises the same fail-closed Refused on duplicates.
        self.refuse()

    def test_oversized_secret_refused(self):
        self.case.env['SEA_NHL_SHADOW_INPUT_JSON']=self.raw+' '*live.MAX_HANDOFF
        self.refuse()

    def test_expiration_during_espn_stops_vendor(self):
        self.b=ind.research_bundle(NOW-dt.timedelta(hours=24),DAY)
        self.case.b=self.b
        self.bind()
        calls=iter([NOW,NOW,NOW,NOW+dt.timedelta(seconds=1)])
        with self.assertRaises(shadow.Refused):self.run_it(clock=lambda:next(calls))
        self.case.board.assert_called_once()
        self.case.transport.assert_not_called()

    def test_v3_no_games_no_vendor(self):
        self.case.board.return_value=([],20)
        self.assertEqual(self.run_it()['status'],'no_eligible_games')
        self.case.transport.assert_not_called()

    def test_v3_vendor_failure_no_retry(self):
        self.case.transport.side_effect=OSError('fixture')
        self.assertEqual(self.run_it()['status'],'optional_stopped')
        self.case.transport.assert_called_once()

    def test_v3_cannot_authorize_v1_source(self):
        self.case.env['SEA_NHL_SHADOW_INPUT_JSON']=json.dumps(old.bundle(NOW))
        self.refuse()

"""Offline regression tests for the Phase 3 read-only planning gate."""
import unittest
from unittest.mock import MagicMock
from archive_storage_plan import (
    MB, ELIGIBLE_SQL, build_plan, storage_policy, validate_days,
)


class StoragePolicyTests(unittest.TestCase):
    def test_thresholds(self):
        for size, archive, restrict, at_limit in [
            (325 * MB, False, False, False),
            (400 * MB - 1, False, False, False),
            (400 * MB, True, False, False),
            (475 * MB - 1, True, False, False),
            (475 * MB, True, True, False),
            (500 * MB, True, True, True),
            (604 * MB, True, True, True),
        ]:
            with self.subTest(size=size):
                p = storage_policy(size)
                self.assertEqual(p['archive_needed'], archive)
                self.assertEqual(p['restrict_nonessential_recommended'], restrict)
                self.assertEqual(p['at_or_above_limit'], at_limit)
                self.assertFalse(p['reclamation_authorized'])
                self.assertFalse(p['automatic_archival_enabled'])
                self.assertFalse(p['collection_restriction_enforced'])
        self.assertEqual(storage_policy(604 * MB)['bytes_to_target'], 279 * MB)
        self.assertEqual(storage_policy(100 * MB)['bytes_to_target'], 0)

    def test_invalid_inputs(self):
        for size in (-1, 1.5, True, '604'):
            with self.assertRaises(ValueError):
                storage_policy(size)
        for days in (0, 30, 89, 90.5, True):
            with self.assertRaises(ValueError):
                validate_days(days)
        self.assertEqual(validate_days(90), 90)


class PlanningTests(unittest.TestCase):
    def fake_conn(self, size, candidates=()):
        conn = MagicMock()
        size_result = MagicMock()
        size_result.fetchone.return_value = {'bytes': size}
        candidate_result = MagicMock()
        candidate_result.fetchall.return_value = list(candidates)
        conn.execute.side_effect = [MagicMock(), MagicMock(), size_result, candidate_result]
        return conn

    def test_below_trigger_skips_candidate_scan(self):
        conn = self.fake_conn(399 * MB)
        report = build_plan(conn, 90)
        self.assertEqual(conn.execute.call_count, 3)
        self.assertFalse(report['eligibility_scan_performed'])
        self.assertEqual(report['candidate_rows'], 0)

    def test_at_trigger_returns_only_aggregates(self):
        conn = self.fake_conn(604 * MB, [
            {'sport': 'basketball_nba', 'candidate_rows': 2, 'payload_bytes': 300},
            {'sport': 'baseball_mlb', 'candidate_rows': 3, 'payload_bytes': 400},
        ])
        report = build_plan(conn, 90)
        self.assertEqual(report['candidate_rows'], 5)
        self.assertEqual(report['candidate_payload_bytes'], 700)
        self.assertTrue(report['read_only'])
        self.assertFalse(report['raw_payload_exported'])
        self.assertEqual(report['deleted_rows'], 0)
        self.assertEqual(report['external_api_calls'], 0)
        self.assertIn('READ ONLY', conn.execute.call_args_list[0].args[0])
        self.assertEqual(conn.execute.call_args_list[3].args, (ELIGIBLE_SQL, (90, 90)))

    def test_query_protects_freshness_recent_and_boxscore_dependencies(self):
        self.assertIn("h.source='espn' AND h.category='game'", ELIGIBLE_SQL)
        self.assertIn('c.source_collected_at >= h.collected_at', ELIGIBLE_SQL)
        self.assertIn('h.collected_at < now()', ELIGIBLE_SQL)
        self.assertIn('c.played_at < now()', ELIGIBLE_SQL)
        self.assertIn("b.category='boxscore'", ELIGIBLE_SQL)
        self.assertIn("c.home_score::text", ELIGIBLE_SQL)
        self.assertIn("c.away_score::text", ELIGIBLE_SQL)
        self.assertIn("GROUP BY h.sport", ELIGIBLE_SQL)
        self.assertNotIn('row_to_json', ELIGIBLE_SQL)
        self.assertNotIn('DELETE FROM', ELIGIBLE_SQL)

    def test_invalid_age_never_accesses_database(self):
        conn = MagicMock()
        with self.assertRaises(ValueError):
            build_plan(conn, 30)
        conn.execute.assert_not_called()


if __name__ == '__main__':
    unittest.main()

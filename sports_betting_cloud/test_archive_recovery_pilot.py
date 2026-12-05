import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from archive_bundle import stage_bundle
from archive_dependency_guard import verify_shadow_boundary, reclamation_preflight, DEPENDENCY_SQL
from archive_storage_plan import EXPANDED_FROM_SQL, ELIGIBILITY_FROM_SQL, QUEUE_SQL
from archive_candidate_batch import fetch_approved_batch, PILOT_SQL
from archive_private_storage import PrivateStorage
from archive_recovery_pilot import run_pilot, PILOT_BYTES
from test_archive_bundle import example
from test_archive_private_storage import FakeStorage

LEDGER = {"forecasts": [{"forecast": {"event_start": "2026-11-14T00:10:00+00:00"}}]}


class RecoveryPilotTests(unittest.TestCase):
    def test_shadow_boundary_fails_closed(self):
        self.assertEqual(verify_shadow_boundary(LEDGER), 1)
        for ledger in ({}, {"forecasts": []}, {"forecasts": [{"forecast": {
                "event_start": "2026-11-02T00:00:00+00:00"}}]}):
            with self.assertRaises(ValueError):
                verify_shadow_boundary(ledger)

    def test_expanded_predicate_protects_dates_and_queue(self):
        self.assertIn(DEPENDENCY_SQL, EXPANDED_FROM_SQL)
        self.assertIn(QUEUE_SQL, EXPANDED_FROM_SQL)
        self.assertNotIn(QUEUE_SQL, ELIGIBILITY_FROM_SQL)
        self.assertIn(EXPANDED_FROM_SQL, PILOT_SQL)

    def test_pilot_caps_before_database(self):
        conn = MagicMock()
        for ids, size in ((list(range(1,7)), 1000), ([1], PILOT_BYTES + 1)):
            with self.assertRaises(ValueError):
                fetch_approved_batch(conn, ids, 90, size, pilot=True)
        conn.execute.assert_not_called()

    def test_pilot_storage_requires_restore_and_separate_namespace(self):
        fake = FakeStorage()
        storage = PrivateStorage("a"*20, "sb_publishable_fake", "token", transport=fake)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle"
            digest = stage_bundle([example()], path)
            with self.assertRaises(ValueError):
                storage.put_verified_bundle(path, digest, 100000, pilot=True)
            self.assertFalse(fake.objects)
            restore = MagicMock(return_value=True)
            result = storage.put_verified_bundle(path, digest, 100000,
                                                 pilot=True, restore_check=restore)
            restore.assert_called_once()
            self.assertTrue(result["database_restore_verified"])
            self.assertTrue(result["prefix"].startswith("pilot/v1/"))
            self.assertFalse(result["reclamation_authorized"])

    def test_preflight_never_authorizes_deletion(self):
        checks = dict(archive_verified=True, restore_verified=True, durable_receipt=True,
                      source_unchanged=True, raw_readers_protected=True, shadow_protected=True,
                      quota_reserved=True, maintenance_approved=True)
        self.assertTrue(reclamation_preflight(**checks)["all_preflight_checks_passed"])
        self.assertFalse(reclamation_preflight(**checks)["reclamation_authorized"])
        checks["durable_receipt"] = False
        self.assertEqual(reclamation_preflight(**checks)["blockers"], ["durable_receipt"])

    def test_run_pilot_reads_only_and_rolls_back(self):
        conn, storage = MagicMock(), MagicMock(spec_set=PrivateStorage)
        storage.put_verified_bundle.return_value = {
            "authenticated_readback_verified": True, "database_restore_verified": True}
        with tempfile.TemporaryDirectory() as tmp:
            with patch("archive_recovery_pilot.fetch_approved_batch",
                       return_value=[(json.dumps(example())+"\n").encode()]) as fetch:
                result = run_pilot(conn, storage, [1], 90, Path(tmp)/"bundle", LEDGER)
        fetch.assert_called_once_with(conn, [1], 90, PILOT_BYTES, pilot=True)
        conn.rollback.assert_called_once()
        conn.execute.assert_not_called()
        self.assertEqual(result["source_deleted_rows"], 0)
        self.assertFalse(result["preflight"]["reclamation_authorized"])


if __name__ == "__main__":
    unittest.main()

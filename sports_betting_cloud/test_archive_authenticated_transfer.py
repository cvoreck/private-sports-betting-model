import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from archive_authenticated_transfer import (
    login_archive_identity, validate_public_key, smoke_transfer,
    transfer_approved_batch, SMOKE_BUDGET,
)
from archive_bundle import verify_bundle
from archive_private_storage import PrivateStorage
from test_archive_private_storage import FakeStorage
from test_archive_bundle import example

USER = "e7134b29-f1c0-44ea-9c16-aa5cbbd4818e"


class AuthenticatedTransferTests(unittest.TestCase):
    def test_password_login_and_exact_identity(self):
        transport = MagicMock(return_value=(200, json.dumps({
            "access_token": "fake-session",
            "user": {"id": USER, "role": "authenticated"}
        }).encode()))
        storage = login_archive_identity("a"*20, "sb_publishable_fake",
                                         "worker@example.test", "fake-password", USER,
                                         transport=transport)
        self.assertEqual(storage.headers["Authorization"], "Bearer fake-session")
        self.assertTrue(transport.call_args.args[1].endswith("/auth/v1/token?grant_type=password"))

    def test_reject_mismatched_identity(self):
        transport = MagicMock(return_value=(200, json.dumps({
            "access_token": "fake-session",
            "user": {"id": "other", "role": "authenticated"}
        }).encode()))
        with self.assertRaises(ValueError):
            login_archive_identity("a"*20, "sb_publishable_fake", "email", "password",
                                   USER, transport=transport)

    def test_reject_admin_key_before_network(self):
        transport = MagicMock()
        with self.assertRaises(ValueError):
            login_archive_identity("a"*20, "sb_secret_fake", "email", "password",
                                   USER, transport=transport)
        transport.assert_not_called()

    def test_synthetic_roundtrip_isolated(self):
        fake = FakeStorage()
        storage = PrivateStorage("a"*20, "sb_publishable_fake", "token", transport=fake)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle"
            receipt = smoke_transfer(storage, path, marker="test")
            rows = verify_bundle(path, receipt["manifest_sha256"])
            self.assertEqual(rows[0]["sport"], "synthetic_archive_test")
            self.assertTrue(rows[0]["payload"]["synthetic_archive_test"])
        self.assertTrue(receipt["synthetic_test"])
        self.assertFalse(receipt["reclamation_authorized"])
        self.assertLess(receipt["object_bytes"], SMOKE_BUDGET)

    def test_approved_transfer_never_deletes(self):
        conn, storage = MagicMock(), MagicMock(spec_set=PrivateStorage)
        storage.put_verified_bundle.return_value = {"reclamation_authorized": False}
        row = (json.dumps(example()) + "\n").encode()
        with tempfile.TemporaryDirectory() as tmp:
            with patch("archive_candidate_batch.fetch_approved_batch", return_value=[row]) as fetch:
                receipt = transfer_approved_batch(conn, storage, [1], 90, Path(tmp)/"bundle",
                                                  byte_limit=10000, transfer_budget_bytes=20000)
                fetch.assert_called_once_with(conn, [1], 90, 10000)
        storage.assert_private.assert_called_once_with()
        conn.rollback.assert_called_once()
        conn.execute.assert_not_called()
        self.assertFalse(receipt["reclamation_authorized"])

    def test_failed_read_rolls_back_and_never_uploads(self):
        conn, storage = MagicMock(), MagicMock(spec_set=PrivateStorage)
        with tempfile.TemporaryDirectory() as tmp:
            with patch("archive_candidate_batch.fetch_approved_batch", side_effect=ValueError):
                with self.assertRaises(ValueError):
                    transfer_approved_batch(conn, storage, [1], 90, Path(tmp)/"bundle",
                                            byte_limit=10000, transfer_budget_bytes=20000)
        storage.assert_private.assert_called_once_with()
        conn.rollback.assert_called_once()
        storage.put_verified_bundle.assert_not_called()


if __name__ == "__main__":
    unittest.main()

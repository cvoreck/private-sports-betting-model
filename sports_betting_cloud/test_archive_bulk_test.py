import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock
from archive_bulk_test import parse_usage
from archive_bulk_safety import BULK_TEST_IDS, run_bounded_bulk
from archive_bundle import stage_bundle
from archive_private_storage import PrivateStorage
from test_archive_bundle import example
from test_archive_private_storage import FakeStorage

NOW=datetime(2026,12,2,tzinfo=timezone.utc)
VALUES=dict(USAGE_CONFIRMED="true",USAGE_ASOF=NOW.isoformat(),
            USAGE_PERIOD_END=(NOW+timedelta(days=25)).isoformat(),
            USAGE_EGRESS_BYTES="730000000",USAGE_STORAGE_BYTES="4888")
LEDGER={"forecasts":[{"forecast":{"event_start":"2026-11-14T00:10:00+00:00"}}]}

class BulkTestGuards(unittest.TestCase):
    def test_usage_confirmation_required(self):
        for values in (dict(VALUES,USAGE_CONFIRMED="false"),
                       dict(VALUES,USAGE_EGRESS_BYTES="4000000000"),
                       dict(VALUES,USAGE_ASOF=(NOW-timedelta(days=2)).isoformat())):
            with self.assertRaises(ValueError):
                parse_usage(values,NOW)
        self.assertEqual(parse_usage(VALUES,NOW)["egress_bytes"],730000000)

    def test_exact_ids_before_network(self):
        source,registry,storage=MagicMock(),MagicMock(),MagicMock(spec_set=PrivateStorage)
        with self.assertRaises(ValueError):
            run_bounded_bulk(source,registry,storage,[[1]],90,"unused",LEDGER,{},test_only=True)
        source.execute.assert_not_called()
        registry.execute.assert_not_called()

    def test_prior_reservation_blocks_repeat(self):
        source,registry,storage=MagicMock(),MagicMock(),MagicMock(spec_set=PrivateStorage)
        registry.autocommit=True
        registry.info.host="db.example.supabase.co"
        registry.info.port=5432
        registry.execute.return_value.fetchone.side_effect=[{"acquired":True},{"already_attempted":1}]
        with self.assertRaises(ValueError):
            run_bounded_bulk(source,registry,storage,[BULK_TEST_IDS],90,"unused",LEDGER,{},test_only=True)
        source.execute.assert_not_called()
        storage.assert_private.assert_not_called()

    def test_test_namespace_isolated(self):
        fake=FakeStorage()
        storage=PrivateStorage("a"*20,"sb_publishable_fake","token",transport=fake)
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"bundle"
            digest=stage_bundle([example()],path)
            receipt=storage.put_verified_bundle(path,digest,100000,bulk=True,bulk_test=True,
                                                 restore_check=MagicMock(return_value=True))
            self.assertEqual(receipt["prefix"],"bulk-test/v1/"+digest+"/")
            self.assertTrue(receipt["database_restore_verified"])
            self.assertFalse(receipt["reclamation_authorized"])

if __name__=="__main__":
    unittest.main()

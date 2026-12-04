import hashlib
import json
import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import MagicMock,patch
from archive_bulk_safety import (
    budget_check, check_ids, read_batch, revalidate_source, reserve_run, store_receipt,
    BULK_SQL, SOURCE_CHECK_SQL, PLAN_SQL, BATCH_EGRESS_RESERVATION,
    BATCH_STORAGE_RESERVATION, EGRESS_TARGET, STORAGE_TARGET
)
from archive_bundle import stage_bundle
from archive_private_storage import PrivateStorage
from archive_dependency_guard import refuse_incomplete_raw_history
from archive_reclamation_plan import assess
from test_archive_private_storage import FakeStorage
from test_archive_bundle import example

NOW=datetime(2026,12,2,tzinfo=timezone.utc)
USAGE=dict(asof=NOW-timedelta(hours=1),period_end=NOW+timedelta(days=25),
           egress_bytes=730_000_000,storage_bytes=4888)
MEASURE=dict(database_bytes=588928691,relation_bytes=563060736,
             heap_bytes=12738560,index_bytes=16171008,toast_bytes=534118400,
             inbound_foreign_keys=0)


class BulkSafetyTests(unittest.TestCase):
    def test_budget_caps(self):
        self.assertEqual(budget_check(USAGE,0,0,5,NOW),
                         (5*BATCH_EGRESS_RESERVATION,5*BATCH_STORAGE_RESERVATION))
        for usage in (dict(USAGE,egress_bytes=EGRESS_TARGET),
                      dict(USAGE,storage_bytes=STORAGE_TARGET),
                      dict(USAGE,asof=NOW-timedelta(days=2)),
                      dict(USAGE,period_end=NOW)):
            with self.assertRaises(ValueError):
                budget_check(usage,0,0,1,NOW)
        with self.assertRaises(ValueError):
            budget_check(USAGE,EGRESS_TARGET,0,1,NOW)

    def test_batch_ids_validation(self):
        self.assertEqual(check_ids([2,1]),[1,2])
        for ids in ([],[1,1],[True],list(range(1,102))):
            with self.assertRaises(ValueError):
                check_ids(ids)

    def test_read_source_bounded_and_rollback(self):
        conn=MagicMock()
        raw=json.dumps(example())
        conn.execute.return_value.fetchall.return_value=[dict(id=1,raw=raw)]
        self.assertEqual(read_batch(conn,[1],90),[(raw+"\n").encode()])
        self.assertTrue(any(call.args[0]==BULK_SQL for call in conn.execute.call_args_list))
        conn.rollback.assert_called_once()

    def test_source_hash_mismatch_fails_closed(self):
        conn=MagicMock()
        sha=hashlib.sha256((json.dumps(example())+"\n").encode()).hexdigest()
        conn.execute.return_value.fetchall.return_value=[dict(id=1,digest=sha)]
        self.assertTrue(revalidate_source(conn,[dict(id=1,sha256=sha)],90))
        conn.execute.return_value.fetchall.return_value=[dict(id=1,digest="0"*64)]
        with self.assertRaises(ValueError):
            revalidate_source(conn,[dict(id=1,sha256=sha)],90)
        self.assertEqual(conn.rollback.call_count,2)
        self.assertIn("sha256",SOURCE_CHECK_SQL)

    def test_reservation_precedes_transfer(self):
        conn=MagicMock()
        conn.execute.return_value.fetchone.return_value={"egress":0,"storage":0}
        run_id=reserve_run(conn,USAGE,2,now=NOW)
        calls=conn.execute.call_args_list
        self.assertIn("pg_advisory_xact_lock",calls[0].args[0])
        self.assertIn("INSERT INTO sea_archive_internal.reservations",calls[-1].args[0])
        self.assertEqual(calls[-1].args[1][0],run_id)

    def test_bulk_requires_restore(self):
        fake=FakeStorage()
        storage=PrivateStorage("a"*20,"sb_publishable_fake","token",transport=fake)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"bundle"
            digest=stage_bundle([example()],path)
            with self.assertRaises(ValueError):
                storage.put_verified_bundle(path,digest,100000,bulk=True)
            receipt=storage.put_verified_bundle(path,digest,100000,bulk=True,
                                               restore_check=MagicMock(return_value=True))
            self.assertTrue(receipt["database_restore_verified"])
            self.assertEqual(receipt["prefix"],"v1/"+digest+"/")
            self.assertFalse(receipt["reclamation_authorized"])

    def test_receipt_written_only_after_source_revalidation(self):
        registry,source=MagicMock(),MagicMock()
        registry.execute.return_value.fetchone.side_effect=[
            {"reserved_storage":BATCH_STORAGE_RESERVATION},{"batches":0,"bytes":0}]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"bundle"
            digest=stage_bundle([example()],path)
            receipt=dict(manifest_sha256=digest,historical_pilot=False,synthetic_test=False,
                         authenticated_readback_verified=True,database_restore_verified=True,
                         public_url_denied=True,prefix="v1/"+digest+"/",
                         object_bytes=sum((path/n).stat().st_size for n in ("manifest.json","rows.jsonl.gz")))
            with patch("archive_bulk_safety.revalidate_source",side_effect=ValueError):
                with self.assertRaises(ValueError):
                    store_receipt(registry,"run",receipt,path,90,source)
            registry.execute.assert_not_called()
            with patch("archive_bulk_safety.revalidate_source",return_value=True) as check:
                self.assertEqual(store_receipt(registry,"run",receipt,path,90,source),digest)
                check.assert_called_once()
        statements=[c.args[0] for c in registry.execute.call_args_list]
        self.assertTrue(any("INSERT INTO sea_archive_internal.receipts" in sql for sql in statements))
        self.assertTrue(any("INSERT INTO sea_archive_internal.receipt_rows" in sql for sql in statements))

    def test_reclamation_screen_never_authorizes(self):
        report=assess(MEASURE)
        self.assertEqual(report["bytes_to_target"],263928691)
        self.assertFalse(report["rewrite_headroom_screen_passed"])
        report=assess(MEASURE,free_disk_bytes=2_000_000_000,quota_headroom_confirmed=True)
        self.assertTrue(report["rewrite_headroom_screen_passed"])
        self.assertFalse(report["vacuum_full_authorized"])
        self.assertFalse(report["reclamation_authorized"])

    def test_raw_guard_and_receipt_exclusion(self):
        with self.assertRaises(RuntimeError):
            refuse_incomplete_raw_history()
        self.assertIn("sea_archive_internal.receipt_rows",PLAN_SQL)


if __name__=="__main__":
    unittest.main()

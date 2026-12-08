import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from archive_bundle import stage_bundle
from archive_scale import pack, allowance, execute_reviewed, require_local
from archive_locked_preflight import locked_checks
from archive_bulk_safety import SOURCE_CHECK_SQL
from archive_reclamation_plan import retained_rewrite_screen
from test_archive_bundle import example

LEDGER={"forecasts":[{"forecast":{"event_start":"2026-11-14T00:10:00+00:00"}}]}

class ScaleTests(unittest.TestCase):
    def test_pack_byte_and_count_caps(self):
        rows=[{"id":i,"raw_bytes":30_000} for i in range(1,101)]
        batches,oversized=pack(rows)
        self.assertEqual(oversized,[])
        self.assertEqual(sum(len(b["ids"]) for b in batches),100)
        self.assertTrue(all(b["raw_bytes"]<=1_000_000 for b in batches))
        batches,_=pack([{"id":i,"raw_bytes":1} for i in range(1,202)])
        self.assertEqual([len(b["ids"]) for b in batches],[100,100,1])

    def test_oversized_and_order(self):
        self.assertEqual(pack([{"id":1,"raw_bytes":1000001}]),([], [1]))
        with self.assertRaises(ValueError):
            pack([{"id":1,"raw_bytes":1},{"id":1,"raw_bytes":1}])

    def test_reservation_depends_on_exact_bytes(self):
        self.assertEqual(allowance(189664),(1068992,289664))
        self.assertEqual(allowance(1000000),(3500000,1100000))
        with self.assertRaises(ValueError):
            allowance(1000001)

    def test_deterministic_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            self.assertEqual(stage_bundle([example()],path/"first"),
                             stage_bundle([example()],path/"second"))

    def test_production_activation_disabled(self):
        with self.assertRaises(RuntimeError):
            execute_reviewed(None,None,None,[],90,None,None,None,activation=True)
        conn=MagicMock()
        conn.info.host="db.example.supabase.co"
        with self.assertRaises(ValueError):
            require_local(conn)

    def test_locked_source_mismatch(self):
        conn=MagicMock()
        sha="a"*64
        receipt=dict(id=1,digest=sha,manifest_sha256=sha,object_prefix="v1/"+sha+"/",
                     restore_verified=True,source_revalidated=True,row_count=1)
        conn.execute.return_value.fetchone.return_value={"acquired":True}
        conn.execute.return_value.fetchall.side_effect=[[receipt],[{"id":1,"digest":"b"*64}]]
        with self.assertRaises(ValueError):
            locked_checks(conn,[{"id":1,"sha256":sha}],sha,90,LEDGER)
        self.assertTrue(any("LOCK TABLE" in call.args[0] for call in conn.execute.call_args_list))
        self.assertFalse(any("DELETE FROM" in call.args[0] for call in conn.execute.call_args_list))

    def test_retained_screen_never_authorizes(self):
        report=retained_rewrite_screen(relation_bytes=563060736,total_payload_bytes=475592584,
            retained_payload_bytes=259713345,disk_capacity_bytes=2000000000,disk_used_bytes=880000000)
        self.assertFalse(report["full_repack_screen_passed"])
        self.assertTrue(report["retained_copy_screen_passed"])
        self.assertFalse(report["maintenance_authorized"])

    def test_test_receipt_not_production_removal_proof(self):
        conn=MagicMock()
        sha="a"*64
        conn.execute.return_value.fetchone.return_value={"acquired":True}
        conn.execute.return_value.fetchall.return_value=[dict(id=1,digest=sha,manifest_sha256=sha,
            object_prefix="bulk-test/v1/"+sha+"/",restore_verified=True,source_revalidated=True)]
        with self.assertRaises(ValueError):
            locked_checks(conn,[{"id":1,"sha256":sha}],sha,90,LEDGER)
        self.assertFalse(any(call.args[0]==SOURCE_CHECK_SQL for call in conn.execute.call_args_list))

if __name__=="__main__":
    unittest.main()

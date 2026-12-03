import unittest
from datetime import datetime,timezone,timedelta
from unittest.mock import MagicMock,patch
from pathlib import Path
from archive_rollout_limits import APPROVED,EXPIRES,check_scope,check_window,check_connection
from archive_rollout import rollout
from archive_automatic import select_batches
from archive_scale import allowance
from archive_storage_plan import TRIGGER_BYTES

class RolloutTests(unittest.TestCase):
    def test_reviewed_scope_and_budget(self):
        ids=set()
        for group,size in APPROVED:
            self.assertEqual(len(group),30)
            self.assertEqual(list(group),sorted(group))
            self.assertFalse(ids.intersection(group))
            ids.update(group)
            check_scope({"ids":list(group),"raw_bytes":size})
            with self.assertRaises(ValueError):
                check_scope({"ids":list(group),"raw_bytes":size+1})
        self.assertEqual(len(ids),60)
        self.assertEqual(sum(allowance(size)[0] for _,size in APPROVED),4144078)

    def test_expired_and_invalid_time(self):
        check_window(EXPIRES-timedelta(seconds=1))
        for value in (EXPIRES,datetime(2026,12,3)):
            with self.assertRaises(ValueError):
                check_window(value)

    def test_registry_session_connection(self):
        c=MagicMock()
        c.info.host="aws-0-us-west-2.pooler.supabase.com"
        c.info.user="postgres.gnouhompkhhmyufopoyf"
        c.info.dbname="postgres"
        c.info.port=6543
        check_connection(c)
        with self.assertRaises(ValueError):
            check_connection(c,registry=True)
        c.info.port=5432
        check_connection(c,registry=True)
        c.info.user="postgres.other"
        with self.assertRaises(ValueError):
            check_connection(c,registry=True)

    def test_automatic_caps_and_trigger(self):
        report={"oversized_ids":[],"batches":list(range(9))}
        self.assertEqual(select_batches(report,TRIGGER_BYTES-1),[])
        self.assertEqual(select_batches(report,TRIGGER_BYTES),list(range(5)))
        with self.assertRaises(ValueError):
            select_batches({"oversized_ids":[1],"batches":[]},TRIGGER_BYTES)

    def test_verified_batches_skipped(self):
        source,registry,storage=MagicMock(),MagicMock(),MagicMock()
        journals=[{"approved_ids":list(ids),"raw_bytes":size,"state":"verified",
                   "manifest_sha256":str(i)*64,"run_id":str(i)} for i,(ids,size) in enumerate(APPROVED,1)]
        registry.execute.return_value.fetchall.side_effect=[journals]+[
            [{"row_id":rid} for rid in ids] for ids,_ in APPROVED]
        ledger={"forecasts":[{"forecast":{"event_start":"2026-11-14T00:10:00+00:00"}}]}
        with patch("archive_rollout.check_window"),patch("archive_rollout.coordinator"),patch("archive_rollout.run_reviewed_batches") as run:
            result=rollout(source,registry,storage,Path("unused"),ledger,{})
            run.assert_not_called()
        self.assertEqual(len(result["verified_receipts"]),2)
        self.assertEqual(result["source_deleted_rows"],0)

if __name__=="__main__":
    unittest.main()

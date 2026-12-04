import hashlib
import unittest
from datetime import datetime,timezone,timedelta
from unittest.mock import MagicMock,patch
import archive_removal as removal
import archive_removal_scope as limits
from archive_bulk_removal_execute import main,pending_scope

def receipt(d,n=1,start=1):
    return dict(manifest_sha256=d,object_prefix="v1/"+d+"/",row_count=n,
        entries=[dict(id=i,sha256="c"*64) for i in range(start,start+n)])

class BulkRemovalTests(unittest.TestCase):
    def setUp(self):
        self.first=receipt(limits.FIRST_DIGEST,53,1000)
        self.a=receipt("a"*64,2,1)
        self.b=receipt("b"*64,1,3)
        self.full=[self.first,self.a,self.b]
        self.digest=hashlib.sha256(("\n".join(r["manifest_sha256"]+":"+str(r["row_count"])
            for r in (self.a,self.b))).encode()).hexdigest()
        self.deadline=datetime.now(timezone.utc)+timedelta(minutes=1)
    def fixture(self):
        return patch.multiple(limits,REMAINING_DIGEST=self.digest,REMAINING_ROWS=3,REMAINING_RECEIPTS=2)
    def test_scope_excludes_first_and_rejects_changed_plan(self):
        with self.fixture():
            self.assertEqual(limits.fixed_scope(self.full),[self.a,self.b])
            with self.assertRaises(ValueError):
                limits.fixed_scope([self.first,dict(self.a,row_count=3),self.b])
    def test_resume_selects_only_remaining_receipt(self):
        with self.fixture():
            selected,auth,total=limits.make_tranche(self.full,[self.b],{"b"*64:100},self.deadline,"0/0")
            self.assertEqual(selected,[self.b])
            self.assertEqual(total,100)
            self.assertEqual(auth.authorize("b"*64,[3],self.deadline),100)
            for digest,ids in (("a"*64,[1,2]),("b"*64,[4]),(limits.FIRST_DIGEST,list(range(53)))):
                with self.assertRaises(RuntimeError):
                    auth.authorize(digest,ids,self.deadline)
    def test_selection_rejects_duplicate_and_outside_scope(self):
        with self.fixture():
            for pending,sizes in (([self.first],{limits.FIRST_DIGEST:100}),
                  ([self.a,self.a],{"a"*64:100}),([dict(self.b,entries=[dict(id=999)])],{"b"*64:100})):
                with self.assertRaises(ValueError):
                    limits.make_tranche(self.full,pending,sizes,self.deadline,"0/0")
    def test_selection_bounds(self):
        candidates=[receipt(f"{i:064x}") for i in range(101)]
        sizes={r["manifest_sha256"]:350_000 for r in candidates}
        self.assertEqual(len(limits.select_tranche(candidates,sizes)[0]),100)
        with patch.object(limits,"MAX_PAYLOAD",1_000_000):
            selected,total=limits.select_tranche(candidates,sizes)
            self.assertEqual(len(selected),2)
            self.assertEqual(total,700_000)
        with self.assertRaises(ValueError):
            limits.select_tranche(candidates,{})
    def test_expired_authorization(self):
        with self.fixture():
            past=datetime.now(timezone.utc)-timedelta(seconds=1)
            _,auth,_=limits.make_tranche(self.full,[self.b],{"b"*64:100},past,"0/0")
            with self.assertRaises(RuntimeError):
                auth.authorize("b"*64,[3],past)
    def test_bulk_gate_stops_before_network_or_db(self):
        with patch.object(removal,"BULK_REMOVAL_ENABLED",False),patch("archive_bulk_removal_execute.verify_deployed_guards") as guard:
            with self.assertRaises(SystemExit):
                main()
            guard.assert_not_called()
            source,writer,storage=MagicMock(),MagicMock(),MagicMock()
            with self.fixture():
                _,auth,_=limits.make_tranche(self.full,[self.b],{"b"*64:100},self.deadline,"0/0")
                with self.assertRaises(RuntimeError):
                    removal.remove_one(source,writer,storage,self.b,None,None,"test","b"*64,
                        deadline=self.deadline,authorization=auth)
            source.execute.assert_not_called()
            writer.execute.assert_not_called()
            storage.call.assert_not_called()
    def test_wal_delta_must_be_nonnegative_integer(self):
        c=MagicMock()
        c.execute.return_value.fetchone.return_value={"bytes":123}
        self.assertEqual(limits.wal_delta(c,"0/0"),123)
        for value in (-1,None,"123"):
            c.execute.return_value.fetchone.return_value={"bytes":value}
            with self.assertRaises(ValueError):
                limits.wal_delta(c,"0/0")
    def test_resume_requires_first_receipt_removed(self):
        c=MagicMock()
        c.execute.return_value.fetchone.return_value={"removed_rows":53}
        with self.fixture(),patch("archive_bulk_removal_execute.reconcile",return_value=([self.b],55)):
            self.assertEqual(pending_scope(c,self.full),([self.b],55))
            c.execute.return_value.fetchone.return_value=None
            with self.assertRaises(ValueError):
                pending_scope(c,self.full)

    def test_enabled_bulk_gate_requires_exact_digest_and_rehearsal(self):
        from os import environ
        env={"GITHUB_EVENT_NAME":"workflow_dispatch",
             "GITHUB_REF":"refs/heads/phase3/archive-safety-plan-20261202",
             "SEA_FIRST_REMOVAL_REHEARSED":"true",
             "APPROVED_PLAN_SHA256":limits.REMAINING_DIGEST}
        auth=limits.Tranche(limits.REMAINING_DIGEST,(("b"*64,(3,),100),),
                            self.deadline,"0/0")
        with patch.object(removal,"BULK_REMOVAL_ENABLED",True),patch.dict(environ,env,clear=True):
            self.assertEqual(removal.require_live_approval("b"*64,[3],self.deadline,auth),100)
            for digest,ids in (("a"*64,[3]),("b"*64,[4]),(limits.FIRST_DIGEST,list(range(53)))):
                with self.assertRaises(RuntimeError):
                    removal.require_live_approval(digest,ids,self.deadline,auth)
            for key in ("APPROVED_PLAN_SHA256","SEA_FIRST_REMOVAL_REHEARSED","GITHUB_REF"):
                with patch.dict(environ,{key:"invalid"}),self.assertRaises(RuntimeError):
                    removal.require_live_approval("b"*64,[3],self.deadline,auth)

    def test_locked_wal_boundary_is_distinct_from_payload_mismatch(self):
        c=MagicMock()
        c.execute.return_value.fetchone.return_value={"n":100}
        with patch("archive_removal.wal_delta",return_value=limits.MAX_WAL-1):
            removal.check_locked_budget(c,[3],100,"0/0")
        with patch("archive_removal.wal_delta",return_value=limits.MAX_WAL):
            with self.assertRaises(removal.LockedWalBoundary):
                removal.check_locked_budget(c,[3],100,"0/0")
        with patch("archive_removal.wal_delta",return_value=limits.MAX_WAL) as measure:
            with self.assertRaises(ValueError):
                removal.check_locked_budget(c,[3],101,"0/0")
            measure.assert_not_called()

if __name__=="__main__":
    unittest.main()

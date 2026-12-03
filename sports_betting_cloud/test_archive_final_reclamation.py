import unittest
from datetime import datetime,timezone,timedelta
from unittest.mock import patch
from archive_removal_execute import receipt_plan,check_measurement,first_only,FIRST_RECEIPT,FIRST_ROWS,main as removal_main
from unittest.mock import MagicMock
from archive_removal import validate_receipt_scope,remove_one,require_live_approval
from archive_dependency_guard import refuse_if_archived_sources_removed

D="a"*64

class FinalReclamationTests(unittest.TestCase):
    def test_only_complete_production_receipt(self):
        r=dict(manifest_sha256=D,object_prefix="v1/"+D+"/",row_count=2,
               entries=[dict(id=1),dict(id=2)])
        self.assertEqual(validate_receipt_scope(r),[1,2])
        for bad in (dict(r,object_prefix="bulk-test/v1/"+D+"/"),dict(r,row_count=3),
                    dict(r,entries=[dict(id=1),dict(id=1)])):
            with self.assertRaises(ValueError):
                validate_receipt_scope(bad)

    def test_production_removal_hard_disabled(self):
        source,writer,storage=MagicMock(),MagicMock(),MagicMock()
        with patch('archive_removal.REMOVAL_ENABLED',False),self.assertRaises(RuntimeError):
            remove_one(source,writer,storage,{},None,None,"approval",D)
        source.execute.assert_not_called()
        writer.execute.assert_not_called()
        storage.call.assert_not_called()

    def test_replay_guards(self):
        conn=MagicMock()
        conn.execute.return_value.fetchone.side_effect=[(False,)]
        refuse_if_archived_sources_removed(conn)
        self.assertEqual(conn.execute.call_count,1)
        conn.reset_mock()
        conn.execute.return_value.fetchone.side_effect=[{"exists":True},{"missing":False}]
        refuse_if_archived_sources_removed(conn)
        conn.execute.return_value.fetchone.side_effect=[(True,),(True,)]
        with self.assertRaises(RuntimeError):
            refuse_if_archived_sources_removed(conn)

    def test_exact_plan_rejects_incomplete_scope(self):
        with self.assertRaises(ValueError):
            receipt_plan([dict(manifest_sha256=D,object_prefix="v1/"+D+"/",row_count=1)])

    def test_disk_measurement_gate(self):
        now=datetime.now(timezone.utc)
        usage=dict(asof=now-timedelta(minutes=5),period_end=now+timedelta(days=1),
                   egress_bytes=1300000000,storage_bytes=60000000)
        check_measurement(usage,45,now)
        for pct in (0,51,float("nan")):
            with self.assertRaises(ValueError):
                check_measurement(usage,pct,now)
        with self.assertRaises(ValueError):
            check_measurement(dict(usage,asof=now-timedelta(minutes=31)),45,now)

    def test_runner_disabled_before_network(self):
        with patch("archive_removal.REMOVAL_ENABLED",False),patch("archive_removal_execute.verify_deployed_guards") as guard:
            with self.assertRaises(SystemExit):
                removal_main()
            guard.assert_not_called()

    def test_first_approval_never_expands_on_rerun(self):
        first=dict(manifest_sha256=FIRST_RECEIPT,row_count=FIRST_ROWS)
        second=dict(manifest_sha256=D,row_count=40)
        scope=[first,second]
        self.assertEqual(first_only(scope,scope,0),[first])
        self.assertEqual(first_only(scope,[second],FIRST_ROWS),[])
        for pending,removed in ((scope,1),([second],0),([second],FIRST_ROWS+40)):
            with self.assertRaises(ValueError):
                first_only(scope,pending,removed)

    def test_live_gate_rejects_other_receipt_and_expiry(self):
        from os import environ
        now=datetime.now(timezone.utc)
        env={"SEA_FIRST_REMOVAL_REHEARSED":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
             "GITHUB_REF":"refs/heads/phase3/archive-safety-plan-20261202"}
        with patch.dict(environ,env,clear=True):
            require_live_approval(FIRST_RECEIPT,list(range(53)),now+timedelta(minutes=1))
            for digest,ids,deadline in ((D,list(range(53)),now+timedelta(minutes=1)),
                (FIRST_RECEIPT,[1],now+timedelta(minutes=1)),
                (FIRST_RECEIPT,list(range(53)),now)):
                with self.assertRaises(RuntimeError):
                    require_live_approval(digest,ids,deadline)
        with patch.dict(environ,{},clear=True),self.assertRaises(RuntimeError):
            require_live_approval(FIRST_RECEIPT,list(range(53)),now+timedelta(minutes=1))

if __name__=="__main__":
    unittest.main()

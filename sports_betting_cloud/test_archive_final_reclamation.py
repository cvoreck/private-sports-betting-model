import unittest
from unittest.mock import MagicMock
from archive_removal import validate_receipt_scope,remove_one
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
        with self.assertRaises(RuntimeError):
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

if __name__=="__main__":
    unittest.main()

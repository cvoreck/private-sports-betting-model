import json
import unittest
from unittest.mock import MagicMock
from archive_candidate_batch import BATCH_SQL, fetch_approved_batch
from test_archive_bundle import example


class ApprovedBatchTests(unittest.TestCase):
    def test_exact_ids_and_server_byte_budget(self):
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            {'id': 1, 'raw': json.dumps(example(1))},
            {'id': 2, 'raw': json.dumps(example(2))}]
        lines = fetch_approved_batch(conn, [2, 1], 90, 10000)
        self.assertEqual([json.loads(line)['id'] for line in lines], [1, 2])
        self.assertEqual(conn.execute.call_args.args,
                         (BATCH_SQL, (90, 90, [2, 1], 2, 10000)))
        self.assertIn('READ ONLY', conn.execute.call_args_list[0].args[0])
        self.assertIn('totals.bytes<=%s', BATCH_SQL)
        self.assertIn('totals.n=%s', BATCH_SQL)

    def test_missing_row_aborts_whole_batch(self):
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        with self.assertRaises(ValueError):
            fetch_approved_batch(conn, [1], 90, 10000)

    def test_duplicate_ids_no_database_access(self):
        conn = MagicMock()
        with self.assertRaises(ValueError):
            fetch_approved_batch(conn, [1, 1], 90, 10000)
        conn.execute.assert_not_called()

    def test_over_budget_fails_closed(self):
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            {'id': 1, 'raw': json.dumps(example())}]
        with self.assertRaises(ValueError):
            fetch_approved_batch(conn, [1], 90, 5)


if __name__ == '__main__':
    unittest.main()

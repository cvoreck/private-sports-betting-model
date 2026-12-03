import gzip
import json
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from archive_bundle import stage_bundle, verify_bundle


def example(i=1):
    return dict(id=i, collected_at='2000-01-01T00:00:00Z', source='espn',
                sport='basketball_nba', event_id=str(i), category='game',
                item_key='20210101',
                payload={'status': {'type': {'completed': True}}, 'score': '99',
                         'unicode': 'Café'})


class ArchiveBundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'bundle'

    def test_exact_roundtrip(self):
        rows = [example(1), example(2)]
        digest = stage_bundle(rows, self.directory)
        self.assertEqual(verify_bundle(self.directory, digest), rows)
        with self.assertRaises(FileExistsError):
            stage_bundle(rows, self.directory)

    def test_preserves_original_postgres_json_text(self):
        # Keep the existing schema, adding the precise number to the payload.
        raw = json.dumps(example()).replace('"score": "99"', '"score": 1.123456789012345678901')
        digest = stage_bundle([raw], self.directory)
        self.assertEqual(verify_bundle(self.directory, digest)[0]['payload']['score'],
                         Decimal('1.123456789012345678901'))
        with gzip.open(self.directory / 'rows.jsonl.gz', 'rb') as src:
            self.assertEqual(src.read(), (raw + '\n').encode('utf-8'))

    def test_wrong_manifest_digest(self):
        stage_bundle([example()], self.directory)
        with self.assertRaises(ValueError):
            verify_bundle(self.directory, '0' * 64)

    def test_corrupted_archive(self):
        digest = stage_bundle([example()], self.directory)
        with (self.directory / 'rows.jsonl.gz').open('ab') as f:
            f.write(b'x')
        with self.assertRaises(ValueError):
            verify_bundle(self.directory, digest)

    def test_row_limit(self):
        with self.assertRaises(ValueError):
            stage_bundle([example(1), example(2)], self.directory, row_limit=1)
        self.assertFalse((self.directory / 'manifest.json').exists())

    def test_byte_limit(self):
        with self.assertRaises(ValueError):
            stage_bundle([example()], self.directory, byte_limit=10)
        self.assertFalse((self.directory / 'manifest.json').exists())

    def test_duplicate_ids(self):
        with self.assertRaises(ValueError):
            stage_bundle([example(), example()], self.directory)

    def test_protected_category(self):
        row = example()
        row['category'] = 'boxscore'
        with self.assertRaises(ValueError):
            stage_bundle([row], self.directory)

    def test_nonfinal(self):
        row = example()
        row['payload']['status']['type']['completed'] = False
        with self.assertRaises(ValueError):
            stage_bundle([row], self.directory)

    def test_empty(self):
        with self.assertRaises(ValueError):
            stage_bundle([], self.directory)


if __name__ == '__main__':
    unittest.main()

"""No network: simulate a private bucket and exercise fail-closed behavior."""
import json
import tempfile
import unittest
from pathlib import Path
from archive_bundle import stage_bundle
from archive_private_storage import PrivateStorage, BUCKET
from test_archive_bundle import example


class FakeStorage:
    def __init__(self, public=False, corrupt=False, expose=False, overwrite=False):
        self.public = public
        self.corrupt = corrupt
        self.expose = expose
        self.overwrite = overwrite
        self.objects = {}
        self.calls = []

    def __call__(self, method, url, headers, body, limit):
        path = url.split('/storage/v1', 1)[1]
        self.calls.append((method, path, headers))
        if path.startswith('/bucket/'):
            return 200, json.dumps({'id': BUCKET, 'public': self.public}).encode()
        if path.startswith('/object/public/'):
            return (200, b'bad') if self.expose else (404, b'')
        if path.startswith('/object/authenticated/'):
            if 'Authorization' not in headers:
                return (200, b'bad') if self.expose else (403, b'')
            key = path.removeprefix('/object/authenticated/')
            data = self.objects[key]
            if self.corrupt:
                data = bytes([data[0] ^ 1]) + data[1:]
            return 200, data
        if method == 'POST':
            key = path.removeprefix('/object/')
            if self.overwrite or key in self.objects:
                return 409, b''
            self.objects[key] = body
            return 200, b''
        raise AssertionError('Unexpected request')


class PrivateStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'bundle'
        self.digest = stage_bundle([example()], self.directory)

    def storage(self, fake):
        return PrivateStorage('a'*20, 'fake-key', 'fake-token', transport=fake)

    def test_roundtrip_and_no_overwrite(self):
        fake = FakeStorage()
        receipt = self.storage(fake).put_verified_bundle(self.directory, self.digest, 100000)
        self.assertTrue(receipt['authenticated_readback_verified'])
        self.assertFalse(receipt['reclamation_authorized'])
        self.assertFalse(receipt['database_restore_verified'])
        self.assertEqual(len(fake.objects), 2)
        for method, path, headers in fake.calls:
            if method == 'POST':
                self.assertEqual(headers['x-upsert'], 'false')
            if path.startswith('/object/public/'):
                self.assertNotIn('Authorization', headers)

    def test_synthetic_namespace_is_separate(self):
        fake = FakeStorage()
        receipt = self.storage(fake).put_verified_bundle(
            self.directory, self.digest, 100000, smoke=True)
        self.assertTrue(receipt['synthetic_test'])
        self.assertTrue(receipt['prefix'].startswith('smoke/v1/'))
        self.assertTrue(all(key.startswith(BUCKET + '/smoke/v1/') for key in fake.objects))
        self.assertFalse(receipt['reclamation_authorized'])

    def test_public_bucket_fails_before_upload(self):
        fake = FakeStorage(public=True)
        with self.assertRaises(ValueError):
            self.storage(fake).put_verified_bundle(self.directory, self.digest, 100000)
        self.assertEqual(len(fake.objects), 0)

    def test_corrupted_readback_fails(self):
        fake = FakeStorage(corrupt=True)
        with self.assertRaises(ValueError):
            self.storage(fake).put_verified_bundle(self.directory, self.digest, 100000)

    def test_public_url_exposure_fails(self):
        fake = FakeStorage(expose=True)
        with self.assertRaises(ValueError):
            self.storage(fake).put_verified_bundle(self.directory, self.digest, 100000)

    def test_existing_object_conflict_fails(self):
        fake = FakeStorage(overwrite=True)
        with self.assertRaises(ValueError):
            self.storage(fake).put_verified_bundle(self.directory, self.digest, 100000)

    def test_insufficient_budget_no_network(self):
        fake = FakeStorage()
        with self.assertRaises(ValueError):
            self.storage(fake).put_verified_bundle(self.directory, self.digest, 1)
        self.assertEqual(fake.calls, [])

    def test_reject_wrong_project_host(self):
        with self.assertRaises(ValueError):
            PrivateStorage('evil.example', 'key', 'token')


if __name__ == '__main__':
    unittest.main()

"""Private Supabase Storage adapter, intentionally not wired into workflows.

No bucket creation, credentials, public uploads, overwrites or DB deletion.
Caller must independently authorize the destination and global quota budget.
"""
import json
import re
import tempfile
from pathlib import Path
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.error import HTTPError
from archive_bundle import verify_bundle

MAX_OBJECT_BYTES = 6_000_000
MAX_MANIFEST_BYTES = 200_000
BUCKET = 'sea-history-archive'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_request(method, url, headers, body, limit):
    """No redirects, proxies, retries or response body logging."""
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(request, timeout=30) as response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError('Storage response exceeds limit')
            return response.status, data
    except HTTPError as exc:
        code = exc.code
        exc.close()
        return code, b''


class PrivateStorage:
    def __init__(self, project_ref, api_key, access_token, transport=http_request):
        if not isinstance(project_ref, str) or not re.fullmatch(r'[a-z0-9]{20}', project_ref):
            raise ValueError('Expected exact Supabase project reference')
        for value in (api_key, access_token):
            if not isinstance(value, str) or not value.strip() or '\n' in value or '\r' in value:
                raise ValueError('Missing or invalid storage credential')
        self.base = 'https://' + project_ref + '.supabase.co/storage/v1'
        self.headers = {'apikey': api_key, 'Authorization': 'Bearer ' + access_token}
        self.transport = transport

    def call(self, method, path, limit, body=None, public=False, headers=None):
        auth = {} if public else dict(self.headers)
        auth.update(headers or {})
        return self.transport(method, self.base + path, auth, body, limit)

    def assert_private(self):
        status, data = self.call('GET', '/bucket/' + BUCKET, 65536)
        if status != 200:
            raise ValueError('Cannot verify archive bucket')
        metadata = json.loads(data)
        if metadata.get('id') != BUCKET or metadata.get('public') is not False:
            raise ValueError('Archive bucket is not confirmed private')

    def put_verified_bundle(self, directory, trusted_digest, budget_bytes, *, smoke=False, pilot=False, bulk=False, bulk_test=False, restore_check=None):
        """Upload immutable objects and independently read them back.

        Only a pre-authorized private bucket and externally reserved budget
        may be used. A successful receipt is not a database restore or a
        deletion authorization. No automatic retry or cleanup on failure.
        """
        if not isinstance(trusted_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', trusted_digest):
            raise ValueError('Invalid trusted manifest digest')
        if type(budget_bytes) is not int or budget_bytes <= 0:
            raise ValueError('Missing approved transfer budget')
        if (bulk_test and not bulk) or sum((smoke, pilot, bulk)) > 1 or (pilot or bulk) != (restore_check is not None):
            raise ValueError('Historical transfers require isolated restore check')
        directory = Path(directory)
        verify_bundle(directory, trusted_digest)
        files = [('rows.jsonl.gz', MAX_OBJECT_BYTES, 'application/gzip'),
                 ('manifest.json', MAX_MANIFEST_BYTES, 'application/json')]
        sizes = {name: (directory / name).stat().st_size for name, _, _ in files}
        if any(sizes[name] > limit for name, limit, _ in files):
            raise ValueError('Object exceeds upload budget; use smaller bundle')
        if 2 * sum(sizes.values()) > budget_bytes:
            raise ValueError('Upload plus authenticated read-back exceeds reserved budget')
        self.assert_private()
        namespace = 'smoke/v1/' if smoke else ('pilot/v1/' if pilot else ('bulk-test/v1/' if bulk_test else 'v1/'))
        prefix = BUCKET + '/' + namespace + trusted_digest + '/'
        for name, limit, mime in files:
            data = (directory / name).read_bytes()
            status, _ = self.call('POST', '/object/' + prefix + name, 65536,
                                  body=data, headers={'Content-Type': mime, 'x-upsert': 'false'})
            if status not in (200, 201):
                raise ValueError('Immutable archive upload failed; HTTP '+str(status)+'; no deletion authorized')
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            for name, limit, _ in files:
                status, data = self.call('GET', '/object/authenticated/' + prefix + name,
                                         sizes[name])
                if status != 200 or len(data) != sizes[name]:
                    raise ValueError('Authenticated archive read-back failed')
                (path / name).write_bytes(data)
            verify_bundle(path, trusted_digest)
            if (pilot or bulk) and restore_check(path, trusted_digest) is not True:
                raise ValueError('Isolated restore rehearsal failed')
        self.assert_private()
        # Confirm public URL does not serve these objects. This is not a
        # complete anonymous RLS policy audit, which is a separate gate.
        for name, _, _ in files:
            status, _ = self.call('GET', '/object/public/' + prefix + name, 65536,
                                  public=True, headers={'apikey': self.headers['apikey']})
            if status not in (400, 401, 403, 404):
                raise ValueError('Archive public access not denied')
            status, _ = self.call('GET', '/object/authenticated/' + prefix + name, 65536,
                                  public=True, headers={'apikey': self.headers['apikey']})
            if status not in (400, 401, 403, 404):
                raise ValueError('Anonymous authenticated-endpoint access not denied')
        return {'manifest_sha256': trusted_digest,
                'bucket': BUCKET, 'prefix': namespace + trusted_digest + '/',
                'synthetic_test': smoke,
                'authenticated_readback_verified': True,
                'public_url_denied': True,
                'object_bytes': sum(sizes.values()),
                'database_restore_verified': pilot or bulk,
                'historical_pilot': pilot,
                'reclamation_authorized': False}

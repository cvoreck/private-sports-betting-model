"""Offline archive bundle primitives. No database writes or network access.

Staging only: never publish these files in a public repository or Actions
artifact. A verified bundle is not proof of durable storage or a DB restore.
"""
import gzip
import hashlib
import json
from pathlib import Path
from decimal import Decimal

FIELDS = frozenset(('id','collected_at','source','sport','event_id','category',
                    'item_key','payload'))
MAX_ROWS = 500
MAX_BYTES = 10_000_000


def validate_limits(rows, byte_limit):
    if type(rows) is not int or not 1 <= rows <= MAX_ROWS:
        raise ValueError('Invalid row limit')
    if type(byte_limit) is not int or not 1 <= byte_limit <= MAX_BYTES:
        raise ValueError('Invalid byte limit')


def validate_row(row):
    if not isinstance(row, dict) or set(row) != FIELDS:
        raise ValueError('Unexpected archive row schema')
    if type(row['id']) is not int or row['id'] <= 0:
        raise ValueError('Invalid row ID')
    if row['source'] != 'espn' or row['category'] != 'game':
        raise ValueError('Protected category')
    if any(not isinstance(row[k], str) or not row[k]
           for k in ('collected_at','sport','event_id','item_key')):
        raise ValueError('Invalid row metadata')
    payload = row['payload']
    if not isinstance(payload, dict) or payload.get('status', {}).get('type', {}).get('completed') is not True:
        raise ValueError('Not a completed game')
    return row


def reject_constant(value):
    raise ValueError('Invalid JSON numeric constant: ' + value)


def decode_row(line):
    if not line.endswith(b'\n') or b'\n' in line[:-1]:
        raise ValueError('Expected a single JSONL row')
    return validate_row(json.loads(line, parse_float=Decimal,
                                   parse_constant=reject_constant))


def encode_row(row):
    # Production sources should supply original PostgreSQL JSON text rather
    # than a decoded dict: retain exact decimal literals and payload bytes.
    if isinstance(row, str):
        line = row.encode('utf-8')
    elif isinstance(row, bytes):
        line = row
    else:
        validate_row(row)
        line = json.dumps(row, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False, allow_nan=False).encode('utf-8')
    if not line.endswith(b'\n'):
        line += b'\n'
    decode_row(line)
    return line


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as src:
        for block in iter(lambda: src.read(65536), b''):
            digest.update(block)
    return digest.hexdigest()


def stage_bundle(rows, directory, row_limit=MAX_ROWS, byte_limit=MAX_BYTES):
    """Stage a bounded, exact-row bundle in a fresh local directory.

    Failure leaves no verified manifest. No upload or deletion takes place.
    """
    validate_limits(row_limit, byte_limit)
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    archive = directory / 'rows.jsonl.gz'
    manifest_path = directory / 'manifest.json'
    entries = []
    total = 0
    previous = 0
    with archive.open('xb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as dest:
        for row in rows:
            line = encode_row(row)
            row = decode_row(line)
            if row['id'] <= previous:
                raise ValueError('IDs must be unique and ordered')
            if len(entries) >= row_limit or total + len(line) > byte_limit:
                raise ValueError('Bundle budget exceeded')
            dest.write(line)
            entries.append({'id': row['id'], 'sha256': hashlib.sha256(line).hexdigest()})
            previous = row['id']
            total += len(line)
    if not entries:
        raise ValueError('Empty bundle is not archival proof')
    manifest = {'version': 1, 'rows': entries, 'row_count': len(entries),
                'uncompressed_bytes': total, 'compressed_bytes': archive.stat().st_size,
                'archive_sha256': sha256_file(archive)}
    with manifest_path.open('x', encoding='utf-8') as dest:
        json.dump(manifest, dest, sort_keys=True, separators=(',', ':'))
    return sha256_file(manifest_path)


def verify_bundle(directory, trusted_manifest_sha256):
    """Read back a bundle against an independently retained manifest digest.

    Return validated original rows for offline restore rehearsal only.
    No production SQL is executed.
    """
    directory = Path(directory)
    manifest_path = directory / 'manifest.json'
    archive = directory / 'rows.jsonl.gz'
    if manifest_path.stat().st_size > 200_000 or sha256_file(manifest_path) != trusted_manifest_sha256:
        raise ValueError('Manifest mismatch')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest['version'] != 1:
        raise ValueError('Unsupported manifest version')
    validate_limits(manifest['row_count'], manifest['uncompressed_bytes'])
    if len(manifest['rows']) != manifest['row_count']:
        raise ValueError('Invalid manifest row count')
    if archive.stat().st_size != manifest['compressed_bytes'] or archive.stat().st_size > MAX_BYTES + 100_000:
        raise ValueError('Archive size mismatch')
    if sha256_file(archive) != manifest['archive_sha256']:
        raise ValueError('Archive digest mismatch')
    rows = []
    total = previous = 0
    with gzip.open(archive, 'rb') as src:
        for entry in manifest['rows']:
            remaining = manifest['uncompressed_bytes'] - total
            line = src.readline(remaining + 1)
            if not line or len(line) > remaining or not line.endswith(b'\n'):
                raise ValueError('Invalid archive byte count')
            row = decode_row(line)
            if (row['id'] != entry['id']
                    or row['id'] <= previous
                    or hashlib.sha256(line).hexdigest() != entry['sha256']):
                raise ValueError('Archive row mismatch')
            rows.append(row)
            total += len(line)
            previous = row['id']
        if src.read(1) or total != manifest['uncompressed_bytes']:
            raise ValueError('Unexpected archive data')
    return rows

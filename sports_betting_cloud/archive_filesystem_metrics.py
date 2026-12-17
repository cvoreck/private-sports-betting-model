"""Read-only Supabase filesystem diagnostic; never authorizes maintenance."""
import base64
import datetime as dt
import http.client
import json
import os
import re
import ssl
import sys
from decimal import Decimal

PROJECT = 'gnouhompkhhmyufopoyf'
HOST = PROJECT + '.supabase.co'
PATH = '/customer/v1/privileged/metrics'
DATA_DIR = '/data/pgdata'
LIMIT = 2 * 1024 * 1024
KINDS = {'size_bytes', 'avail_bytes', 'readonly'}
SAMPLE = re.compile(r'^node_filesystem_(size_bytes|avail_bytes|readonly)\{(.*)\}\s+(\S+)(?:\s+(\d+))?$')
LABEL = re.compile(r'([a-zA-Z_][a-zA-Z_0-9]*)="((?:[^"\\]|\\["\\n])*)"(?:,|$)')


class Refused(Exception):
    pass


def labels(raw):
    result = {}
    pos = 0
    while pos < len(raw):
        match = LABEL.match(raw, pos)
        if not match or match[1] in result:
            raise Refused('invalid metric labels')
        result[match[1]] = json.loads('"' + match[2] + '"')
        pos = match.end()
    return result


def parse(body):
    groups = {}
    for line in body.splitlines():
        if not line.startswith(tuple('node_filesystem_' + k + '{' for k in KINDS)):
            continue
        m = SAMPLE.fullmatch(line)
        if not m:
            raise Refused('invalid filesystem sample')
        tags = labels(m[2])
        if tags.get('supabase_project_ref') != PROJECT or tags.get('service_type') != 'db':
            continue
        mount = tags.get('mountpoint', '')
        if mount not in ('/', '/data', DATA_DIR):
            continue
        if not tags.get('device') or not tags.get('fstype'):
            raise Refused('missing filesystem identity')
        identity = tuple(sorted(tags.items()))
        group = groups.setdefault(identity, {})
        if m[1] in group:
            raise Refused('duplicate metric series')
        value = Decimal(m[3])
        if not value.is_finite() or value < 0 or value > 10**15 or value != value.to_integral_value():
            raise Refused('invalid filesystem value')
        group[m[1]] = (int(value), int(m[4]) if m[4] else None)
    result = []
    for identity, values in groups.items():
        if set(values) != KINDS:
            raise Refused('incomplete filesystem sample')
        size, avail, ro = (values[k][0] for k in ('size_bytes', 'avail_bytes', 'readonly'))
        if not 0 <= avail <= size or size <= 0 or ro not in (0, 1):
            raise Refused('inconsistent filesystem values')
        result.append(dict(mountpoint=dict(identity)['mountpoint'], capacity_bytes=size,
                           available_bytes=avail, readonly=bool(ro),
                           unavailable_pct=round(100*(size-avail)/size, 3),
                           sample_timestamps_ms={k: v[1] for k,v in values.items()}))
    if not result:
        raise Refused('no matching database filesystem metrics')
    if len({x['mountpoint'] for x in result}) != len(result):
        raise Refused('ambiguous database mount identity')
    return sorted(result, key=lambda x: x['mountpoint'])


def collect(key):
    if not re.fullmatch(r'sb_secret_[A-Za-z0-9_-]{16,256}', key):
        raise Refused('dedicated secret API key missing or invalid format')
    auth = base64.b64encode(('service_role:' + key).encode('ascii')).decode('ascii')
    conn = http.client.HTTPSConnection(HOST, timeout=12, context=ssl.create_default_context())
    try:
        conn.request('GET', PATH, headers={'Authorization': 'Basic ' + auth,
                     'Accept': 'text/plain', 'Accept-Encoding': 'identity', 'Cache-Control': 'no-cache'})
        response = conn.getresponse()
        if response.status != 200:
            raise Refused('metrics HTTP status ' + str(response.status))
        if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise Refused('unexpected response encoding')
        body = response.read(LIMIT + 1)
        if len(body) > LIMIT:
            raise Refused('metrics response exceeds byte limit')
        return parse(body.decode('utf-8')), len(body)
    finally:
        conn.close()


def main():
    try:
        volumes, received = collect(os.environ.get('SEA_METRICS_SECRET_KEY', ''))
        print(json.dumps(dict(collected_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                              response_bytes=received, volumes=volumes,
                              database_volume_candidate=next((v['mountpoint'] for v in reversed(volumes)
                                  if v['mountpoint'] != '/'), None),
                              wal_and_temp_mount_verified=False, source_freshness_verified=False,
                              maintenance_authorized=False), sort_keys=True))
        return 0
    except Refused as exc:
        print('Metrics diagnostic refused: ' + str(exc), file=sys.stderr)
    except Exception:
        print('Metrics diagnostic failed (sanitized transport or parsing error)', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())

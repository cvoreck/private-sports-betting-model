"""Bounded, read-only export primitive; not wired into any workflow.

Caller must establish the private durable destination, retention budget,
shadow-ledger protections and approved exact row set before use.
"""
from archive_storage_plan import ELIGIBILITY_FROM_SQL, validate_days
from archive_bundle import validate_limits, decode_row

BATCH_SQL = """
WITH eligible AS MATERIALIZED (
 SELECT h.id, row_to_json(h)::text AS raw
""" + ELIGIBILITY_FROM_SQL + """
 AND h.id=ANY(%s::bigint[])
), totals AS (
 SELECT count(*) AS n,
        coalesce(sum(octet_length(convert_to(raw,'UTF8'))+1),0) AS bytes
 FROM eligible
)
SELECT id,raw FROM eligible CROSS JOIN totals
WHERE totals.n=%s AND totals.bytes<=%s
ORDER BY id
"""


def fetch_approved_batch(conn, approved_ids, days, byte_limit):
    """Fail closed if any requested row is ineligible or total exceeds cap.

    Use a fresh connection. This function starts a read-only transaction;
    the caller is responsible for rollback/close. No data is logged.
    """
    days = validate_days(days)
    ids = list(approved_ids)
    validate_limits(len(ids), byte_limit)
    if any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
        raise ValueError('Invalid or duplicate approved IDs')
    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
    conn.execute("SET LOCAL statement_timeout = '120s'")
    rows = conn.execute(BATCH_SQL, (days, days, ids, len(ids), byte_limit)).fetchall()
    if len(rows) != len(ids) or [r['id'] for r in rows] != sorted(ids):
        raise ValueError('Approved batch no longer eligible or exceeds byte budget')
    lines = []
    total = 0
    for row in rows:
        line = row['raw'].encode('utf-8') + b'\n'
        if decode_row(line)['id'] != row['id']:
            raise ValueError('Row identity mismatch')
        total += len(line)
        if total > byte_limit:
            raise ValueError('Export byte budget exceeded')
        lines.append(line)
    return lines

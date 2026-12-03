"""Bounded archival coordinator, not enabled in any production workflow.

No source deletion, storage overwrites, automatic retries or scheduler.
Registry writes contain only receipts and deliberately pessimistic reservations.
"""
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from archive_bundle import stage_bundle, verify_bundle, decode_row
from archive_dependency_guard import verify_shadow_boundary
from archive_storage_plan import EXPANDED_FROM_SQL, validate_days

MAX_BATCH_ROWS = 100
MAX_BATCH_SOURCE = 1_000_000
MAX_RUN_BATCHES = 5
# Worst-case allowance per batch: source reads, readbacks, bounded metadata
# responses, transfer overhead. Reservation is never refunded automatically.
BATCH_EGRESS_RESERVATION = 5_000_000
BATCH_STORAGE_RESERVATION = 1_200_000
EGRESS_TARGET = 4_000_000_000
STORAGE_TARGET = 800_000_000
REGISTRY_LOCK = 73194027
BULK_TEST_IDS = (1171,1172,1446,1447,1553,1554,2056,2057,2551,2678,4167,4323)
PILOT_IDS = frozenset((3749,4795))
BULK_SQL = """
WITH eligible AS MATERIALIZED (
 SELECT h.id,row_to_json(h)::text AS raw
""" + EXPANDED_FROM_SQL + """
 AND h.id=ANY(%s::bigint[])
), totals AS (
 SELECT count(*) AS n,coalesce(sum(octet_length(convert_to(raw,'UTF8'))+1),0) AS bytes
 FROM eligible
)
SELECT id,raw FROM eligible CROSS JOIN totals
WHERE totals.n=%s AND totals.bytes<=%s ORDER BY id
"""
# The exact same PostgreSQL serialization, timezone and terminal newline
# as the source export, hashed inside PostgreSQL. No payload returned.
SOURCE_CHECK_SQL = """
SELECT h.id,encode(sha256(convert_to(row_to_json(h)::text || chr(10),'UTF8')),'hex') AS digest
""" + EXPANDED_FROM_SQL + """
 AND h.id=ANY(%s::bigint[]) ORDER BY h.id
"""
PLAN_SQL = """
SELECT h.id, h.sport,pg_column_size(h.payload) AS payload_bytes
""" + EXPANDED_FROM_SQL + """
 AND h.id > %s AND h.id NOT IN (3749,4795) AND NOT EXISTS (
   SELECT 1 FROM sea_archive_internal.receipt_rows r WHERE r.row_id=h.id
 ) ORDER BY h.id LIMIT %s
"""


def check_ids(ids):
    ids = list(ids)
    if not 1 <= len(ids) <= MAX_BATCH_ROWS or any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("Invalid approved batch")
    return sorted(ids)


def validate_usage(usage, now):
    """Require a fresh externally measured account-wide quota snapshot."""
    if set(usage) != {"asof", "period_end", "egress_bytes", "storage_bytes"}:
        raise ValueError("Incomplete account-wide usage snapshot")
    if now.tzinfo is None:
        raise ValueError("UTC-aware time required")
    asof, end = usage["asof"], usage["period_end"]
    if any(not isinstance(x, datetime) or x.tzinfo is None for x in (asof, end)):
        raise ValueError("Missing quota timestamps")
    if not now-timedelta(hours=24) <= asof <= now < end:
        raise ValueError("Stale or expired quota snapshot")
    for name in ("egress_bytes", "storage_bytes"):
        if type(usage[name]) is not int or usage[name] < 0:
            raise ValueError("Invalid account-wide usage value")


def budget_check(usage, prior_egress, prior_storage, batches, now):
    validate_usage(usage, now)
    if type(batches) is not int or not 1 <= batches <= MAX_RUN_BATCHES:
        raise ValueError("Run batch limit exceeded")
    if any(type(x) is not int or x < 0 for x in (prior_egress, prior_storage)):
        raise ValueError("Invalid reservation totals")
    egress = batches * BATCH_EGRESS_RESERVATION
    storage = batches * BATCH_STORAGE_RESERVATION
    if usage["egress_bytes"] + prior_egress + egress > EGRESS_TARGET:
        raise ValueError("Egress target would be exceeded")
    if usage["storage_bytes"] + prior_storage + storage > STORAGE_TARGET:
        raise ValueError("Storage target would be exceeded")
    return egress, storage


def reserve_run(registry, usage, batches, *, now=None):
    """Fresh registry connection; serialize concurrent reservation transactions.
    Count all reservations in the same cycle, even failed/orphaned runs.
    Count all historical storage reservations, even if already in usage:
    conservative double-counting until a separately approved reconciliation.
    """
    now = now or datetime.now(timezone.utc)
    validate_usage(usage, now)
    run_id = uuid.uuid4()
    with registry.transaction():
        registry.execute("SELECT pg_advisory_xact_lock(%s)", (REGISTRY_LOCK,))
        prior = registry.execute("""
          SELECT coalesce(sum(reserved_egress) FILTER (WHERE period_end > %s),0)::bigint AS egress,
                 coalesce(sum(reserved_storage),0)::bigint AS storage
          FROM sea_archive_internal.reservations
          """, (now,)).fetchone()
        egress, storage = budget_check(usage, prior["egress"], prior["storage"], batches, now)
        registry.execute("""
          INSERT INTO sea_archive_internal.reservations
          (run_id,usage_asof,period_end,reserved_egress,reserved_storage)
          VALUES (%s,%s,%s,%s,%s)
          """, (run_id, usage["asof"], usage["period_end"], egress, storage))
    return run_id


def plan_ids(conn, days, after_id=0, limit=MAX_BATCH_ROWS):
    """Read-only metadata proposal, never automatic approval."""
    validate_days(days)
    if type(after_id) is not int or after_id < 0 or type(limit) is not int or not 1 <= limit <= MAX_BATCH_ROWS:
        raise ValueError("Invalid planning bounds")
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    conn.execute("SET LOCAL statement_timeout = '120s'")
    try:
        return [dict(row) for row in conn.execute(PLAN_SQL,(days,days,after_id,limit)).fetchall()]
    finally:
        conn.rollback()


def read_batch(conn, ids, days, *, byte_limit=MAX_BATCH_SOURCE):
    ids = check_ids(ids)
    validate_days(days)
    if type(byte_limit) is not int or not 1<=byte_limit<=MAX_BATCH_SOURCE:
        raise ValueError('Invalid source byte cap')
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '120s'")
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        rows = conn.execute(BULK_SQL,(days,days,ids,len(ids),byte_limit)).fetchall()
        if [r["id"] for r in rows] != ids:
            raise ValueError("Batch no longer eligible or too large")
        lines = [r["raw"].encode("utf-8")+b"\n" for r in rows]
        if sum(map(len,lines)) > byte_limit or [decode_row(x)["id"] for x in lines] != ids:
            raise ValueError("Source identity or byte cap mismatch")
        return lines
    finally:
        conn.rollback()


def revalidate_source(conn, entries, days):
    ids = check_ids([row["id"] for row in entries])
    expected = {row["id"]:row["sha256"] for row in entries}
    if any(not re.fullmatch(r"[0-9a-f]{64}", v) for v in expected.values()):
        raise ValueError("Invalid manifest row hash")
    validate_days(days)
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '120s'")
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        actual = conn.execute(SOURCE_CHECK_SQL,(days,days,ids)).fetchall()
        if [r["id"] for r in actual] != ids or {r["id"]:r["digest"] for r in actual} != expected:
            raise ValueError("Source no longer matches verified archive")
        return True
    finally:
        conn.rollback()


def store_receipt(registry, run_id, receipt, directory, days, source, *, test_only=False):
    """Commit metadata only after storage readback, restore, and source recheck."""
    digest = receipt["manifest_sha256"]
    if (receipt.get("historical_pilot") is not False or receipt.get("synthetic_test") is not False
            or receipt.get("authenticated_readback_verified") is not True
            or receipt.get("database_restore_verified") is not True
            or receipt.get("public_url_denied") is not True
            or receipt.get("prefix") != ("bulk-test/v1/" if test_only else "v1/") + digest + "/"):
        raise ValueError("Not a verified bulk archive receipt")
    verify_bundle(directory,digest)
    manifest = json.loads((Path(directory)/"manifest.json").read_text())
    entries = manifest["rows"]
    actual_bytes = sum((Path(directory)/name).stat().st_size for name in ("manifest.json","rows.jsonl.gz"))
    if receipt["object_bytes"] != actual_bytes or actual_bytes > BATCH_STORAGE_RESERVATION:
        raise ValueError("Receipt byte mismatch")
    check_ids([row["id"] for row in entries])
    revalidate_source(source,entries,days)
    with registry.transaction():
        registry.execute("SELECT pg_advisory_xact_lock(%s)", (REGISTRY_LOCK,))
        reserved = registry.execute("""SELECT reserved_storage FROM sea_archive_internal.reservations WHERE run_id=%s""",(run_id,)).fetchone()
        used = registry.execute("""SELECT count(*) AS batches,coalesce(sum(object_bytes),0)::bigint AS bytes FROM sea_archive_internal.receipts WHERE run_id=%s""",(run_id,)).fetchone()
        if not reserved or used["batches"] >= reserved["reserved_storage"] // BATCH_STORAGE_RESERVATION or used["bytes"] + actual_bytes > reserved["reserved_storage"]:
            raise ValueError("Receipt exceeds reserved run allowance")
        registry.execute("""
          INSERT INTO sea_archive_internal.receipts
          (manifest_sha256,run_id,object_bytes,object_prefix,row_count,restore_verified,source_revalidated)
          VALUES (%s,%s,%s,%s,%s,true,true)
          """,(digest,run_id,receipt["object_bytes"],receipt["prefix"],len(entries)))
        for row in entries:
            registry.execute("""
              INSERT INTO sea_archive_internal.receipt_rows (row_id,manifest_sha256,row_sha256)
              VALUES (%s,%s,%s)
              """,(row["id"],digest,row["sha256"]))
    return digest


def run_bounded_bulk(source, registry, storage, approved_batches, days, directory, ledger, usage, *, test_only=False):
    """Explicit batches only; never invoked by current workflows.
    Connections must be fresh and distinct, registry autocommit=True;
    session-level lock prevents concurrent archive coordinators.
    """
    from archive_recovery_pilot import restore_local
    if test_only is not True:
        raise ValueError("Production bulk activation is disabled; only the reviewed test is permitted")
    validate_days(days)
    verify_shadow_boundary(ledger)
    batches = [check_ids(batch) for batch in approved_batches]
    flattened = [i for batch in batches for i in batch]
    if not 1 <= len(batches) <= MAX_RUN_BATCHES or len(set(flattened)) != len(flattened):
        raise ValueError("Invalid batch count or duplicate across batches")
    if PILOT_IDS.intersection(flattened):
        raise ValueError("Pilot records already archived separately")
    if test_only and (len(batches) != 1 or tuple(batches[0]) != BULK_TEST_IDS):
        raise ValueError("Only the twelve approved bulk test rows are allowed")
    if source is registry or getattr(registry,"autocommit",False) is not True:
        raise ValueError("Require separate autocommit registry connection")
    # PostgreSQL transaction-mode pooling cannot preserve a session advisory lock.
    host = registry.info.host
    port = str(registry.info.port)
    if port != "5432" or not (host.startswith("db.") and host.endswith(".supabase.co") or host.endswith(".pooler.supabase.com")):
        raise ValueError("Registry requires verified direct or session-pooler connection on port 5432")
    # Session lock is held for the entire transfer, including reservation.
    if not registry.execute("SELECT pg_try_advisory_lock(%s) AS acquired",(REGISTRY_LOCK,)).fetchone()["acquired"]:
        raise ValueError("Archive coordinator already active")
    try:
        if test_only and registry.execute("SELECT 1 FROM sea_archive_internal.reservations LIMIT 1").fetchone():
            raise ValueError("One-shot bulk test already attempted; review registry before retry")
        run_id = reserve_run(registry,usage,len(batches))
        receipts = []
        for index, ids in enumerate(batches):
            validate_usage(usage,datetime.now(timezone.utc))
            if registry.execute("SELECT 1 FROM sea_archive_internal.receipt_rows WHERE row_id=ANY(%s::bigint[]) LIMIT 1",(ids,)).fetchone():
                raise ValueError("Already registered row; do not duplicate archive")
            storage.assert_private()
            lines = read_batch(source,ids,days)
            path = Path(directory)/("batch-"+str(index))
            digest = stage_bundle(lines,path,row_limit=MAX_BATCH_ROWS,byte_limit=MAX_BATCH_SOURCE)
            object_bytes = sum((path/name).stat().st_size for name in ("rows.jsonl.gz","manifest.json"))
            if object_bytes > BATCH_STORAGE_RESERVATION:
                raise ValueError("Reserved storage limit exceeded")
            receipt = storage.put_verified_bundle(path,digest,BATCH_EGRESS_RESERVATION,
                                                 bulk=True,bulk_test=test_only,restore_check=restore_local)
            receipts.append(store_receipt(registry,run_id,receipt,path,days,source,test_only=test_only))
        return {"verified_receipts":receipts,"source_deleted_rows":0,"reclamation_authorized":False}
    finally:
        registry.execute("SELECT pg_advisory_unlock(%s)",(REGISTRY_LOCK,))

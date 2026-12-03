"""Staged transaction guard. No DELETE SQL and no production invocation.

A future removal must repeat these checks inside its own locked transaction,
not reuse a previously returned report. Lock rehearsal always rolls back.
"""
import re
from archive_bulk_safety import SOURCE_CHECK_SQL, check_ids, REGISTRY_LOCK
from archive_storage_plan import validate_days
from archive_dependency_guard import verify_shadow_boundary

RECEIPT_SQL = """
SELECT rr.row_id AS id,rr.row_sha256 AS digest,r.manifest_sha256,r.object_prefix,
 r.restore_verified,r.source_revalidated,r.row_count
FROM sea_archive_internal.receipt_rows rr JOIN sea_archive_internal.receipts r
 USING(manifest_sha256) WHERE rr.row_id=ANY(%s::bigint[]) ORDER BY rr.row_id
"""


def locked_checks(conn,entries,manifest_digest,days,ledger):
    """Caller owns transaction; locks are held until commit/rollback.
    Entries must come from fresh authenticated storage readback and restore.
    No destructive statement is present in this module.
    """
    ids=check_ids([r["id"] for r in entries])
    validate_days(days)
    verify_shadow_boundary(ledger)
    if not re.fullmatch(r"[0-9a-f]{64}",manifest_digest):
        raise ValueError("Invalid manifest digest")
    expected={r["id"]:r["sha256"] for r in entries}
    if any(not re.fullmatch(r"[0-9a-f]{64}",v) for v in expected.values()):
        raise ValueError("Invalid row digest")
    conn.execute("SET LOCAL lock_timeout='2s'")
    conn.execute("SET LOCAL statement_timeout='15s'")
    conn.execute("SET LOCAL TIME ZONE 'UTC'")
    conn.execute("SET LOCAL search_path=public,pg_catalog")
    if not conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired",(REGISTRY_LOCK,)).fetchone()["acquired"]:
        raise ValueError("Archive coordinator busy")
    # Exclude concurrent raw and compact writers, including boxscore changes.
    # This is not run against live production until a maintenance window is approved.
    conn.execute("LOCK TABLE public.historical_snapshots, public.canonical_completed_games IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    conn.execute("LOCK TABLE sea_archive_internal.receipts, sea_archive_internal.receipt_rows IN SHARE MODE NOWAIT")
    receipts=conn.execute(RECEIPT_SQL,(ids,)).fetchall()
    if [r["id"] for r in receipts]!=ids or any(
        r["manifest_sha256"]!=manifest_digest or r["object_prefix"]!="v1/"+manifest_digest+"/"
        or r["row_count"]!=len(ids) or r["restore_verified"] is not True or r["source_revalidated"] is not True
        or r["digest"]!=expected[r["id"]] for r in receipts):
        raise ValueError("Registry proof mismatch or test-only archive")
    actual=conn.execute(SOURCE_CHECK_SQL,(days,days,ids)).fetchall()
    if [r["id"] for r in actual]!=ids or {r["id"]:r["digest"] for r in actual}!=expected:
        raise ValueError("Locked source changed or eligibility no longer holds")
    return {"checked_rows":len(ids),"locked_source_matches":True,
            "reclamation_authorized":False,"deleted_rows":0}


def rehearse_and_rollback(conn,entries,digest,days,ledger):
    """For isolated local PostgreSQL only; never called by production workflows."""
    if conn.info.host!="127.0.0.1" or str(conn.info.port)!="55432" or conn.info.dbname!="archive_rehearsal":
        raise ValueError("Lock rehearsal restricted to disposable local database")
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        return locked_checks(conn,entries,digest,days,ledger)
    finally:
        conn.rollback()

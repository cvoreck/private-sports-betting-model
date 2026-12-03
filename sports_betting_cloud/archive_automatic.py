"""Staged automatic batch selection and execution, local rehearsal only.

Future scheduled workflow must acquire fresh usage, a deployment allowlist and
separate activation approval. No production scheduling or deletion here.
"""
from datetime import datetime,timezone
from pathlib import Path
from archive_scale import (require_local,coordinator,page,run_reviewed_batches,
                           resume_prepared,PENDING_SQL,MAX_RUN_BATCHES)
from archive_bulk_safety import validate_usage
from archive_storage_plan import TRIGGER_BYTES, TARGET_BYTES
from archive_dependency_guard import verify_shadow_boundary


def select_batches(report, database_bytes):
    if type(database_bytes) is not int or database_bytes<0:
        raise ValueError("Invalid database measurement")
    if database_bytes<TRIGGER_BYTES:
        return []
    if report["oversized_ids"]:
        raise ValueError("Oversized candidates require review")
    return report["batches"][:MAX_RUN_BATCHES]


def automatic_cycle(source,registry,storage,directory,ledger,usage,restore):
    """Local-only rehearsal of a bounded automatic cycle.
    No auto-retry, stale usage, destructive maintenance or production entrypoint.
    """
    require_local(source)
    require_local(registry)
    verify_shadow_boundary(ledger)
    validate_usage(usage,datetime.now(timezone.utc))
    with coordinator(registry):
        pending=registry.execute(PENDING_SQL).fetchone()
        if pending:
            if pending["state"]!="prepared":
                raise ValueError("Unresolved reservation requires review")
            receipt=resume_prepared(source,registry,storage,90,Path(directory)/"resumed",
                                    ledger,usage,restore)
            return {"verified_receipts":[receipt],"resumed":True,"source_deleted_rows":0}
        try:
            source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            size=source.execute("SELECT pg_database_size(current_database()) AS bytes").fetchone()["bytes"]
        finally:
            source.rollback()
        if size<TRIGGER_BYTES:
            return {"verified_receipts":[],"reason":"below_trigger","source_deleted_rows":0}
        batches=select_batches(page(source,90),size)
        if not batches:
            return {"verified_receipts":[],"reason":"no_candidates","source_deleted_rows":0}
        receipts=run_reviewed_batches(source,registry,storage,batches,90,directory,ledger,usage,restore)
        return {"verified_receipts":receipts,"target_bytes":TARGET_BYTES,
                "source_deleted_rows":0,"reclamation_authorized":False}

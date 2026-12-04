"""Per-receipt removal transaction. First approval exhausted; fixed bulk scope explicitly approved."""
import json
import re
import os
from datetime import datetime,timezone
from pathlib import Path
from archive_locked_preflight import locked_checks
from archive_final_verify import recover_one
from archive_rollout_limits import check_connection
from archive_scale import require_local
from archive_dependency_guard import verify_shadow_boundary
from archive_removal_scope import Tranche, REMAINING_DIGEST, MAX_WAL, wal_delta

REMOVAL_ENABLED=True
BULK_REMOVAL_ENABLED=True
FIRST_RECEIPT='003d5654b9ecfd8ad8af0d0ff039f78ac43e723402ce32d7b51110bec5f0aea7'
FIRST_ROWS=53

def require_live_approval(digest,ids,deadline,authorization=None):
    if authorization is not None:
        if (REMOVAL_ENABLED is not True or BULK_REMOVAL_ENABLED is not True or not isinstance(authorization,Tranche)
            or os.environ.get('SEA_FIRST_REMOVAL_REHEARSED')!='true'
            or os.environ.get('GITHUB_EVENT_NAME')!='workflow_dispatch'
            or os.environ.get('GITHUB_REF')!='refs/heads/phase3/archive-safety-plan-20261202'
            or os.environ.get('APPROVED_PLAN_SHA256')!=REMAINING_DIGEST):
            raise RuntimeError('Remaining removal is disabled or not explicitly authorized')
        return authorization.authorize(digest,ids,deadline)
    if (REMOVAL_ENABLED is not True or os.environ.get('SEA_FIRST_REMOVAL_REHEARSED')!='true'
        or os.environ.get('GITHUB_EVENT_NAME')!='workflow_dispatch'
        or os.environ.get('GITHUB_REF')!='refs/heads/phase3/archive-safety-plan-20261202'
        or digest!=FIRST_RECEIPT or len(ids)!=FIRST_ROWS or deadline is None
        or datetime.now(timezone.utc)>=deadline):
        raise RuntimeError('Exact first removal authorization or fresh measurement absent')

MAX_ROWS=100

class LockedWalBoundary(RuntimeError):
    """A verified WAL threshold crossing before any DELETE; transaction rolls back."""

def check_locked_budget(writer,ids,approved_size,wal_start):
    current_size=writer.execute("""SELECT coalesce(sum(pg_column_size(payload)),0)::bigint AS n
        FROM public.historical_snapshots WHERE id=ANY(%s::bigint[])""",(ids,)).fetchone()["n"]
    if current_size!=approved_size:
        raise ValueError("Locked payload size changed")
    if wal_delta(writer,wal_start)>=MAX_WAL:
        raise LockedWalBoundary("Locked WAL threshold reached before deletion")


def validate_receipt_scope(receipt):
    digest=receipt["manifest_sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}",digest) or receipt["object_prefix"]!="v1/"+digest+"/":
        raise ValueError("Test, pilot or invalid receipt is outside removal scope")
    ids=[r["id"] for r in receipt["entries"]]
    if not 1<=len(ids)<=MAX_ROWS or ids!=sorted(set(ids)) or len(ids)!=receipt["row_count"]:
        raise ValueError("Incomplete or oversized receipt")
    return ids

def remove_one(source,writer,storage,receipt,path,ledger,approval_ref,approved_digest,*,deadline=None,authorization=None):
    """Future transaction design: read back, restore, lock, recheck, remove, log.
    No runtime flag or workflow mode may bypass the source-code gate.
    """
    if REMOVAL_ENABLED is not True:
        raise RuntimeError("Production removal disabled; separate approval and deployment required")
    if not approval_ref or len(approval_ref)>200 or approved_digest!=receipt["manifest_sha256"]:
        raise ValueError("Explicit batch authorization required")
    ids=validate_receipt_scope(receipt)
    require_live_approval(approved_digest,ids,deadline,authorization)
    check_connection(source)
    check_connection(writer,registry=True)
    if source is writer or writer.autocommit is not True:
        raise ValueError("Require separate source and dedicated writer session")
    verify_shadow_boundary(ledger)
    storage.assert_private()
    if recover_one(storage,source,receipt,Path(path),receipt["entries"])!=len(ids):
        raise ValueError("Incomplete independent recovery")
    entries=json.loads((Path(path)/"manifest.json").read_text())["rows"]
    storage.assert_private()
    return _remove_verified(writer,entries,ledger,approval_ref,approved_digest,ids,live=True,deadline=deadline,authorization=authorization)


def _remove_verified(writer,entries,ledger,approval_ref,approved_digest,ids,*,live=False,deadline=None,authorization=None):
    # A second gate on the actual destructive transaction. Local-only rehearsal
    # cannot target a remote DSN, even if directly invoked.
    if live:
        if REMOVAL_ENABLED is not True:
            raise RuntimeError('Production removal disabled')
        require_live_approval(approved_digest,ids,deadline,authorization)
        check_connection(writer,registry=True)
    else:
        require_local(writer)
        if authorization is not None:
            raise ValueError('Local rehearsal cannot consume a live authorization')
    if writer.autocommit is not True:
        raise ValueError('Dedicated autocommit writer required')
    if ids!=[r['id'] for r in entries] or not 1<=len(ids)<=MAX_ROWS or ids!=sorted(set(ids)):
        raise ValueError('Invalid exact removal scope')
    with writer.transaction():
        writer.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        checked=locked_checks(writer,entries,approved_digest,90,ledger)
        writer.execute("LOCK TABLE sea_archive_internal.campaign, sea_archive_internal.batch_journal IN SHARE MODE NOWAIT")
        state=writer.execute("""SELECT enabled,(SELECT count(*) FROM sea_archive_internal.batch_journal
                WHERE state<>'verified') AS pending FROM sea_archive_internal.campaign""").fetchall()
        if len(state)!=1 or state[0]["enabled"] or state[0]["pending"]!=0:
            raise ValueError("Archive execution active or incomplete")
        if checked["checked_rows"]!=len(ids):
            raise ValueError("Locked check scope mismatch")
        if writer.execute("SELECT 1 FROM sea_archive_internal.removal_log WHERE manifest_sha256=%s",
                          (approved_digest,)).fetchone():
            raise ValueError("Removal already recorded")
        if live:
            approved_size=require_live_approval(approved_digest,ids,deadline,authorization)
            if authorization is not None:
                check_locked_budget(writer,ids,approved_size,authorization.wal_start)
                require_live_approval(approved_digest,ids,deadline,authorization)
        removed=writer.execute("DELETE FROM public.historical_snapshots WHERE id=ANY(%s::bigint[]) RETURNING id",
                               (ids,)).fetchall()
        if sorted(r["id"] for r in removed)!=ids:
            raise ValueError("Removal set differs; transaction must roll back")
        writer.execute("""INSERT INTO sea_archive_internal.removal_log
              (manifest_sha256,removed_rows,approval_ref) VALUES (%s,%s,%s)""",
              (approved_digest,len(ids),approval_ref))
    return {"removed_rows":len(ids),"manifest_sha256":approved_digest}

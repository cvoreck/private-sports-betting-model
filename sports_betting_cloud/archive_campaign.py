"""Full historical campaign: persistent approved plan, quota snapshot and bounded cycles.
No source deletion. Live execution stays disabled until a separate activation review.
"""
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime,timezone,timedelta
from pathlib import Path
from time import monotonic

from archive_scale import (PLAN_SQL,pack,allowance,start,prepare,finalize,readback,
                           reserve,require_local,PENDING_SQL,REGISTRY_LOCK)
from archive_bulk_safety import validate_usage,check_ids,PILOT_IDS,EGRESS_TARGET,STORAGE_TARGET
from archive_dependency_guard import verify_shadow_boundary
from archive_rollout_limits import PROJECT,check_connection
from archive_storage_plan import TRIGGER_BYTES

CAMPAIGN="phase3-history-v1"
MAX_CANDIDATES=40_000
MAX_BATCHES=20
MAX_RUN_RAW=20_000_000
MAX_RUN_SECONDS=20*60
LIVE_ENABLED=False


def normalize(batches):
    result=[]
    seen=set()
    for batch in batches:
        ids=check_ids(batch["ids"])
        if ids!=list(batch["ids"]) or seen.intersection(ids) or PILOT_IDS.intersection(ids):
            raise ValueError("Duplicate, unsorted or pilot IDs")
        raw=batch["raw_bytes"]
        allowance(raw)
        result.append({"ids":ids,"raw_bytes":raw})
        seen.update(ids)
    if not 1<=len(result)<=2000 or len(seen)>MAX_CANDIDATES or sum(b["raw_bytes"] for b in result)>1_000_000_000:
        raise ValueError("Campaign plan exceeds bounds")
    return result


def fingerprint(batches):
    canonical=json.dumps(normalize(batches),separators=(",",":"),sort_keys=True).encode()
    return hashlib.sha256(canonical).hexdigest()


def summary(batches):
    batches=normalize(batches)
    budgets=[allowance(b["raw_bytes"]) for b in batches]
    return {"plan_sha256":fingerprint(batches),"rows":sum(len(b["ids"]) for b in batches),
            "batches":len(batches),"raw_bytes":sum(b["raw_bytes"] for b in batches),
            "reserved_egress_bytes":sum(b[0] for b in budgets),
            "reserved_storage_bytes":sum(b[1] for b in budgets),
            "minimum_runs_at_twenty_batches":(len(batches)+MAX_BATCHES-1)//MAX_BATCHES}


def build_plan(source):
    """Return only exact row IDs and serialized sizes; no raw data leaves PostgreSQL."""
    try:
        source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        source.execute("SET LOCAL statement_timeout='180s'")
        source.execute("SET LOCAL TIME ZONE 'UTC'")
        rows=[dict(r) for r in source.execute(PLAN_SQL,(90,90,0,MAX_CANDIDATES+1)).fetchall()]
        if len(rows)>MAX_CANDIDATES:
            raise ValueError("Candidate limit exceeded")
        batches,oversized=pack(rows)
        if oversized:
            raise ValueError("Oversized candidates need review")
        return normalize(batches)
    finally:
        source.rollback()


def require_target(conn,live,*,registry=False):
    if live:
        if LIVE_ENABLED is not True:
            raise RuntimeError("General production archival is disabled pending approval")
        check_connection(conn,registry=registry)
    else:
        require_local(conn)


@contextmanager
def lock(registry,*,live=False):
    require_target(registry,live,registry=True)
    if registry.autocommit is not True:
        raise ValueError("Require session-mode registry")
    if not registry.execute("SELECT pg_try_advisory_lock(%s) AS acquired",(REGISTRY_LOCK,)).fetchone()["acquired"]:
        raise ValueError("Coordinator busy")
    try:
        yield
    finally:
        registry.execute("SELECT pg_advisory_unlock(%s)",(REGISTRY_LOCK,))


def persist_plan(registry,batches,approved_digest,expires,*,live=False):
    """Persist a reviewed exact plan, disabled. Never replace an existing campaign."""
    stats=summary(batches)
    if stats["plan_sha256"]!=approved_digest or expires.tzinfo is None or expires<=datetime.now(timezone.utc):
        raise ValueError("Plan digest or expiry not approved")
    with lock(registry,live=live),registry.transaction():
        registry.execute("""INSERT INTO sea_archive_internal.campaign
          (id,plan_sha256,approved_rows,approved_batches,approved_raw_bytes,expires_at)
          VALUES (%s,%s,%s,%s,%s,%s)""",
          (CAMPAIGN,approved_digest,stats["rows"],stats["batches"],stats["raw_bytes"],expires))
        for ordinal,batch in enumerate(normalize(batches),1):
            registry.execute("""INSERT INTO sea_archive_internal.campaign_plan
              (campaign_id,ordinal,approved_ids,raw_bytes) VALUES (%s,%s,%s,%s)""",
              (CAMPAIGN,ordinal,batch["ids"],batch["raw_bytes"]))
    return stats


def refresh_usage(registry,usage,*,live=False):
    """Refresh a manually verified org snapshot once; subsequent cycles reuse it.
    No fake measurement refresh, no automatic activation, no limit changes.
    """
    validate_usage(usage,datetime.now(timezone.utc))
    if usage["egress_bytes"]>EGRESS_TARGET or usage["storage_bytes"]>STORAGE_TARGET:
        raise ValueError("Usage exceeds target")
    with lock(registry,live=live),registry.transaction():
        row=registry.execute("""SELECT usage_asof,period_end,egress_bytes,storage_bytes
           FROM sea_archive_internal.campaign WHERE id=%s FOR UPDATE""",(CAMPAIGN,)).fetchone()
        if not row:
            raise ValueError("Campaign absent")
        if row["usage_asof"] is not None:
            if usage["asof"]<=row["usage_asof"] or usage["period_end"]<row["period_end"]:
                raise ValueError("Old or regressing usage snapshot")
            if usage["period_end"]==row["period_end"] and usage["egress_bytes"]<row["egress_bytes"]:
                raise ValueError("Egress cannot decrease in same billing period")
        registry.execute("""UPDATE sea_archive_internal.campaign
           SET usage_asof=%s,period_end=%s,egress_bytes=%s,storage_bytes=%s WHERE id=%s""",
           (usage["asof"],usage["period_end"],usage["egress_bytes"],usage["storage_bytes"],CAMPAIGN))


def current_usage(registry):
    row=registry.execute("SELECT * FROM sea_archive_internal.campaign WHERE id=%s",(CAMPAIGN,)).fetchone()
    if not row or row["enabled"] is not True or datetime.now(timezone.utc)>=row["expires_at"]:
        raise ValueError("Campaign not enabled or expired")
    usage={k:row[k] for k in ("period_end","egress_bytes","storage_bytes")}
    usage["asof"]=row["usage_asof"]
    validate_usage(usage,datetime.now(timezone.utc))
    return usage,row


def campaign_state(registry):
    usage,row=current_usage(registry)
    plan=registry.execute("""SELECT p.*,j.state,j.manifest_sha256,j.object_bytes,j.manifest_bytes,j.gzip_bytes
        FROM sea_archive_internal.campaign_plan p LEFT JOIN sea_archive_internal.batch_journal j USING(run_id)
        WHERE p.campaign_id=%s ORDER BY p.ordinal""",(CAMPAIGN,)).fetchall()
    batches=[{"ids":p["approved_ids"],"raw_bytes":p["raw_bytes"]} for p in plan]
    stats=summary(batches)
    if (stats["plan_sha256"]!=row["plan_sha256"] or stats["rows"]!=row["approved_rows"]
        or stats["batches"]!=row["approved_batches"] or stats["raw_bytes"]!=row["approved_raw_bytes"]
        or [p["ordinal"] for p in plan]!=list(range(1,len(plan)+1))):
        raise ValueError("Approved plan integrity mismatch")
    return usage,plan


def recover_empty_checkpoint(source,registry,storage,p,path,usage,restore):
    """Explicit resumed dispatch only: reconstruct exact prepared bytes, never overwrite.
    Caller holds coordinator lock. Existing storage reservation remains charged.
    A fresh full egress allowance covers the additional source export and transfer.
    """
    from archive_bulk_safety import read_batch, MAX_BATCH_ROWS
    from archive_bundle import stage_bundle
    if p["state"]!="prepared":
        raise ValueError("Checkpoint not prepared")
    digest=p["manifest_sha256"]
    prefix="v1/"+digest+"/"
    def object_count():
        return registry.execute("""SELECT count(*) AS n FROM storage.objects
            WHERE bucket_id='sea-history-archive' AND name LIKE %s""",(prefix+"%",)).fetchone()["n"]
    if object_count()!=0:
        raise ValueError("Checkpoint is not empty; no reconstruction allowed")
    original=registry.execute("""SELECT usage_asof,period_end,reserved_storage
        FROM sea_archive_internal.reservations WHERE run_id=%s""",(p["run_id"],)).fetchone()
    if not original or original["usage_asof"]!=usage["asof"] or original["period_end"]!=usage["period_end"] or original["reserved_storage"]<p["object_bytes"]:
        raise ValueError("Original reservation no longer matches approved snapshot")
    with registry.transaction():
        reserve(registry,usage,allowance(p["raw_bytes"])[0],1,datetime.now(timezone.utc))
    lines=read_batch(source,p["approved_ids"],90,byte_limit=p["raw_bytes"])
    if sum(map(len,lines))!=p["raw_bytes"]:
        raise ValueError("Source byte count changed")
    rebuilt=stage_bundle(lines,path,row_limit=MAX_BATCH_ROWS,byte_limit=p["raw_bytes"])
    if (rebuilt!=digest or (path/"manifest.json").stat().st_size!=p["manifest_bytes"]
        or (path/"rows.jsonl.gz").stat().st_size!=p["gzip_bytes"]):
        raise ValueError("Rebuilt checkpoint differs from original")
    if object_count()!=0:
        raise ValueError("Checkpoint objects appeared during reconstruction")
    current_usage(registry)
    receipt=storage.put_verified_bundle(path,digest,allowance(p["raw_bytes"])[0],bulk=True,restore_check=restore)
    if not all(receipt.get(k) is True for k in ("authenticated_readback_verified","database_restore_verified","public_url_denied")) or receipt["prefix"]!=prefix or receipt["object_bytes"]!=p["object_bytes"]:
        raise ValueError("Incomplete reconstructed transfer proof")
    return finalize(source,registry,p,path,90)


def run_cycle(source,registry,storage,directory,ledger,restore,*,live=False,deadline=None,allow_empty_recovery=False):
    """One bounded cycle. Durable receipts are the cursor. No automatic retry."""
    require_target(source,live)
    if live and storage.base!="https://"+PROJECT+".supabase.co/storage/v1":
        raise ValueError("Unexpected storage host")
    verify_shadow_boundary(ledger)
    result=[]
    started=monotonic()
    with lock(registry,live=live):
        usage,plan=campaign_state(registry)
        if deadline is not None and monotonic()>=deadline:
            return {'verified_receipts':[],'reason':'time_boundary','source_deleted_rows':0,'reclamation_authorized':False}
        if live:
            # Project bytes are only a lower bound for organization usage.
            live_check=registry.execute("""SELECT current_setting('default_transaction_read_only') AS ro,
              (SELECT coalesce(sum((metadata->>'size')::bigint),0) FROM storage.objects) AS object_bytes,
              (SELECT coalesce(sum(reserved_storage),0) FROM sea_archive_internal.reservations) AS reserved""").fetchone()
            if live_check["ro"]!="off" or live_check["object_bytes"]>STORAGE_TARGET or live_check["object_bytes"]>usage["storage_bytes"]+live_check["reserved"]:
                raise ValueError("Project storage or database write availability disagrees with approved envelope")
        pending=registry.execute(PENDING_SQL).fetchone()
        if pending:
            matches=[p for p in plan if p["run_id"]==pending["run_id"]]
            if len(matches)!=1 or pending["state"]!="prepared":
                raise ValueError("Unresolved reservation or foreign checkpoint")
            p=matches[0]
            path=Path(directory)/"resumed"
            if live and allow_empty_recovery:
                count=registry.execute("""SELECT count(*) AS n FROM storage.objects
                    WHERE bucket_id='sea-history-archive' AND name LIKE %s""",
                    ("v1/"+p["manifest_sha256"]+"/%",)).fetchone()["n"]
                if count==0:
                    result.append(recover_empty_checkpoint(source,registry,storage,p,path,usage,restore))
                    return {"verified_receipts":result,"resumed":True,"source_deleted_rows":0,"reclamation_authorized":False}
                if count!=2:
                    raise ValueError("Partial checkpoint requires explicit review")
            with registry.transaction():
                reserve(registry,usage,p["object_bytes"]+500_000,1,datetime.now(timezone.utc))
            readback(storage,p,path,restore)
            result.append(finalize(source,registry,p,path,90))
            # A recovered checkpoint is a complete cycle; new uploads start next run.
            return {"verified_receipts":result,"resumed":True,"source_deleted_rows":0,"reclamation_authorized":False}
        remaining=[]
        verified=registry.execute("""SELECT r.run_id,r.manifest_sha256,array_agg(rr.row_id ORDER BY rr.row_id) AS ids
            FROM sea_archive_internal.receipts r JOIN sea_archive_internal.receipt_rows rr USING(manifest_sha256)
            JOIN sea_archive_internal.campaign_plan p ON p.run_id=r.run_id
            WHERE p.campaign_id=%s AND r.restore_verified AND r.source_revalidated
            GROUP BY r.run_id,r.manifest_sha256""",(CAMPAIGN,)).fetchall()
        proofs={(r["run_id"],r["manifest_sha256"]):r["ids"] for r in verified}
        for p in plan:
            if p["run_id"] is None:
                remaining.append(p)
            elif p["state"]!="verified":
                raise ValueError("Unexpected journal state")
            else:
                # A verified journal must have a matching receipt and exact row list.
                if proofs.get((p["run_id"],p["manifest_sha256"]))!=p["approved_ids"]:
                    raise ValueError("Verified checkpoint mismatch")
        raw_total=0
        for p in remaining:
            if len(result)>=MAX_BATCHES or raw_total+p["raw_bytes"]>MAX_RUN_RAW or monotonic()-started>=MAX_RUN_SECONDS or (deadline is not None and monotonic()>=deadline):
                break
            usage,_=current_usage(registry)
            batch={"ids":p["approved_ids"],"raw_bytes":p["raw_bytes"]}
            with registry.transaction():
                run_id=start(registry,batch,usage,datetime.now(timezone.utc))
                linked=registry.execute("""UPDATE sea_archive_internal.campaign_plan SET run_id=%s
                  WHERE campaign_id=%s AND ordinal=%s AND run_id IS NULL RETURNING ordinal""",
                  (run_id,CAMPAIGN,p["ordinal"])).fetchone()
                if not linked:
                    raise ValueError("Campaign link changed")
            path=Path(directory)/("batch-"+str(p["ordinal"]))
            digest=prepare(source,registry,run_id,batch,90,path)
            journal=registry.execute("SELECT * FROM sea_archive_internal.batch_journal WHERE run_id=%s",(run_id,)).fetchone()
            usage,_=current_usage(registry)
            receipt=storage.put_verified_bundle(path,digest,allowance(batch["raw_bytes"])[0],
                                                bulk=True,restore_check=restore)
            if not all(receipt.get(k) is True for k in ("authenticated_readback_verified","database_restore_verified","public_url_denied")) or receipt["prefix"]!="v1/"+digest+"/" or receipt["object_bytes"]!=journal["object_bytes"]:
                raise ValueError("Incomplete transfer proof")
            result.append(finalize(source,registry,journal,path,90))
            raw_total+=p["raw_bytes"]
        return {"verified_receipts":result,"remaining_batches":len(remaining)-len(result),
                "raw_bytes_processed":raw_total,"source_deleted_rows":0,"reclamation_authorized":False}


def main():
    """Future production entrypoint. Explicit hard gate until reviewed activation."""
    if LIVE_ENABLED is not True:
        raise SystemExit("General production campaign disabled pending approval")
    import psycopg
    from psycopg.rows import dict_row
    from archive_bulk_test import connection_options,parse_usage
    from archive_authenticated_transfer import login_archive_identity
    from archive_recovery_pilot import restore_local
    try:
        if os.environ["SEA_ARCHIVE_PROJECT_REF"]!=PROJECT:
            raise ValueError("Unexpected project")
        ledger=json.loads(Path(os.environ["PILOT_LEDGER"]).read_text())
        verify_shadow_boundary(ledger)
        source_opts,registry_opts=connection_options(os.environ["DATABASE_URL"],PROJECT)
        with psycopg.connect(**source_opts,row_factory=dict_row,prepare_threshold=None) as source, psycopg.connect(
            **registry_opts,row_factory=dict_row,autocommit=True,prepare_threshold=None) as registry:
            registry.execute("SET statement_timeout='30s'")
            registry.execute("SET lock_timeout='3s'")
            if os.environ.get("CAMPAIGN_PREPARE")=="true":
                expires=datetime.fromisoformat(os.environ["CAMPAIGN_EXPIRES_AT"].replace("Z","+00:00"))
                plan=build_plan(source)
                report=persist_plan(registry,plan,os.environ["APPROVED_PLAN_SHA256"],expires,live=True)
                print(json.dumps(dict(report,campaign_enabled=False),sort_keys=True))
                return
            if os.environ.get("USAGE_CONFIRMED")=="true":
                refresh_usage(registry,parse_usage(os.environ,datetime.now(timezone.utc)),live=True)
            campaign_state(registry)
            storage=login_archive_identity(*(os.environ[n] for n in (
                "SEA_ARCHIVE_PROJECT_REF","SEA_ARCHIVE_PUBLIC_KEY","SEA_ARCHIVE_EMAIL",
                "SEA_ARCHIVE_PASSWORD","SEA_ARCHIVE_USER_ID")))
            with tempfile.TemporaryDirectory() as tmp:
                result=run_cycle(source,registry,storage,tmp,ledger,restore_local,live=True)
            print(json.dumps(result,sort_keys=True))
    except Exception:
        raise SystemExit("Campaign stopped; inspect journal before retry. No source deletion attempted.") from None

if __name__=="__main__":
    main()

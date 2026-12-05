"""One explicitly approved bounded removal tranche; exact scope and live gates required."""
import json
import os
import tempfile
from datetime import datetime,timezone,timedelta
from pathlib import Path
from time import monotonic
import archive_removal as removal
from archive_removal_scope import (REMAINING_DIGEST,REMAINING_ROWS,FIRST_DIGEST,MAX_RECEIPTS,
    MAX_PAYLOAD,MAX_WAL,READ_ALLOWANCE,MAX_SECONDS,make_tranche,fixed_scope,wal_delta)
from archive_removal_execute import (receipt_plan,reconcile,verify_deployed_guards,
    verify_no_competing_runs,check_measurement,FIRST_ROWS,EXPECTED_ROWS)
from archive_final_verify import snapshot
from archive_bulk_test import parse_usage,connection_options
from archive_bulk_safety import EGRESS_TARGET
from archive_authenticated_transfer import login_archive_identity
from archive_campaign_execute import current_ledger
from archive_rollout_limits import PROJECT

def payload_inventory(writer):
    rows=writer.execute("""SELECT r.manifest_sha256,count(h.id) AS present,
      sum(pg_column_size(h.payload))::bigint AS n
      FROM sea_archive_internal.receipts r JOIN sea_archive_internal.receipt_rows rr USING(manifest_sha256)
      JOIN public.historical_snapshots h ON h.id=rr.row_id
      LEFT JOIN sea_archive_internal.removal_log l USING(manifest_sha256)
      WHERE r.object_prefix='v1/'||r.manifest_sha256||'/' AND l.manifest_sha256 IS NULL
      GROUP BY r.manifest_sha256""").fetchall()
    return {r["manifest_sha256"]:r["n"] for r in rows}

def pending_scope(writer,scope):
    fixed_scope(scope)
    pending,removed=reconcile(writer,scope)
    first=writer.execute("""SELECT removed_rows FROM sea_archive_internal.removal_log
          WHERE manifest_sha256=%s""",(FIRST_DIGEST,)).fetchone()
    if not first or first["removed_rows"]!=FIRST_ROWS or removed<FIRST_ROWS or any(
        r["manifest_sha256"]==FIRST_DIGEST for r in pending):
        raise ValueError("First approved removal not reconciled")
    return pending,removed

def quota(writer,usage):
    prior=writer.execute("""SELECT coalesce(sum(reserved_egress),0)::bigint AS n
       FROM sea_archive_internal.reservations WHERE period_end>now()""").fetchone()["n"]
    if usage["egress_bytes"]+prior+READ_ALLOWANCE>EGRESS_TARGET:
        raise ValueError("Resource envelope changed")

def main():
    if removal.BULK_REMOVAL_ENABLED is not True:
        raise SystemExit("Remaining removal disabled; separate explicit approval required")
    if (os.environ.get("APPROVED_PLAN_SHA256")!=REMAINING_DIGEST
        or os.environ.get("GITHUB_EVENT_NAME")!="workflow_dispatch"
        or os.environ.get("GITHUB_REF")!="refs/heads/phase3/archive-safety-plan-20261202"
        or os.environ.get("SEA_ARCHIVE_PROJECT_REF")!=PROJECT
        or os.environ.get("SEA_FIRST_REMOVAL_REHEARSED")!="true"):
        raise SystemExit("Exact remaining scope and successful rehearsal required")
    stage="usage measurement"
    try:
        import psycopg
        from psycopg.rows import dict_row
        now=datetime.now(timezone.utc)
        usage=parse_usage(os.environ,now)
        disk=float(os.environ["DISK_CONFIRMED_PCT"])
        check_measurement(usage,disk,now)
        stage="deployed guards, workflow and ledger verification"
        head=verify_deployed_guards()
        verify_no_competing_runs()
        ledger=current_ledger()
        stage="database connection"
        source_opts,writer_opts=connection_options(os.environ["DATABASE_URL"],PROJECT)
        with psycopg.connect(**source_opts,row_factory=dict_row,prepare_threshold=None) as source, psycopg.connect(
            **writer_opts,row_factory=dict_row,autocommit=True,prepare_threshold=None) as writer:
            writer.execute("SET statement_timeout='30s'")
            writer.execute("SET lock_timeout='2s'")
            stage="fixed scope and durable removal reconciliation"
            scope=receipt_plan(snapshot(source,usage,audit_allowance=READ_ALLOWANCE))
            pending,removed=pending_scope(writer,scope)
            if not pending:
                print(json.dumps(dict(removed_rows=removed,remaining_rows=0,maintenance_executed=False)))
                return
            stage="payload inventory and fresh disk checkpoint"
            sizes=payload_inventory(writer)
            check_measurement(usage,disk,datetime.now(timezone.utc))
            quota(writer,usage)
            wal_start=writer.execute("SELECT pg_current_wal_insert_lsn()::text AS lsn").fetchone()["lsn"]
            deadline=min(usage["asof"]+timedelta(minutes=30),usage["period_end"],
                         datetime.now(timezone.utc)+timedelta(seconds=MAX_SECONDS))
            selected,authorization,planned_payload=make_tranche(scope,pending,sizes,deadline,wal_start)
            if not selected:
                raise ValueError("No complete receipt within bounds")
            print(json.dumps(dict(selected_receipts=len(selected),selected_rows=sum(r["row_count"] for r in selected),
                selected_payload_bytes=planned_payload,already_removed_rows=removed)),flush=True)
            stage="archive authentication"
            storage=login_archive_identity(*(os.environ[n] for n in ("SEA_ARCHIVE_PROJECT_REF","SEA_ARCHIVE_PUBLIC_KEY",
               "SEA_ARCHIVE_EMAIL","SEA_ARCHIVE_PASSWORD","SEA_ARCHIVE_USER_ID")))
            remaining=READ_ALLOWANCE
            transport=storage.transport
            def metered(method,url,headers,body,limit):
                nonlocal remaining
                if method!="GET" or body is not None or limit>remaining:
                    raise ValueError("Removal readback budget exceeded")
                status,data=transport(method,url,headers,body,limit)
                remaining-=len(data)
                return status,data
            storage.transport=metered
            payload=done=completed=0
            reason="tranche_complete"
            for i,r in enumerate(selected):
                stage="deadline and WAL checkpoint"
                if datetime.now(timezone.utc)>=deadline-timedelta(seconds=20):
                    reason="time_boundary"
                    break
                if wal_delta(writer,wal_start)>=MAX_WAL:
                    reason="wal_boundary"
                    break
                stage="current guards and shadow ledger"
                if i%10==0:
                    if verify_deployed_guards()!=head:
                        raise ValueError("Default branch changed during removal")
                    ledger=current_ledger()
                stage="competing workflow and resource checks"
                verify_no_competing_runs()
                check_measurement(usage,disk,datetime.now(timezone.utc))
                quota(writer,usage)
                size=sizes[r["manifest_sha256"]]
                stage="independent recovery and locked removal"
                try:
                    with tempfile.TemporaryDirectory() as tmp:
                        result=removal.remove_one(source,writer,storage,r,Path(tmp)/"bundle",ledger,
                            "workflow:"+os.environ["GITHUB_RUN_ID"],r["manifest_sha256"],
                            deadline=deadline,authorization=authorization)
                except removal.LockedWalBoundary:
                    # Only the specific pre-DELETE WAL guard may be treated as a normal stop.
                    # The transaction has rolled back; reconcile the durable ledger below.
                    reason="wal_boundary_under_lock"
                    print("WAL threshold reached under transaction lock; receipt not removed",flush=True)
                    break
                if result["removed_rows"]!=r["row_count"]:
                    raise ValueError("Unexpected committed removal count")
                payload+=size
                done+=result["removed_rows"]
                completed+=1
                if completed%10==0:
                    print(json.dumps(dict(removed_this_run=done,completed_receipts=completed,
                        payload_bytes_removed=payload,wal_generated_bytes=wal_delta(writer,wal_start))),flush=True)
            stage="post-tranche reconciliation"
            pending,total=pending_scope(writer,scope)
            if total!=removed+done or sum(r["row_count"] for r in pending)!=EXPECTED_ROWS-total:
                raise ValueError("Removal progress inconsistent")
            print(json.dumps(dict(removed_this_run=done,removed_rows=total,remaining_rows=EXPECTED_ROWS-total,
                completed_receipts=completed,payload_bytes_removed=payload,wal_generated_bytes=wal_delta(writer,wal_start),
                storage_response_bytes=READ_ALLOWANCE-remaining,reason=reason,maintenance_executed=False,
                next_disk_checkpoint_required=bool(pending)),sort_keys=True),flush=True)
    except Exception as exc:
        kind=type(exc).__name__
        safe=kind if kind in ("ValueError","RuntimeError","KeyError","HTTPError","URLError","TimeoutError",
           "CalledProcessError","TimeoutExpired","OperationalError","InsufficientPrivilege","LockNotAvailable",
           "QueryCanceled","UndefinedTable","UndefinedColumn","CheckViolation","UniqueViolation","TypeError") else "OtherError"
        # Allowlist literal diagnostic messages only; never print arbitrary exceptions.
        known={
            "Locked payload size changed", "Archive coordinator busy",
            "Registry proof mismatch or test-only archive",
            "Locked source changed or eligibility no longer holds",
            "Stored archive unavailable", "Anonymous access not denied",
            "Cannot verify archive bucket", "Archive bucket is not confirmed private",
            "Manifest disagrees with independent registry", "Independent restore failed",
            "Incomplete independent recovery", "Removal readback budget exceeded",
            "Archive execution active or incomplete", "Removal already recorded",
            "Invalid bulk tranche authorization", "Receipt outside approved tranche",
            "Invalid WAL growth measurement",
        }
        detail=": "+str(exc) if str(exc) in known else ""
        raise SystemExit("Bulk removal stopped at "+stage+" ["+safe+"]"+detail+"; reconcile ledger before retry. No maintenance attempted.") from None
if __name__=="__main__":
    main()

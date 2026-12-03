"""Explicit approval-gated bounded production removal; no maintenance or uploads.
Only the explicitly approved first receipt may be removed.
"""
import hashlib
import json
import os
import subprocess
import tempfile
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from datetime import datetime,timezone,timedelta
from pathlib import Path
from time import monotonic

import archive_removal as removal
from archive_final_verify import snapshot
from archive_bulk_test import parse_usage,connection_options
from archive_bulk_safety import EGRESS_TARGET,validate_usage
from archive_authenticated_transfer import login_archive_identity
from archive_campaign_execute import current_ledger
from archive_rollout_limits import PROJECT

APPROVED_DIGEST="16b58a1c62c885c970cc63f0a352651ad145f3d740b3ae81add1aec6d2b4653f"
EXPECTED_ROWS=35847
EXPECTED_RECEIPTS=655
FIRST_RECEIPT=removal.FIRST_RECEIPT
FIRST_ROWS=removal.FIRST_ROWS
MAX_TRANCHE_PAYLOAD=318_553
READ_ALLOWANCE=10_000_000
MAX_SECONDS=20*60
GUARDS={
 "archive_dependency_guard.py":"3308e35300a27bc1266e7d6cf849b304d7f3f383",
 "prediction_engine.py":"5017334ed44170667123f96135344537622813af",
 "weekly_trainer.py":"7577f8c28dc8c6930e14a4f1ad73454dd701effb",
 "compact_history.py":"5786606227da0915f283818bb3690c0a2f76fbf3",
 "historical_backfill.py":"e92ab5b16859f2dcc64eeae263366897eba8bbc7",
}

def verify_deployed_guards():
    subprocess.run(["git","fetch","--no-tags","--depth=1","origin","refs/heads/main"],
                   check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=60)
    head=subprocess.check_output(["git","rev-parse","FETCH_HEAD"],text=True).strip()
    for name,expected in GUARDS.items():
        actual=subprocess.check_output(["git","rev-parse",head+":sports_betting_cloud/"+name],text=True).strip()
        if actual!=expected:
            raise ValueError("Production guard revision not approved")
    return head

def verify_no_competing_runs():
    """Fail closed if another repository workflow is active or status is incomplete."""
    own=int(os.environ["GITHUB_RUN_ID"])
    token=os.environ["SEA_ACTIONS_READ_TOKEN"]
    base="https://api.github.com/repos/cvoreck/private-sports-betting-model/actions/runs"
    for status in ("in_progress","queued","waiting","pending","requested"):
        req=Request(base+"?status="+status+"&per_page=100",
                    headers={"Authorization":"Bearer "+token,"Accept":"application/vnd.github+json",
                             "X-GitHub-Api-Version":"2022-11-28"})
        try:
            with urlopen(req,timeout=10) as response:
                body=response.read(2_000_001)
        except HTTPError as exc:
            print(f"Workflow status check: {status}, HTTP {exc.code}",flush=True)
            raise
        print("Workflow status endpoint reached: "+status,flush=True)
        if len(body)>2_000_000:
            raise ValueError("Workflow status response too large")
        data=json.loads(body)
        runs=data["workflow_runs"]
        if data["total_count"]!=len(runs):
            print("Workflow status count mismatch: "+status,flush=True)
            raise ValueError("Incomplete workflow status")
        if any(r["id"]!=own for r in runs):
            print("Competing workflow detected: "+status,flush=True)
            raise ValueError("Competing workflow")
    return True

def receipt_plan(receipts):
    scope=sorted((r for r in receipts if r["object_prefix"].startswith("v1/")),
                 key=lambda r:r["manifest_sha256"])
    serialized="\n".join(r["manifest_sha256"]+":"+str(r["row_count"]) for r in scope)
    if len(scope)!=EXPECTED_RECEIPTS or sum(r["row_count"] for r in scope)!=EXPECTED_ROWS or hashlib.sha256(serialized.encode()).hexdigest()!=APPROVED_DIGEST:
        raise ValueError("Exact removal plan changed")
    for r in scope:
        removal.validate_receipt_scope(r)
    return scope

def first_only(scope,pending,removed):
    """A first-receipt approval can never escalate to subsequent receipts on rerun."""
    if not scope or scope[0]["manifest_sha256"]!=FIRST_RECEIPT or scope[0]["row_count"]!=FIRST_ROWS:
        raise ValueError("First approved receipt changed")
    if removed==FIRST_ROWS and all(r["manifest_sha256"]!=FIRST_RECEIPT for r in pending):
        return []
    if removed!=0 or not pending or pending[0]!=scope[0]:
        raise ValueError("Unexpected first-removal state")
    return [pending[0]]

def check_measurement(usage,disk_percent,now):
    validate_usage(usage,now)
    if not 0<disk_percent<=50 or now-usage["asof"]>timedelta(minutes=30):
        raise ValueError("Require fresh dashboard usage/disk at or below 50 percent")

def reconcile(conn,scope):
    """Every completed receipt must be fully absent; every unlogged receipt intact."""
    protected=conn.execute("""SELECT (SELECT count(*) FROM public.historical_snapshots WHERE id IN (3749,4795)) AS pilot,
      (SELECT count(*) FROM sea_archive_internal.receipt_rows rr JOIN sea_archive_internal.receipts r USING(manifest_sha256)
       JOIN public.historical_snapshots h ON h.id=rr.row_id WHERE r.object_prefix LIKE 'bulk-test/v1/%') AS bulk""").fetchone()
    if protected != {'pilot':2,'bulk':12}:
        raise ValueError('Protected pilot or test original missing')
    rows=conn.execute("""SELECT r.manifest_sha256,r.row_count,count(rr.row_id) AS registered,
       count(h.id) AS present,l.removed_rows
       FROM sea_archive_internal.receipts r JOIN sea_archive_internal.receipt_rows rr USING(manifest_sha256)
       LEFT JOIN public.historical_snapshots h ON h.id=rr.row_id
       LEFT JOIN sea_archive_internal.removal_log l USING(manifest_sha256)
       WHERE r.object_prefix='v1/'||r.manifest_sha256||'/'
       GROUP BY r.manifest_sha256,r.row_count,l.removed_rows""").fetchall()
    by_digest={r["manifest_sha256"]:r for r in rows}
    if len(by_digest)!=len(scope):
        raise ValueError("Registry reconciliation failed")
    removed=0
    pending=[]
    for r in scope:
        state=by_digest[r["manifest_sha256"]]
        if state["registered"]!=r["row_count"]:
            raise ValueError("Receipt row count changed")
        if state["removed_rows"] is None and state["present"]==r["row_count"]:
            pending.append(r)
        elif state["removed_rows"]==r["row_count"] and state["present"]==0:
            removed+=r["row_count"]
        else:
            raise ValueError("Partial, unlogged or recreated removal; stop")
    return pending,removed

def main():
    if removal.REMOVAL_ENABLED is not True:
        raise SystemExit("Production removal disabled; separate explicit approval required")
    if (os.environ.get("APPROVED_PLAN_SHA256")!=APPROVED_DIGEST
        or os.environ.get("GITHUB_EVENT_NAME")!="workflow_dispatch"
        or os.environ.get("GITHUB_REF")!="refs/heads/phase3/archive-safety-plan-20261202"
        or os.environ.get("SEA_ARCHIVE_PROJECT_REF")!=PROJECT
        or os.environ.get("SEA_FIRST_REMOVAL_REHEARSED")!="true"):
        raise SystemExit("Exact explicit removal scope and workflow context required")
    stage="preflight"
    try:
        import psycopg
        from psycopg.rows import dict_row
        stage="usage measurement"
        now=datetime.now(timezone.utc)
        usage=parse_usage(os.environ,now)
        disk=float(os.environ["DISK_CONFIRMED_PCT"])
        check_measurement(usage,disk,now)
        stage="deployed guard verification"
        head=verify_deployed_guards()
        print("Deployed guard hashes verified",flush=True)
        stage="competing workflow verification"
        verify_no_competing_runs()
        stage="shadow ledger verification"
        ledger=current_ledger()
        stage="database connection"
        source_opts,writer_opts=connection_options(os.environ["DATABASE_URL"],PROJECT)
        with psycopg.connect(**source_opts,row_factory=dict_row,prepare_threshold=None) as source, psycopg.connect(
            **writer_opts,row_factory=dict_row,autocommit=True,prepare_threshold=None) as writer:
            writer.execute("SET statement_timeout='30s'")
            writer.execute("SET lock_timeout='2s'")
            stage="removal ledger verification"
            if writer.execute("SELECT to_regclass('sea_archive_internal.removal_log') IS NULL AS missing").fetchone()["missing"]:
                raise ValueError("Approved removal ledger migration absent")
            stage="receipt snapshot and quota verification"
            scope=receipt_plan(snapshot(source,usage,audit_allowance=READ_ALLOWANCE))
            stage="source and removal ledger reconciliation"
            pending,removed=reconcile(writer,scope)
            stage="first receipt scope verification"
            selected=first_only(scope,pending,removed)
            if not selected:
                print(json.dumps(dict(removed_rows=removed,remaining_rows=EXPECTED_ROWS-removed,first_receipt_already_removed=True,maintenance_executed=False)))
                return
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
            start=monotonic()
            payload=0
            done=0
            stage="bounded removal"
            for i,r in enumerate(selected):
                if monotonic()-start>=MAX_SECONDS or datetime.now(timezone.utc)-usage["asof"]>timedelta(minutes=30):
                    break
                stage="final deployed guard and ledger verification"
                if i%10==0:
                    if verify_deployed_guards()!=head:
                        raise ValueError("Default branch changed during removal")
                    ledger=current_ledger()
                stage="final competing workflow and measurement verification"
                verify_no_competing_runs()
                check_measurement(usage,disk,datetime.now(timezone.utc))
                stage="final quota and payload verification"
                prior=writer.execute("""SELECT coalesce(sum(reserved_egress),0)::bigint AS n
                   FROM sea_archive_internal.reservations WHERE period_end>now()""").fetchone()["n"]
                if usage["egress_bytes"]+prior+READ_ALLOWANCE>EGRESS_TARGET:
                    raise ValueError("Resource envelope changed")
                ids=removal.validate_receipt_scope(r)
                size=writer.execute("""SELECT coalesce(sum(pg_column_size(payload)),0)::bigint AS n
                    FROM public.historical_snapshots WHERE id=ANY(%s::bigint[])""",(ids,)).fetchone()["n"]
                if size!=MAX_TRANCHE_PAYLOAD:
                    raise ValueError("First receipt payload bytes changed")
                stage="independent recovery and locked removal"
                with tempfile.TemporaryDirectory() as tmp:
                    result=removal.remove_one(source,writer,storage,r,Path(tmp)/"bundle",ledger,
                        "workflow:"+os.environ["GITHUB_RUN_ID"],r["manifest_sha256"],
                        deadline=min(usage["asof"]+timedelta(minutes=30),usage["period_end"]))
                payload+=size
                done+=result["removed_rows"]
            stage="post-removal reconciliation"
            pending,total=reconcile(writer,scope)
            if done!=FIRST_ROWS or total!=FIRST_ROWS:
                raise ValueError("First receipt did not complete")
            print(json.dumps(dict(removed_this_run=done,removed_rows=total,
                remaining_rows=sum(r["row_count"] for r in pending),payload_bytes_removed=payload,
                storage_response_bytes=READ_ALLOWANCE-remaining,maintenance_executed=False,
                next_disk_checkpoint_required=True),sort_keys=True))
    except Exception as exc:
        # Never print exception text, connection strings, tokens, payloads or SQL.
        kind=type(exc).__name__
        safe_kind=kind if kind in ("ValueError","RuntimeError","KeyError","HTTPError","URLError","TimeoutError","CalledProcessError","TimeoutExpired","OperationalError","ProgrammingError","InsufficientPrivilege","LockNotAvailable","QueryCanceled","UndefinedTable","UndefinedColumn","CheckViolation","UniqueViolation","SyntaxError","TypeError") else "OtherError"
        raise SystemExit("Removal stopped at "+stage+" ["+safe_kind+"]; inspect ledger before further action. No maintenance attempted.") from None

if __name__=="__main__":
    main()

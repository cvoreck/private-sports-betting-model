"""One approved two-batch rollout; durable verified rows are skipped on resume."""
import json
import os
import tempfile
from datetime import datetime,timezone
from pathlib import Path
from archive_rollout_limits import PROJECT, APPROVED, check_scope, check_window
from archive_bulk_test import parse_usage, connection_options
from archive_authenticated_transfer import login_archive_identity
from archive_recovery_pilot import restore_local
from archive_dependency_guard import verify_shadow_boundary
from archive_scale import coordinator, run_reviewed_batches, resume_prepared


def rollout(source,registry,storage,directory,ledger,usage,restore=restore_local):
    verify_shadow_boundary(ledger)
    check_window(datetime.now(timezone.utc))
    expected=[{"ids":list(ids),"raw_bytes":size} for ids,size in APPROVED]
    result=[]
    with coordinator(registry,live=True):
        rows=registry.execute("SELECT * FROM sea_archive_internal.batch_journal ORDER BY created_at").fetchall()
        seen=set()
        for row in rows:
            batch={"ids":row["approved_ids"],"raw_bytes":row["raw_bytes"]}
            check_scope(batch)
            key=tuple(batch["ids"])
            if key in seen:
                raise ValueError("Duplicate journal scope")
            seen.add(key)
            if row["state"]=="verified":
                saved=registry.execute("""SELECT rr.row_id FROM sea_archive_internal.receipt_rows rr
                  JOIN sea_archive_internal.receipts r USING(manifest_sha256)
                  WHERE r.run_id=%s AND r.manifest_sha256=%s AND r.restore_verified
                    AND r.source_revalidated ORDER BY rr.row_id""",(row["run_id"],row["manifest_sha256"])).fetchall()
                if [r["row_id"] for r in saved]!=list(key):
                    raise ValueError("Verified checkpoint receipt mismatch")
                result.append(row["manifest_sha256"])
            elif row["state"]=="prepared":
                result.append(resume_prepared(source,registry,storage,90,Path(directory)/"resumed",
                                              ledger,usage,restore,live=True))
            else:
                raise ValueError("Reserved-only checkpoint requires review")
        remaining=[batch for batch in expected if tuple(batch["ids"]) not in seen]
        if remaining:
            result.extend(run_reviewed_batches(source,registry,storage,remaining,90,directory,
                                               ledger,usage,restore,live=True))
    if len(result)!=2 or len(set(result))!=2:
        raise ValueError("Rollout proof incomplete")
    return {"verified_receipts":result,"approved_rows":60,"approved_batches":2,
            "source_deleted_rows":0,"odds_api_calls":0,"reclamation_authorized":False}


def main():
    try:
        import psycopg
        from psycopg.rows import dict_row
        usage=parse_usage(os.environ,datetime.now(timezone.utc))
        check_window(datetime.now(timezone.utc))
        if os.environ["SEA_ARCHIVE_PROJECT_REF"]!=PROJECT:
            raise ValueError("Unexpected project")
        ledger=json.loads(Path(os.environ["PILOT_LEDGER"]).read_text())
        verify_shadow_boundary(ledger)
        source_opts,registry_opts=connection_options(os.environ["DATABASE_URL"],PROJECT)
        storage=login_archive_identity(*(os.environ[n] for n in (
            "SEA_ARCHIVE_PROJECT_REF","SEA_ARCHIVE_PUBLIC_KEY","SEA_ARCHIVE_EMAIL",
            "SEA_ARCHIVE_PASSWORD","SEA_ARCHIVE_USER_ID")))
        with tempfile.TemporaryDirectory() as tmp, psycopg.connect(
                **source_opts,row_factory=dict_row,prepare_threshold=None) as source, psycopg.connect(
                **registry_opts,row_factory=dict_row,autocommit=True,prepare_threshold=None) as registry:
            registry.execute("SET statement_timeout='15s'")
            registry.execute("SET lock_timeout='3s'")
            result=rollout(source,registry,storage,tmp,ledger,usage)
        print(json.dumps(result,sort_keys=True))
    except Exception:
        raise SystemExit("Scoped rollout blocked or failed; inspect journal before retry. No deletion attempted.") from None

if __name__=="__main__":
    main()

"""One-shot test, one approved batch, explicit usage snapshot; never deletes history."""
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from archive_authenticated_transfer import login_archive_identity
from archive_bulk_safety import BULK_TEST_IDS, budget_check, run_bounded_bulk
from archive_dependency_guard import verify_shadow_boundary

def parse_usage(values, now):
    if values.get("USAGE_CONFIRMED") != "true":
        raise ValueError("Dashboard usage not confirmed")
    usage = {"asof":datetime.fromisoformat(values["USAGE_ASOF"].replace("Z","+00:00")),
             "period_end":datetime.fromisoformat(values["USAGE_PERIOD_END"].replace("Z","+00:00")),
             "egress_bytes":int(values["USAGE_EGRESS_BYTES"]),
             "storage_bytes":int(values["USAGE_STORAGE_BYTES"])}
    budget_check(usage,0,0,1,now)
    return usage

def connection_options(dsn, project):
    from psycopg.conninfo import conninfo_to_dict
    opts=conninfo_to_dict(dsn)
    host=opts.get("host","")
    user=opts.get("user","")
    port=str(opts.get("port","5432"))
    if (opts.get("hostaddr") or opts.get("service") or opts.get("dbname","postgres")!="postgres"
            or not project or not user or not opts.get("password")):
        raise ValueError("Unverified database target")
    if host==f"db.{project}.supabase.co" and port=="5432":
        pass
    elif host.endswith(".pooler.supabase.com") and user.endswith("."+project) and port in ("5432","6543"):
        pass
    else:
        raise ValueError("Unexpected database target")
    if opts.get("sslmode") not in ("require","verify-ca","verify-full"):
        opts["sslmode"]="require"
    opts["connect_timeout"]=20
    registry=dict(opts,port="5432")
    return opts,registry

def main():
    try:
        import psycopg
        from psycopg.rows import dict_row
        usage=parse_usage(os.environ,datetime.now(timezone.utc))
        ledger=json.loads(Path(os.environ["PILOT_LEDGER"]).read_text())
        verify_shadow_boundary(ledger)
        project=os.environ["SEA_ARCHIVE_PROJECT_REF"]
        source_opts,registry_opts=connection_options(os.environ["DATABASE_URL"],project)
        storage=login_archive_identity(*(os.environ[n] for n in (
            "SEA_ARCHIVE_PROJECT_REF","SEA_ARCHIVE_PUBLIC_KEY","SEA_ARCHIVE_EMAIL",
            "SEA_ARCHIVE_PASSWORD","SEA_ARCHIVE_USER_ID")))
        with tempfile.TemporaryDirectory() as tmp, psycopg.connect(
                **source_opts, row_factory=dict_row, prepare_threshold=None) as source, psycopg.connect(
                **registry_opts, row_factory=dict_row, autocommit=True, prepare_threshold=None) as registry:
            registry.execute("SET statement_timeout = '15s'")
            registry.execute("SET lock_timeout = '3s'")
            result=run_bounded_bulk(source,registry,storage,[BULK_TEST_IDS],90,tmp,ledger,usage,test_only=True)
        result["test_only"]=True
        result["approved_row_count"]=len(BULK_TEST_IDS)
        result["odds_api_calls"]=0
        print(json.dumps(result,sort_keys=True))
    except Exception:
        raise SystemExit("Bulk test blocked or failed; inspect reservations before any retry. No source deletion attempted.") from None

if __name__=="__main__":
    main()

"""Read-only independent recovery of every historical archive. No production writes.
Requires fresh account usage; only aggregate results leave this runner.
"""
import json
import os
import re
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from archive_authenticated_transfer import login_archive_identity
from archive_bulk_test import parse_usage, connection_options
from archive_bulk_safety import revalidate_source, EGRESS_TARGET, validate_usage
from archive_bundle import verify_bundle
from archive_recovery_pilot import restore_local
from archive_dependency_guard import verify_shadow_boundary
from archive_rollout_limits import PROJECT
from archive_safety_validation import RECEIPT_PATH

AUDIT_ALLOWANCE=250_000_000
MAX_OBJECT_TOTAL=60_000_000
EXPECTED_RECEIPTS=656
EXPECTED_ROWS=35859
EXPECTED_PRODUCTION_ROWS=35847
EXPECTED_DIGEST="4c22ed1f62ba2616f24f82af64bba711baeadedc054a3e6c1d0ff8e0c17952ec"

def snapshot(conn,usage,*,audit_allowance=AUDIT_ALLOWANCE):
    if type(audit_allowance) is not int or not 0<audit_allowance<=AUDIT_ALLOWANCE:
        raise ValueError('Invalid audit allowance')
    validate_usage(usage,datetime.now(timezone.utc))
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout='120s'")
        state=conn.execute("""SELECT enabled,plan_sha256,approved_rows,approved_batches,
            (SELECT count(*) FROM sea_archive_internal.campaign_plan p JOIN sea_archive_internal.batch_journal j USING(run_id)
              WHERE p.campaign_id=c.id AND j.state='verified') AS verified
            FROM sea_archive_internal.campaign c""").fetchall()
        if len(state)!=1 or state[0]!=dict(enabled=False,plan_sha256=EXPECTED_DIGEST,
            approved_rows=35787,approved_batches=653,verified=653):
            raise ValueError("Completed approved campaign not confirmed")
        prior=conn.execute("""SELECT coalesce(sum(reserved_egress),0)::bigint AS n
            FROM sea_archive_internal.reservations WHERE period_end>now()""").fetchone()["n"]
        if usage["egress_bytes"]+prior+audit_allowance>EGRESS_TARGET:
            raise ValueError("Independent audit would exceed conservative egress target")
        rows=conn.execute("""SELECT r.manifest_sha256,r.object_prefix,r.row_count,r.object_bytes,
            r.restore_verified,r.source_revalidated,
            (SELECT jsonb_agg(jsonb_build_object('id',rr.row_id,'sha256',rr.row_sha256) ORDER BY rr.row_id)
              FROM sea_archive_internal.receipt_rows rr WHERE rr.manifest_sha256=r.manifest_sha256) AS entries,
            (SELECT jsonb_object_agg(split_part(o.name,'/',array_length(string_to_array(o.name,'/'),1)),(o.metadata->>'size')::bigint)
              FROM storage.objects o WHERE o.bucket_id='sea-history-archive'
                AND o.name IN (r.object_prefix||'manifest.json',r.object_prefix||'rows.jsonl.gz')) AS sizes
            FROM sea_archive_internal.receipts r ORDER BY r.manifest_sha256""").fetchall()
        if len(rows)!=EXPECTED_RECEIPTS:
            raise ValueError("Receipt population changed")
        seen=set()
        for r in rows:
            d=r["manifest_sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}",d) or r["object_prefix"] not in ("v1/"+d+"/","bulk-test/v1/"+d+"/"):
                raise ValueError("Unexpected archive path")
            ids=[e["id"] for e in r["entries"]]
            if len(ids)!=r["row_count"] or ids!=sorted(set(ids)) or seen.intersection(ids):
                raise ValueError("Duplicate or incomplete receipt rows")
            seen.update(ids)
            if not r["restore_verified"] or not r["source_revalidated"] or set(r["sizes"] or {})!={"manifest.json","rows.jsonl.gz"} or sum(r["sizes"].values())!=r["object_bytes"]:
                raise ValueError("Receipt metadata mismatch")
        if len(seen)!=EXPECTED_ROWS or sum(r["row_count"] for r in rows if r["object_prefix"].startswith("v1/"))!=EXPECTED_PRODUCTION_ROWS:
            raise ValueError("Unexpected source scope")
        if sum(r["object_bytes"] for r in rows)>MAX_OBJECT_TOTAL:
            raise ValueError("Archive byte budget exceeded")
        return rows
    finally:
        conn.rollback()

def recover_one(storage,source,r,path,expected_entries=None,expected_ids=None):
    path.mkdir(mode=0o700)
    digest=r["manifest_sha256"]
    prefix=r["object_prefix"]
    for name in ("manifest.json","rows.jsonl.gz"):
        size=r["sizes"][name]
        if type(size) is not int or not 0<size<=1_200_000:
            raise ValueError("Unexpected object size")
        route="/object/authenticated/sea-history-archive/"+prefix+name
        status,data=storage.call("GET",route,size)
        if status!=200 or len(data)!=size:
            raise ValueError("Stored archive unavailable")
        (path/name).write_bytes(data)
        for endpoint in ("public","authenticated"):
            status,_=storage.call("GET","/object/"+endpoint+"/sea-history-archive/"+prefix+name,
                65536,public=True,headers={"apikey":storage.headers["apikey"]})
            if status not in (400,401,403,404):
                raise ValueError("Anonymous access not denied")
    verify_bundle(path,digest)
    entries=json.loads((path/"manifest.json").read_text())["rows"]
    if expected_entries is not None and entries!=expected_entries:
        raise ValueError("Manifest disagrees with independent registry")
    if expected_ids is not None and [e["id"] for e in entries]!=expected_ids:
        raise ValueError("Pilot identity mismatch")
    if restore_local(path,digest) is not True:
        raise ValueError("Independent restore failed")
    revalidate_source(source,entries,90)
    return len(entries)

def main():
    stage="preflight"
    try:
        import psycopg
        from psycopg.rows import dict_row
        usage=parse_usage(os.environ,datetime.now(timezone.utc))
        if os.environ["SEA_ARCHIVE_PROJECT_REF"]!=PROJECT:
            raise ValueError("Wrong project")
        ledger=json.loads(Path(os.environ["PILOT_LEDGER"]).read_text())
        verify_shadow_boundary(ledger)
        opts,_=connection_options(os.environ["DATABASE_URL"],PROJECT)
        with psycopg.connect(**opts,row_factory=dict_row,prepare_threshold=None) as conn:
            receipts=snapshot(conn,usage)
            pilot=json.loads(RECEIPT_PATH.read_text())
            pd=pilot["manifest_sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}",pd) or pilot["prefix"]!="pilot/v1/"+pd+"/" or pilot["approved_ids"]!=[3749,4795]:
                raise ValueError("Unexpected pilot receipt")
            receipts.append(dict(manifest_sha256=pd,object_prefix=pilot["prefix"],sizes=pilot["object_sizes"],
                                 row_count=2,object_bytes=sum(pilot["object_sizes"].values()),pilot=True))
            remaining=AUDIT_ALLOWANCE
            verified=0
            total=0
            for index,r in enumerate(receipts):
                stage="recovery "+str(index+1)
                validate_usage(usage,datetime.now(timezone.utc))
                if index%50==0:
                    storage=login_archive_identity(*(os.environ[n] for n in ("SEA_ARCHIVE_PROJECT_REF","SEA_ARCHIVE_PUBLIC_KEY",
                        "SEA_ARCHIVE_EMAIL","SEA_ARCHIVE_PASSWORD","SEA_ARCHIVE_USER_ID")))
                    original=storage.transport
                    def metered(method,url,headers,body,limit):
                        nonlocal remaining
                        if method!="GET" or body is not None or limit>remaining:
                            raise ValueError("Read-only audit budget exhausted")
                        status,data=original(method,url,headers,body,limit)
                        remaining-=len(data)
                        return status,data
                    storage.transport=metered
                    storage.assert_private()
                with tempfile.TemporaryDirectory() as tmp:
                    total+=recover_one(storage,conn,r,Path(tmp)/"bundle",r.get("entries"),
                        pilot["approved_ids"] if r.get("pilot") else None)
                verified+=1
                if verified%50==0:
                    print(json.dumps(dict(verified_bundles=verified,verified_rows=total)),flush=True)
            storage.assert_private()
            if total!=35861 or verified!=657 or snapshot(conn,usage)!=receipts[:-1]:
                raise ValueError("Final archive population changed")
            print(json.dumps(dict(verified_bundles=verified,verified_rows=total,production_removal_candidate_rows=35847,
                independent_restore=True,source_eligibility_and_hashes_verified=True,storage_response_bytes=AUDIT_ALLOWANCE-remaining,
                deleted_rows=0,uploaded_objects=0,reclamation_authorized=False),sort_keys=True),flush=True)
    except Exception:
        raise SystemExit("Final read-only review stopped at "+stage+"; no source deletion or upload attempted") from None

if __name__=="__main__":
    main()

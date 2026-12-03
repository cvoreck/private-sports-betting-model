"""Staged resumable archival engine. No production entrypoint or deletion.

One journal and reservation per batch. Verified receipts are the resume cursor;
a prepared but uncommitted batch may be independently read back, never overwritten.
"""
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from archive_bundle import stage_bundle, verify_bundle
from archive_bulk_safety import (MAX_BATCH_ROWS, MAX_BATCH_SOURCE, MAX_RUN_BATCHES,
    EGRESS_TARGET, STORAGE_TARGET, REGISTRY_LOCK, PILOT_IDS, check_ids,
    validate_usage, read_batch, revalidate_source)
from archive_storage_plan import EXPANDED_FROM_SQL, validate_days
from archive_dependency_guard import verify_shadow_boundary
from archive_rollout_limits import PROJECT, check_scope, check_window, check_connection

PAGE_LIMIT = 500
PLAN_SQL = """
SELECT h.id, h.sport,
 octet_length(convert_to(row_to_json(h)::text,'UTF8'))+1 AS raw_bytes
""" + EXPANDED_FROM_SQL + """
 AND h.id > %s AND h.id NOT IN (3749,4795)
 AND NOT EXISTS (SELECT 1 FROM sea_archive_internal.receipt_rows rr WHERE rr.row_id=h.id)
 ORDER BY h.id LIMIT %s
"""
PENDING_SQL = """SELECT run_id,state FROM sea_archive_internal.batch_journal
 WHERE state <> 'verified' ORDER BY created_at LIMIT 1"""


def pack(rows):
    """Sorted metadata only; large single rows are reported, not silently skipped."""
    batches, oversized = [], []
    batch, total, prev = [], 0, 0
    for row in rows:
        rid,n=row["id"],row["raw_bytes"]
        if type(rid) is not int or rid<=prev or type(n) is not int or n<=0:
            raise ValueError("Invalid candidate metadata")
        prev=rid
        if n>MAX_BATCH_SOURCE:
            oversized.append(rid)
            continue
        if batch and (len(batch)>=MAX_BATCH_ROWS or total+n>MAX_BATCH_SOURCE):
            batches.append({"ids":batch,"raw_bytes":total})
            batch,total=[],0
        batch.append(rid)
        total+=n
    if batch:
        batches.append({"ids":batch,"raw_bytes":total})
    return batches,oversized


def allowance(raw_bytes):
    """Uncompressed upper bound, no optimistic compression credit.
    Includes bounded metadata responses, SQL overhead and upload/readback.
    Billed provider traffic can differ; no automatic refunds.
    """
    if type(raw_bytes) is not int or not 1<=raw_bytes<=MAX_BATCH_SOURCE:
        raise ValueError("Invalid byte budget")
    return 3*raw_bytes+500_000, raw_bytes+100_000


def page(conn,days,after_id=0):
    validate_days(days)
    if type(after_id) is not int or after_id<0:
        raise ValueError("Invalid cursor")
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '120s'")
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        rows=[dict(r) for r in conn.execute(PLAN_SQL,(days,days,after_id,PAGE_LIMIT)).fetchall()]
        batches,oversized=pack(rows)
        return {"batches":batches,"oversized_ids":oversized,
                "next_cursor":rows[-1]["id"] if rows else None,"rows":len(rows)}
    finally:
        conn.rollback()


def require_local(conn):
    if conn.info.host!="127.0.0.1" or str(conn.info.port)!="55432" or conn.info.dbname!="archive_rehearsal":
        raise ValueError("Scale execution restricted to disposable local PostgreSQL pending activation")


def require_target(conn, live, *, registry=False):
    if live:
        check_connection(conn,registry=registry)
        check_window(datetime.now(timezone.utc))
    else:
        require_local(conn)


@contextmanager
def coordinator(registry, *, live=False):
    require_target(registry,live,registry=True)
    if registry.autocommit is not True:
        raise ValueError("Require dedicated session connection")
    if not registry.execute("SELECT pg_try_advisory_lock(%s) AS acquired",(REGISTRY_LOCK,)).fetchone()["acquired"]:
        raise ValueError("Archive coordinator busy")
    try:
        yield
    finally:
        registry.execute("SELECT pg_advisory_unlock(%s)",(REGISTRY_LOCK,))


def reserve(registry,usage,egress,storage,now):
    """Caller holds the session lock. Count even failed reservations."""
    validate_usage(usage,now)
    if type(egress) is not int or egress<=0 or type(storage) is not int or storage<=0:
        raise ValueError("Invalid reservation")
    prior=registry.execute("""SELECT coalesce(sum(reserved_egress) FILTER (WHERE period_end>%s),0)::bigint AS egress,
      coalesce(sum(reserved_storage),0)::bigint AS storage FROM sea_archive_internal.reservations""",(now,)).fetchone()
    if usage["egress_bytes"]+prior["egress"]+egress>EGRESS_TARGET or usage["storage_bytes"]+prior["storage"]+storage>STORAGE_TARGET:
        raise ValueError("Quota reservation would exceed target")
    run_id=uuid.uuid4()
    registry.execute("""INSERT INTO sea_archive_internal.reservations
       (run_id,usage_asof,period_end,reserved_egress,reserved_storage) VALUES (%s,%s,%s,%s,%s)""",
       (run_id,usage["asof"],usage["period_end"],egress,storage))
    return run_id


def start(registry,batch,usage,now):
    ids=check_ids(batch["ids"])
    if PILOT_IDS.intersection(ids):
        raise ValueError("Previously archived pilot")
    egress,storage=allowance(batch["raw_bytes"])
    with registry.transaction():
        registry.execute("SELECT pg_advisory_xact_lock(%s)",(REGISTRY_LOCK,))
        if registry.execute(PENDING_SQL).fetchone():
            raise ValueError("Unresolved journal: reconcile before creating another batch")
        if registry.execute("SELECT 1 FROM sea_archive_internal.receipt_rows WHERE row_id=ANY(%s::bigint[]) LIMIT 1",(ids,)).fetchone():
            raise ValueError("Batch already registered")
        run_id=reserve(registry,usage,egress,storage,now)
        registry.execute("""INSERT INTO sea_archive_internal.batch_journal
          (run_id,approved_ids,raw_bytes,state) VALUES (%s,%s,%s,'reserved')""",
          (run_id,ids,batch["raw_bytes"]))
    return run_id


def prepare(source,registry,run_id,batch,days,path):
    lines=read_batch(source,batch["ids"],days,byte_limit=batch["raw_bytes"])
    if sum(map(len,lines))!=batch["raw_bytes"]:
        raise ValueError("Source byte count changed; hold reservation")
    digest=stage_bundle(lines,path,row_limit=MAX_BATCH_ROWS,byte_limit=batch["raw_bytes"])
    manifest_bytes=(Path(path)/"manifest.json").stat().st_size
    gzip_bytes=(Path(path)/"rows.jsonl.gz").stat().st_size
    size=manifest_bytes+gzip_bytes
    if size>allowance(batch["raw_bytes"])[1]:
        raise ValueError("Compressed objects exceed reserved ceiling")
    with registry.transaction():
        updated=registry.execute("""UPDATE sea_archive_internal.batch_journal SET state='prepared',
           manifest_sha256=%s,object_bytes=%s,manifest_bytes=%s,gzip_bytes=%s
           WHERE run_id=%s AND state='reserved' RETURNING run_id""",
           (digest,size,manifest_bytes,gzip_bytes,run_id)).fetchone()
        if not updated:
            raise ValueError("Journal transition failed")
    return digest


def finalize(source,registry,journal,path,days):
    """Only call after authenticated readback and isolated restore succeed."""
    digest=journal["manifest_sha256"]
    verify_bundle(path,digest)
    manifest=json.loads((Path(path)/"manifest.json").read_text())
    entries=manifest["rows"]
    if [r["id"] for r in entries]!=list(journal["approved_ids"]):
        raise ValueError("Journal row identity mismatch")
    size=sum((Path(path)/n).stat().st_size for n in ("manifest.json","rows.jsonl.gz"))
    if size!=journal["object_bytes"] or manifest["uncompressed_bytes"]!=journal["raw_bytes"]:
        raise ValueError("Journal object size mismatch")
    revalidate_source(source,entries,days)
    with registry.transaction():
        registry.execute("SELECT pg_advisory_xact_lock(%s)",(REGISTRY_LOCK,))
        row=registry.execute("""SELECT * FROM sea_archive_internal.batch_journal
           WHERE run_id=%s FOR UPDATE""",(journal["run_id"],)).fetchone()
        if not row or row["state"]!="prepared" or any(row[k]!=journal[k] for k in ("manifest_sha256","approved_ids","raw_bytes","object_bytes","manifest_bytes","gzip_bytes")):
            raise ValueError("Journal not prepared")
        registry.execute("""INSERT INTO sea_archive_internal.receipts
           (manifest_sha256,run_id,object_bytes,object_prefix,row_count,restore_verified,source_revalidated)
           VALUES (%s,%s,%s,%s,%s,true,true)""",
           (digest,journal["run_id"],size,"v1/"+digest+"/",len(entries)))
        for entry in entries:
            registry.execute("""INSERT INTO sea_archive_internal.receipt_rows
               (row_id,manifest_sha256,row_sha256) VALUES (%s,%s,%s)""",
               (entry["id"],digest,entry["sha256"]))
        registry.execute("UPDATE sea_archive_internal.batch_journal SET state='verified' WHERE run_id=%s",
                         (journal["run_id"],))
    return digest


def readback(storage,journal,path,restore):
    """Never writes remote objects. Missing/partial objects require review."""
    storage.assert_private()
    path=Path(path)
    path.mkdir(mode=0o700)
    digest=journal["manifest_sha256"]
    if not isinstance(digest,str) or len(digest)!=64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid checkpoint digest")
    for name,key in (("manifest.json","manifest_bytes"),("rows.jsonl.gz","gzip_bytes")):
        size=journal[key]
        if type(size) is not int or not 0<size<=1_200_000:
            raise ValueError("Invalid checkpoint size")
        route="/object/authenticated/sea-history-archive/v1/"+digest+"/"+name
        status,data=storage.call("GET",route,size)
        if status!=200 or len(data)!=size:
            raise ValueError("Incomplete checkpoint; no automatic repair")
        (path/name).write_bytes(data)
        for endpoint in ("public","authenticated"):
            status,_=storage.call("GET","/object/"+endpoint+"/sea-history-archive/v1/"+digest+"/"+name,
                                  65536,public=True,headers={"apikey":storage.headers["apikey"]})
            if status not in (400,401,403,404):
                raise ValueError("Anonymous object access not denied")
    verify_bundle(path,digest)
    storage.assert_private()
    if restore(path,digest) is not True:
        raise ValueError("Recovery rehearsal failed")


def execute_reviewed(source,registry,storage,batches,days,directory,ledger,usage,*,activation=False):
    """Future reviewed runner only. No workflow calls this function.
    Deliberately hard-disabled until separate activation commit.
    """
    raise RuntimeError("Production scaling disabled pending approval")


def run_reviewed_batches(source,registry,storage,batches,days,directory,ledger,usage,restore,*,live=False):
    """Isolated validation or exact, time-limited production rollout."""
    require_target(source,live)
    if live and storage.base!="https://"+PROJECT+".supabase.co/storage/v1":
        raise ValueError("Unexpected storage target")
    verify_shadow_boundary(ledger)
    validate_days(days)
    batches=list(batches)
    if not 1<=len(batches)<=MAX_RUN_BATCHES:
        raise ValueError("Invalid number of batches")
    if live:
        for batch in batches:
            check_scope(batch)
    flat=[i for b in batches for i in check_ids(b["ids"])]
    if len(flat)!=len(set(flat)) or PILOT_IDS.intersection(flat):
        raise ValueError("Duplicate or previously archived IDs")
    result=[]
    with coordinator(registry,live=live):
        for index,batch in enumerate(batches):
            now=datetime.now(timezone.utc)
            if live:
                check_window(now)
            run_id=start(registry,batch,usage,now)
            path=Path(directory)/("batch-"+str(index))
            digest=prepare(source,registry,run_id,batch,days,path)
            journal=registry.execute("SELECT * FROM sea_archive_internal.batch_journal WHERE run_id=%s",(run_id,)).fetchone()
            validate_usage(usage,datetime.now(timezone.utc))
            receipt=storage.put_verified_bundle(path,digest,allowance(batch["raw_bytes"])[0],
                                                 bulk=True,restore_check=restore)
            if not all(receipt.get(k) is True for k in ("authenticated_readback_verified","database_restore_verified","public_url_denied")):
                raise ValueError("Incomplete archive proof")
            if receipt["prefix"]!="v1/"+digest+"/" or receipt["object_bytes"]!=journal["object_bytes"]:
                raise ValueError("Unexpected receipt")
            result.append(finalize(source,registry,journal,path,days))
    return result


def resume_prepared(source,registry,storage,days,path,ledger,usage,restore,*,live=False):
    """Recover only a complete immutable prepared bundle; reserve readback anew.
    A reserved-only or partial bundle blocks further work for explicit review.
    """
    require_target(source,live)
    if live and storage.base!="https://"+PROJECT+".supabase.co/storage/v1":
        raise ValueError("Unexpected storage target")
    verify_shadow_boundary(ledger)
    with coordinator(registry,live=live):
        with registry.transaction():
            registry.execute("SELECT pg_advisory_xact_lock(%s)",(REGISTRY_LOCK,))
            journal=registry.execute("""SELECT * FROM sea_archive_internal.batch_journal
                  WHERE state<>'verified' ORDER BY created_at LIMIT 1 FOR UPDATE""").fetchone()
            if not journal or journal["state"]!="prepared":
                raise ValueError("No recoverable prepared checkpoint")
            if live:
                check_scope({"ids":journal["approved_ids"],"raw_bytes":journal["raw_bytes"]})
            # Existing storage already reserved; one-byte conservative extra storage reservation.
            reserve(registry,usage,journal["object_bytes"]+500_000,1,datetime.now(timezone.utc))
        readback(storage,journal,path,restore)
        return finalize(source,registry,journal,path,days)

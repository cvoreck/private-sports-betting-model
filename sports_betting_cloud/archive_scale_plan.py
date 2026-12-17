"""Read-only full-scale metadata plan; no historical payload export or writes."""
import json
import os
from archive_scale import PLAN_SQL,pack,allowance,MAX_RUN_BATCHES

MAX_CANDIDATES=40_000

def build_scale_plan(conn):
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout='120s'")
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        rows=[dict(r) for r in conn.execute(PLAN_SQL,(90,90,0,MAX_CANDIDATES+1)).fetchall()]
        if len(rows)>MAX_CANDIDATES:
            raise ValueError("Planning row ceiling exceeded; no partial total")
        batches,oversized=pack(rows)
        reservations=[allowance(b["raw_bytes"]) for b in batches]
        return {"candidate_rows":len(rows),"raw_bytes":sum(r["raw_bytes"] for r in rows),
                "batches":len(batches),"runs_at_five_batches":(len(batches)+MAX_RUN_BATCHES-1)//MAX_RUN_BATCHES,
                "oversized_rows":len(oversized),"reserved_egress_bytes":sum(x[0] for x in reservations),
                "reserved_storage_bytes":sum(x[1] for x in reservations),
                "payloads_exported":False,"source_deleted_rows":0,"reclamation_authorized":False}
    finally:
        conn.rollback()

if __name__=="__main__":
    import psycopg
    from psycopg.rows import dict_row
    try:
        with psycopg.connect(os.environ["DATABASE_URL"],connect_timeout=20,row_factory=dict_row) as conn:
            print(json.dumps(build_scale_plan(conn),sort_keys=True))
    except Exception:
        raise SystemExit("Read-only scale plan failed; no source deletion attempted") from None

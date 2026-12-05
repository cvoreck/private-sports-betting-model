"""Read-only physical reclamation assessment. No maintenance SQL is executed."""
from archive_storage_plan import TARGET_BYTES, TRIGGER_BYTES, LIMIT_BYTES

MEASURE_SQL = """
SELECT pg_database_size(current_database()) AS database_bytes,
 pg_total_relation_size(c.oid) AS relation_bytes,
 pg_relation_size(c.oid) AS heap_bytes,
 pg_indexes_size(c.oid) AS index_bytes,
 pg_total_relation_size(c.reltoastrelid) AS toast_bytes,
 (SELECT count(*) FROM pg_constraint WHERE contype='f' AND confrelid=c.oid) AS inbound_foreign_keys
 FROM pg_class c WHERE c.oid='public.historical_snapshots'::regclass
"""


def assess(measurement, *, free_disk_bytes=None, quota_headroom_confirmed=False):
    required = ("database_bytes","relation_bytes","heap_bytes","index_bytes","toast_bytes","inbound_foreign_keys")
    if any(type(measurement.get(k)) is not int or measurement[k] < 0 for k in required):
        raise ValueError("Incomplete physical size measurement")
    # Planning floor, not a guarantee: a whole-table rewrite can need a copy,
    # indexes, WAL and concurrent workload headroom. Never run automatically.
    floor = 2 * measurement["relation_bytes"]
    return {**measurement,
            "bytes_to_target":max(0,measurement["database_bytes"]-TARGET_BYTES),
            "bytes_above_free_limit":max(0,measurement["database_bytes"]-LIMIT_BYTES),
            "archive_needed":measurement["database_bytes"]>=TRIGGER_BYTES,
            "conservative_rewrite_free_disk_floor":floor,
            "free_disk_known":type(free_disk_bytes) is int and free_disk_bytes>=0,
            "rewrite_headroom_screen_passed":type(free_disk_bytes) is int and free_disk_bytes>=floor and quota_headroom_confirmed is True,
            "vacuum_full_authorized":False,"reclamation_authorized":False,
            "deleted_rows":0,
            "notes":["Ordinary vacuum primarily reuses space; no guaranteed physical shrink.",
                     "Full rewrites need temporary disk and WAL headroom plus exclusive locks.",
                     "Measure provider disk/quota headroom and obtain separate maintenance approval.",
                     "No maintenance during daily publication, settlement, collection or training."]}


def measure(conn):
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '30s'")
        row=conn.execute(MEASURE_SQL).fetchone()
        return assess(dict(row))
    finally:
        conn.rollback()


def retained_rewrite_screen(*, relation_bytes, total_payload_bytes, retained_payload_bytes,
                            disk_capacity_bytes, disk_used_bytes, safety_buffer_bytes=100_000_000):
    """Illustrative screening only. Not a maintenance authorization.
    Hold existing non-payload overhead constant, then allow twice the
    estimated retained relation for copy/WAL/index uncertainty.
    pg_repack still uses the physical relation size for its documented screen.
    """
    values=(relation_bytes,total_payload_bytes,retained_payload_bytes,
            disk_capacity_bytes,disk_used_bytes,safety_buffer_bytes)
    if any(type(v) is not int or v<0 for v in values) or not (
        0<=retained_payload_bytes<=total_payload_bytes<=relation_bytes
        and 0<disk_capacity_bytes and disk_used_bytes<=disk_capacity_bytes):
        raise ValueError("Invalid storage measurements")
    overhead=relation_bytes-total_payload_bytes
    retained_estimate=overhead+retained_payload_bytes
    available=max(0,disk_capacity_bytes*95//100-disk_used_bytes-safety_buffer_bytes)
    return {"retained_relation_estimate":retained_estimate,
            "full_relation_repack_screen_bytes":2*relation_bytes,
            "retained_copy_screen_bytes":2*retained_estimate,
            "available_below_threshold_after_buffer":available,
            "full_repack_screen_passed":available>=2*relation_bytes,
            "retained_copy_screen_passed":available>=2*retained_estimate,
            "estimated_only":True,"maintenance_authorized":False,
            "reclamation_authorized":False,"deleted_rows":0}

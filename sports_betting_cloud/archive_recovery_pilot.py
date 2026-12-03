"""Manual bounded historical upload and isolated PostgreSQL recovery rehearsal.

Never writes to the source database. Never deletes anything.
"""
import gzip
import json
import os
import tempfile
from pathlib import Path

from archive_authenticated_transfer import login_archive_identity
from archive_bundle import stage_bundle, verify_bundle
from archive_candidate_batch import fetch_approved_batch
from archive_dependency_guard import verify_shadow_boundary, reclamation_preflight

PILOT_BYTES = 250_000
PILOT_TRANSFER_BYTES = 1_000_000
RESTORE_SCHEMA = """
CREATE TEMP TABLE archive_rehearsal (
 id bigint PRIMARY KEY, collected_at timestamptz NOT NULL,
 source text NOT NULL, sport text NOT NULL, event_id text NOT NULL,
 category text NOT NULL, item_key text NOT NULL, payload jsonb NOT NULL,
 UNIQUE(source,sport,event_id,category,item_key,collected_at)
) ON COMMIT DROP
"""


def restore_local(directory, digest):
    """Restore verified raw JSONL into local disposable PG, not Supabase."""
    import psycopg
    rows = verify_bundle(directory, digest)
    with gzip.open(Path(directory) / "rows.jsonl.gz", "rt", encoding="utf-8") as stream:
        lines = stream.readlines()
    # Fixed loopback host and dedicated DB: never use DATABASE_URL here.
    with psycopg.connect(host="127.0.0.1", port=55432, dbname="archive_rehearsal",
                         user="archive_rehearsal", password="local-pilot-only",
                         connect_timeout=10) as conn:
        conn.execute("SET LOCAL statement_timeout = '20s'")
        conn.execute(RESTORE_SCHEMA)
        for line in lines:
            conn.execute("""
                INSERT INTO archive_rehearsal
                SELECT * FROM jsonb_populate_record(NULL::archive_rehearsal, %s::jsonb)
                """, (line,))
        if conn.execute("SELECT count(*) FROM archive_rehearsal").fetchone()[0] != len(rows):
            raise ValueError("Restored count mismatch")
        for row, line in zip(rows, lines):
            same = conn.execute("""
              SELECT to_jsonb(t) = %s::jsonb FROM archive_rehearsal t WHERE id = %s
              """, (line, row["id"])).fetchone()
            if same != (True,):
                raise ValueError("Restored value mismatch")
        conn.rollback()
    return True


def run_pilot(conn, storage, ids, days, directory, ledger):
    count = verify_shadow_boundary(ledger)
    storage.assert_private()
    try:
        lines = fetch_approved_batch(conn, ids, days, PILOT_BYTES, pilot=True)
    finally:
        conn.rollback()
    digest = stage_bundle(lines, directory, row_limit=len(ids), byte_limit=PILOT_BYTES)
    result = storage.put_verified_bundle(directory, digest, PILOT_TRANSFER_BYTES,
                                         pilot=True, restore_check=restore_local)
    if not result["authenticated_readback_verified"] or not result["database_restore_verified"]:
        raise ValueError("Pilot verification incomplete")
    result.update({"row_count": len(lines), "shadow_forecasts_checked": count,
                   "source_deleted_rows": 0, "odds_api_calls": 0,
                   "preflight": reclamation_preflight(
                       archive_verified=True, restore_verified=True,
                       durable_receipt=False, source_unchanged=False,
                       raw_readers_protected=False, shadow_protected=True,
                       quota_reserved=False, maintenance_approved=False)})
    return result


def main():
    try:
        import psycopg
        from psycopg.rows import dict_row
        ids = [int(value) for value in os.environ["PILOT_IDS"].split(",")]
        if not 1 <= len(ids) <= 5 or len(set(ids)) != len(ids) or any(i <= 0 for i in ids):
            raise ValueError("Invalid pilot IDs")
        ledger = json.loads(Path(os.environ["PILOT_LEDGER"]).read_text())
        verify_shadow_boundary(ledger)
        storage = login_archive_identity(*(os.environ[name] for name in (
            "SEA_ARCHIVE_PROJECT_REF", "SEA_ARCHIVE_PUBLIC_KEY", "SEA_ARCHIVE_EMAIL",
            "SEA_ARCHIVE_PASSWORD", "SEA_ARCHIVE_USER_ID")))
        with tempfile.TemporaryDirectory() as tmp:
            with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=20,
                                 row_factory=dict_row) as conn:
                result = run_pilot(conn, storage, ids, int(os.environ["DAYS"]),
                                   Path(tmp) / "pilot-bundle", ledger)
        print(json.dumps(result, sort_keys=True))
    except Exception:
        raise SystemExit("Historical pilot failed; no source deletion attempted; partial private objects may remain") from None


if __name__ == "__main__":
    main()

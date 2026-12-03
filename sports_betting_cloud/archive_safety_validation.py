"""Re-read the independently recorded pilot, check source hashes, and report.
No production writes, new uploads, or maintenance operations.
"""
import json
import os
import re
import tempfile
from pathlib import Path

from archive_authenticated_transfer import login_archive_identity
from archive_bundle import verify_bundle
from archive_bulk_safety import revalidate_source
from archive_dependency_guard import verify_shadow_boundary
from archive_recovery_pilot import restore_local
from archive_reclamation_plan import measure
from archive_storage_plan import EXPANDED_PLAN_SQL, validate_days

RECEIPT_PATH = Path(__file__).with_name("archive_pilot_receipt.json")


def verify_stored_pilot(storage, source, directory, receipt, days):
    digest = receipt["manifest_sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or receipt["bucket"] != "sea-history-archive":
        raise ValueError("Invalid independent pilot receipt")
    prefix = "pilot/v1/" + digest + "/"
    if prefix != receipt["prefix"]:
        raise ValueError("Receipt path mismatch")
    storage.assert_private()
    directory = Path(directory)
    directory.mkdir(mode=0o700)
    for name in ("manifest.json","rows.jsonl.gz"):
        expected = receipt["object_sizes"][name]
        if type(expected) is not int or not 0 < expected <= 250_000:
            raise ValueError("Invalid pilot object limit")
        status, data = storage.call("GET","/object/authenticated/sea-history-archive/"+prefix+name,expected)
        if status != 200 or len(data) != expected:
            raise ValueError("Stored pilot object mismatch")
        (directory/name).write_bytes(data)
    rows = verify_bundle(directory,digest)
    manifest = json.loads((directory/"manifest.json").read_text())
    if [r["id"] for r in rows] != receipt["approved_ids"]:
        raise ValueError("Pilot row identities changed")
    if not restore_local(directory,digest):
        raise ValueError("Repeated isolated restore failed")
    revalidate_source(source,manifest["rows"],days)
    return {"manifest_sha256":digest,"row_count":len(rows),"source_checksums_match":True,
            "database_restore_verified":True,"authenticated_readback_verified":True,
            "new_objects_uploaded":0,"source_deleted_rows":0,"reclamation_authorized":False}


def expanded_report(conn,days):
    validate_days(days)
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '120s'")
        rows=[dict(r) for r in conn.execute(EXPANDED_PLAN_SQL,(days,days)).fetchall()]
        return {"candidate_groups":rows,"candidate_rows":sum(r["candidate_rows"] for r in rows),
                "candidate_payload_bytes":sum(r["payload_bytes"] for r in rows),
                "deletion_authorized":False}
    finally:
        conn.rollback()


def main():
    try:
        import psycopg
        from psycopg.rows import dict_row
        receipt=json.loads(RECEIPT_PATH.read_text())
        days=validate_days(int(os.environ["DAYS"]))
        ledger=json.loads(Path(os.environ["PILOT_LEDGER"]).read_text())
        forecasts=verify_shadow_boundary(ledger)
        storage=login_archive_identity(*(os.environ[n] for n in (
            "SEA_ARCHIVE_PROJECT_REF","SEA_ARCHIVE_PUBLIC_KEY","SEA_ARCHIVE_EMAIL",
            "SEA_ARCHIVE_PASSWORD","SEA_ARCHIVE_USER_ID")))
        with tempfile.TemporaryDirectory() as tmp, psycopg.connect(
                os.environ["DATABASE_URL"],connect_timeout=20,row_factory=dict_row) as source:
            result=verify_stored_pilot(storage,source,Path(tmp)/"readback",receipt,days)
            result["physical_plan"]=measure(source)
            result["expanded_plan"]=expanded_report(source,days)
            result["shadow_forecasts_checked"]=forecasts
        print(json.dumps(result,sort_keys=True))
    except Exception:
        raise SystemExit("Read-only archive safety validation failed; no new historical uploads or source deletions attempted") from None


if __name__=="__main__":
    main()

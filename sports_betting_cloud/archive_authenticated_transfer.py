"""Explicit, bounded archive transfer entry points. Never deletes source rows."""
import base64
import json
import os
import re
import tempfile
import uuid
from pathlib import Path

from archive_bundle import stage_bundle
from archive_private_storage import PrivateStorage, http_request

PROJECT_REF_RE = re.compile(r"[a-z0-9]{20}")
SMOKE_BUDGET = 100_000


def validate_public_key(key):
    """Reject privileged API keys; this is a local configuration check, not auth."""
    if isinstance(key, str) and key.startswith("sb_publishable_"):
        return
    try:
        encoded = key.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        if payload.get("role") == "anon":
            return
    except (AttributeError, IndexError, ValueError, TypeError):
        pass
    raise ValueError("Archive requires a publishable or legacy anon key, not an admin key")


def login_archive_identity(project_ref, public_key, email, password, expected_user_id,
                           *, transport=http_request):
    if not isinstance(project_ref, str) or not PROJECT_REF_RE.fullmatch(project_ref):
        raise ValueError("Invalid project reference")
    validate_public_key(public_key)
    expected = str(uuid.UUID(expected_user_id))
    if not email or not password:
        raise ValueError("Archive identity credentials missing")
    url = f"https://{project_ref}.supabase.co/auth/v1/token?grant_type=password"
    status, data = transport("POST", url, {
        "apikey": public_key, "Content-Type": "application/json"
    }, json.dumps({"email": email, "password": password}).encode("utf-8"), 65536)
    if status != 200:
        raise ValueError("Archive identity sign-in failed")
    reply = json.loads(data)
    token = reply.get("access_token")
    if (reply.get("user", {}).get("id") != expected or
            reply.get("user", {}).get("role") != "authenticated" or
            not isinstance(token, str) or not token):
        raise ValueError("Archive identity mismatch")
    return PrivateStorage(project_ref, public_key, token, transport=transport)


def smoke_transfer(storage, directory, *, marker=None):
    """Upload only clearly labelled synthetic content, never database history."""
    row = {"id": 1, "collected_at": "2000-01-01T00:00:00Z",
           "source": "espn", "sport": "synthetic_archive_test",
           "event_id": "synthetic-" + str(marker or uuid.uuid4()),
           "category": "game", "item_key": "synthetic",
           "payload": {"status": {"type": {"completed": True}},
                       "synthetic_archive_test": True}}
    digest = stage_bundle([row], directory, row_limit=1, byte_limit=SMOKE_BUDGET)
    return storage.put_verified_bundle(directory, digest, SMOKE_BUDGET, smoke=True)


def transfer_approved_batch(conn, storage, approved_ids, days, directory, *,
                            byte_limit, transfer_budget_bytes):
    """Explicit preapproved IDs only; no automated selection or source deletion.

    Caller must separately approve the dependency protections, global quota
    reservation, and durable receipt before enabling any historical transfer.
    This helper is deliberately not invoked by the workflow's synthetic test.
    """
    from archive_candidate_batch import fetch_approved_batch
    ids = list(approved_ids)
    storage.assert_private()
    try:
        rows = fetch_approved_batch(conn, ids, days, byte_limit)
    finally:
        conn.rollback()
    digest = stage_bundle(rows, directory, row_limit=len(ids), byte_limit=byte_limit)
    return storage.put_verified_bundle(directory, digest, transfer_budget_bytes)


def main():
    names = ("SEA_ARCHIVE_PROJECT_REF", "SEA_ARCHIVE_PUBLIC_KEY",
             "SEA_ARCHIVE_EMAIL", "SEA_ARCHIVE_PASSWORD", "SEA_ARCHIVE_USER_ID")
    try:
        storage = login_archive_identity(*(os.environ[name] for name in names))
        with tempfile.TemporaryDirectory() as tmp:
            receipt = smoke_transfer(storage, Path(tmp) / "synthetic-bundle")
        print(json.dumps(receipt, sort_keys=True))
    except Exception:
        # Never log authentication responses, credentials, or transport exceptions.
        raise SystemExit("Synthetic authenticated archive test failed; no source data was read or deleted") from None


if __name__ == "__main__":
    main()

"""Conservative archival dependency boundary; never authorizes deletion."""
from datetime import datetime, timedelta, timezone

# All events and raw date keys from November 1, 2026 onward remain protected.
# This is deliberately fixed, not a rolling window. Expanding it needs review.
PROTECTED_FROM = datetime(2026, 11, 1, tzinfo=timezone.utc)
SHADOW_TOLERANCE = timedelta(hours=18)
SHADOW_DATE_KEY_MARGIN = timedelta(days=2)

DEPENDENCY_SQL = """
c.played_at < TIMESTAMPTZ '2026-11-01 00:00:00+00'
AND h.collected_at < TIMESTAMPTZ '2026-11-01 00:00:00+00'
AND h.item_key ~ '^[0-9]{8}$'
AND h.item_key < '20261101'
"""


def verify_shadow_boundary(ledger):
    """Fail closed on absent/malformed ledger or overlapping grading dates."""
    if not isinstance(ledger, dict) or not isinstance(ledger.get("forecasts"), list):
        raise ValueError("Missing shadow ledger")
    if not ledger["forecasts"]:
        raise ValueError("Empty shadow ledger not accepted")
    for record in ledger["forecasts"]:
        value = record["forecast"]["event_start"]
        start = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if start.tzinfo is None:
            raise ValueError("Shadow timestamp missing timezone")
        if start - SHADOW_TOLERANCE - SHADOW_DATE_KEY_MARGIN < PROTECTED_FROM:
            raise ValueError("Shadow grading window overlaps archival boundary")
    return len(ledger["forecasts"])


def reclamation_preflight(*, archive_verified, restore_verified, durable_receipt,
                          source_unchanged, raw_readers_protected, shadow_protected,
                          quota_reserved, maintenance_approved):
    """Report missing gates. This function cannot authorize or execute deletion."""
    checks = locals().copy()
    blockers = [name for name, value in checks.items() if value is not True]
    return {"blockers": blockers, "all_preflight_checks_passed": not blockers,
            "reclamation_authorized": False, "deleted_rows": 0}


def refuse_incomplete_raw_history():
    """Never silently train or compare against partially archived raw history."""
    raise RuntimeError("Raw-history mode disabled on archival branch; use compact history or an independently restored isolated dataset")

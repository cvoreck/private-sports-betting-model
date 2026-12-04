"""Explicitly dispatched, bounded execution of the validated Phase 3 plan.

No deletion, maintenance, scheduler, paid service or publisher operation.
All live calls use the existing restricted archive worker.
"""
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from time import monotonic

import archive_campaign as campaign
from archive_bulk_safety import validate_usage, EGRESS_TARGET, STORAGE_TARGET
from archive_bulk_test import connection_options, parse_usage
from archive_authenticated_transfer import login_archive_identity
from archive_dependency_guard import verify_shadow_boundary
from archive_recovery_pilot import restore_local
from archive_rollout_limits import PROJECT

APPROVED_DIGEST = "4c22ed1f62ba2616f24f82af64bba711baeadedc054a3e6c1d0ff8e0c17952ec"
APPROVED_ROWS = 35787
APPROVED_BATCHES = 653
MAX_JOB_SECONDS = 270*60
SAFETY_SECONDS = 10*60


def lease_expiry(usage, now, requested=None):
    validate_usage(usage,now)
    expiry=min(now+timedelta(hours=6),usage["asof"]+timedelta(hours=24),usage["period_end"])
    if requested:
        explicit=datetime.fromisoformat(requested.replace("Z","+00:00"))
        if explicit.tzinfo is None:
            raise ValueError("Expiry requires timezone")
        expiry=min(expiry,explicit)
    if (expiry-now).total_seconds()<=SAFETY_SECONDS:
        raise ValueError("Insufficient fresh quota window")
    return expiry


def check_budget(usage,prior,batches):
    allowances=[campaign.allowance(b["raw_bytes"]) for b in batches]
    egress=sum(x[0] for x in allowances)
    storage=sum(x[1] for x in allowances)
    if usage["egress_bytes"]+prior["egress"]+egress>EGRESS_TARGET:
        raise ValueError("Remaining campaign exceeds egress target")
    if usage["storage_bytes"]+prior["storage"]+storage>STORAGE_TARGET:
        raise ValueError("Remaining campaign exceeds storage target")


def activate(registry,digest,usage,expires,*,live=False):
    """Enable exact persisted plan inside a transaction; rollback on budget mismatch."""
    validate_usage(usage,datetime.now(timezone.utc))
    with campaign.lock(registry,live=live),registry.transaction():
        row=registry.execute("SELECT * FROM sea_archive_internal.campaign WHERE id=%s FOR UPDATE",
                             (campaign.CAMPAIGN,)).fetchone()
        if not row or row["plan_sha256"]!=digest:
            raise ValueError("Campaign approval mismatch")
        if live and (row["approved_rows"]!=APPROVED_ROWS or row["approved_batches"]!=APPROVED_BATCHES):
            raise ValueError("Unexpected production plan totals")
        if row["usage_asof"] is not None:
            previous={"asof":row["usage_asof"],"period_end":row["period_end"],
                      "egress_bytes":row["egress_bytes"],"storage_bytes":row["storage_bytes"]}
            if usage!=previous and (usage["asof"]<=previous["asof"] or usage["period_end"]<previous["period_end"]
                or (usage["period_end"]==previous["period_end"] and usage["egress_bytes"]<previous["egress_bytes"])):
                raise ValueError("Usage snapshot regressed")
        registry.execute("""UPDATE sea_archive_internal.campaign SET enabled=true,expires_at=%s,
          usage_asof=%s,period_end=%s,egress_bytes=%s,storage_bytes=%s WHERE id=%s""",
          (expires,usage["asof"],usage["period_end"],usage["egress_bytes"],usage["storage_bytes"],campaign.CAMPAIGN))
        _,plan=campaign.campaign_state(registry)
        prior=registry.execute("""SELECT coalesce(sum(reserved_egress) FILTER (WHERE period_end>now()),0)::bigint AS egress,
             coalesce(sum(reserved_storage),0)::bigint AS storage FROM sea_archive_internal.reservations""").fetchone()
        check_budget(usage,prior,[p for p in plan if p["run_id"] is None])
        pending=registry.execute(campaign.PENDING_SQL).fetchone()
        if pending and (pending["state"]!="prepared" or not any(p["run_id"]==pending["run_id"] for p in plan)):
            raise ValueError("Unresolved or foreign checkpoint")
    return len(plan)


def disable(registry):
    # No deletion. The existing lease also expires if a runner is interrupted.
    registry.execute("UPDATE sea_archive_internal.campaign SET enabled=false WHERE id=%s",(campaign.CAMPAIGN,))


def current_ledger():
    """Reload fixed public repository branch between cycles; never log ledger content."""
    subprocess.run(["git","fetch","--no-tags","--depth=1","origin","refs/heads/phase6b-shadow-ledger"],
                   check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=60)
    raw=subprocess.run(["git","show","FETCH_HEAD:phase6b_shadow_ledger.json"],check=True,
                       stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=30).stdout
    if len(raw)>10_000_000:
        raise ValueError("Shadow ledger exceeds safety cap")
    ledger=json.loads(raw)
    verify_shadow_boundary(ledger)
    return ledger


def progress(registry):
    row=registry.execute("""SELECT count(*) FILTER(WHERE j.state='verified') AS verified_batches,
           coalesce(sum(cardinality(p.approved_ids)) FILTER(WHERE j.state='verified'),0)::bigint AS verified_rows,
           count(*) FILTER(WHERE j.state='prepared') AS prepared_batches,
           count(*) FILTER(WHERE j.state='reserved') AS reserved_batches
           FROM sea_archive_internal.campaign_plan p LEFT JOIN sea_archive_internal.batch_journal j USING(run_id)
           WHERE p.campaign_id=%s""",(campaign.CAMPAIGN,)).fetchone()
    return dict(row)


def main():
    stage="approval"
    try:
        # Explicit workflow dispatch is the activation approval. No generic live entrypoint.
        if os.environ.get("APPROVED_PLAN_SHA256")!=APPROVED_DIGEST or os.environ.get("SEA_ARCHIVE_PROJECT_REF")!=PROJECT:
            raise ValueError("Exact validated plan and project required")
        if os.environ.get("GITHUB_EVENT_NAME")!="workflow_dispatch" or os.environ.get("GITHUB_REF")!="refs/heads/phase3/archive-safety-plan-20261202":
            raise ValueError("Unexpected workflow context")
        import psycopg
        from psycopg.rows import dict_row
        started=monotonic()
        stage="connections"
        source_opts,registry_opts=connection_options(os.environ["DATABASE_URL"],PROJECT)
        with psycopg.connect(**source_opts,row_factory=dict_row,prepare_threshold=None) as source, psycopg.connect(
            **registry_opts,row_factory=dict_row,autocommit=True,prepare_threshold=None) as registry:
            campaign.LIVE_ENABLED=True
            campaign.require_target(source,True)
            campaign.require_target(registry,True,registry=True)
            registry.execute("SET statement_timeout='30s'")
            registry.execute("SET lock_timeout='3s'")
            stage="quota"
            now=datetime.now(timezone.utc)
            existing=registry.execute("SELECT * FROM sea_archive_internal.campaign WHERE id=%s",(campaign.CAMPAIGN,)).fetchone()
            if os.environ.get("USAGE_CONFIRMED")=="true":
                usage=parse_usage(os.environ,now)
            elif existing and existing["usage_asof"] is not None:
                usage={"asof":existing["usage_asof"],"period_end":existing["period_end"],
                       "egress_bytes":existing["egress_bytes"],"storage_bytes":existing["storage_bytes"]}
                validate_usage(usage,now)
            else:
                raise ValueError("Confirmed fresh organization usage required")
            expiry=lease_expiry(usage,now,os.environ.get("CAMPAIGN_EXPIRES_AT"))
            stage="ledger"
            ledger=current_ledger()
            stage="plan"
            with campaign.lock(registry,live=True):
                # Disable a leftover authorization before checking a resumed execution.
                if existing:
                    disable(registry)
                else:
                    plan=campaign.build_plan(source)
                    stats=campaign.summary(plan)
                    if stats["plan_sha256"]!=APPROVED_DIGEST or stats["rows"]!=APPROVED_ROWS or stats["batches"]!=APPROVED_BATCHES:
                        raise ValueError("Production inventory changed; approval no longer matches")
                    campaign.persist_plan(registry,plan,APPROVED_DIGEST,expiry,live=True)
                stage="activate"
                activate(registry,APPROVED_DIGEST,usage,expiry,live=True)
                allow_empty_recovery=bool(existing)
                try:
                    # Every bounded cycle commits durable receipts. Refresh Auth and ledger,
                    # release local bundle files, and stop starting work before the lease or job limit.
                    stage="transfer"
                    while True:
                        report=progress(registry)
                        if report["verified_batches"]==APPROVED_BATCHES:
                            reason="complete"
                            break
                        deadline=min(started+MAX_JOB_SECONDS,
                                     monotonic()+(expiry-datetime.now(timezone.utc)).total_seconds()-SAFETY_SECONDS)
                        if monotonic()>=deadline:
                            reason="time_or_usage_boundary"
                            break
                        ledger=current_ledger()
                        storage=login_archive_identity(*(os.environ[n] for n in (
                            "SEA_ARCHIVE_PROJECT_REF","SEA_ARCHIVE_PUBLIC_KEY","SEA_ARCHIVE_EMAIL",
                            "SEA_ARCHIVE_PASSWORD","SEA_ARCHIVE_USER_ID")))
                        with tempfile.TemporaryDirectory() as tmp:
                            result=campaign.run_cycle(source,registry,storage,tmp,ledger,restore_local,live=True,deadline=deadline,allow_empty_recovery=allow_empty_recovery)
                        allow_empty_recovery=False
                        report=progress(registry)
                        print(json.dumps(dict(report,approved_batches=APPROVED_BATCHES,
                              approved_rows=APPROVED_ROWS,source_deleted_rows=0),sort_keys=True),flush=True)
                        if not result["verified_receipts"]:
                            reason="time_or_usage_boundary" if monotonic()>=deadline else "no_progress"
                            break
                    print(json.dumps(dict(progress(registry),reason=reason,
                         source_deleted_rows=0,reclamation_authorized=False,odds_api_calls=0),sort_keys=True),flush=True)
                finally:
                    disable(registry)
            campaign.LIVE_ENABLED=False
    except Exception as exc:
        # Only a known fixed-format HTTP status is safe to disclose.
        match=re.fullmatch(r"Immutable archive upload failed; HTTP ([1-5][0-9]{2}); no deletion authorized",str(exc))
        detail=(" (storage HTTP "+match.group(1)+")") if match else ""
        raise SystemExit("Campaign stopped at "+stage+detail+"; inspect durable journal before retry. No deletion attempted.") from None

if __name__=="__main__":
    main()

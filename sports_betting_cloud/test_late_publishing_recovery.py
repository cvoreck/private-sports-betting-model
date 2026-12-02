"""Offline tests of the actual workflow gate and publisher time filter."""
import ast
import datetime as dt
import io
import json
import os
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
PT = ZoneInfo("America/Los_Angeles")

class LatePublishingRecoveryTests(unittest.TestCase):
    def gate(self, hour, minute=0, manual=False, mode="cached", existing=0,
             previous=None, processed=False, failure=False, month=11,
             attempt="1", ref="refs/heads/main", prior_steps=None, details=False,
             incomplete=False):
        workflow = (ROOT / ".github/workflows/daily-top5.yml").read_text()
        gate = workflow.split("id: gate", 1)[1].split("python - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
        gate = textwrap.dedent(gate)
        now = dt.datetime(2026, month, 28, hour, minute, tzinfo=PT)
        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        psycopg = types.ModuleType("psycopg")
        psycopg.connect = MagicMock()
        conn = psycopg.connect.return_value.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = (existing,)
        def urlopen(req, timeout):
            if failure:
                from urllib.error import URLError
                raise URLError("fixture failure")
            if "/jobs?" in req.full_url:
                payload = {"jobs": [{"steps": prior_steps if prior_steps is not None else
                            [{"name": "Generate predictions", "conclusion": "success" if processed else "skipped"}]}]}
            else:
                payload = {"workflow_runs": previous or []}
                if incomplete:
                    payload["total_count"] = len(previous or []) + 1
            return io.BytesIO(json.dumps(payload).encode())
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "output"
            env = {"EVENT_NAME": "workflow_dispatch" if manual else "schedule",
                   "RUN_MODE": mode, "DATABASE_URL": "mock", "GH_TOKEN": "mock",
                   "GH_REPOSITORY": "test/repo", "GH_WORKFLOW": "daily-top5.yml",
                   "GH_RUN_ID": "10", "GH_RUN_NUMBER": "10", "GH_RUN_ATTEMPT": attempt,
                   "GH_REF": ref, "GITHUB_OUTPUT": str(out)}
            with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, {"psycopg": psycopg}), \
                 patch("datetime.datetime", Clock), patch("urllib.request.urlopen", side_effect=urlopen) as api:
                exec(compile(gate, "daily-top5.yml gate", "exec"), {})
                values = dict(line.split("=", 1) for line in out.read_text().splitlines())
                return (values if details else {k: values[k] for k in ("run","collect")}), psycopg.connect.call_count, api.call_count

    def test_scheduled_window_boundaries_and_dst(self):
        for month in (7, 11):
            for h, m in ((6,0),(7,59),(8,0),(11,59)):
                self.assertEqual(self.gate(h,m,month=month)[0], {"run":"true","collect":"true"})
            for h,m in ((5,59),(12,0),(12,47),(17,0),(23,59)):
                self.assertEqual(self.gate(h,m,month=month), ({"run":"false","collect":"false"},0,0))

    def prior(self):
        return [{"id":9,"run_number":9,"status":"completed","conclusion":"success",
                 "created_at":"2026-11-28T14:15:00Z"}]

    def test_prior_success_still_blocks_even_empty_card(self):
        values, db, api = self.gate(10, previous=self.prior(), processed=True)
        self.assertEqual(values, {"run":"false","collect":"false"})
        self.assertEqual((db,api),(0,2))

    def test_prior_skipped_job_allows_recovery(self):
        values, db, api = self.gate(10, previous=self.prior(), processed=False)
        self.assertEqual(values, {"run":"true","collect":"true"})
        self.assertEqual((db,api),(1,2))

    def test_existing_card_and_unavailable_metadata_fail_closed(self):
        self.assertEqual(self.gate(10,existing=5)[0], {"run":"false","collect":"false"})
        self.assertEqual(self.gate(10,failure=True), ({"run":"false","collect":"false"},0,1))

    def test_manual_cached_unchanged(self):
        self.assertEqual(self.gate(13,manual=True)[0], {"run":"true","collect":"false"})
        self.assertEqual(self.gate(13,manual=True,existing=5)[0], {"run":"false","collect":"false"})
        self.assertEqual(self.gate(13,manual=True,mode="full")[0], {"run":"true","collect":"true"})

    def test_original_github_schedule_exact_six_am_in_both_seasons(self):
        workflow = (ROOT / ".github/workflows/daily-top5.yml").read_text()
        schedule = workflow.split("  schedule:",1)[1].split("\npermissions:",1)[0]
        import re
        self.assertEqual(re.findall(r"- cron: '([^']+)'", schedule),
                         ["0 13 * * *", "0 14 * * *"])
        self.assertNotIn("timezone:", schedule)
        self.assertNotIn("- morning", workflow)
        self.assertNotIn("SPORTS_EDGE_MORNING_TRIGGER", workflow)
        for month, utc_hour in ((7,13),(11,14)):
            utc = dt.datetime(2026,month,28,utc_hour,tzinfo=dt.timezone.utc)
            local = utc.astimezone(PT)
            self.assertEqual((local.hour,local.minute),(6,0))
            self.assertEqual(self.gate(local.hour,local.minute,month=month,details=True)[0],
                             {"run":"true","collect":"true","morning":"true","settle":"true"})
        # Winter's earlier UTC entry is before the publishing window.
        self.assertEqual(self.gate(5,month=11,details=True)[0]["run"],"false")
        # Summer's second UTC entry cannot repeat completed collection.
        self.assertEqual(self.gate(7,month=7,existing=5,details=True)[0]["run"],"false")

    def test_removed_external_mode_and_native_reruns_rejected(self):
        for h,m in ((6,0),(6,15),(12,0),(17,0)):
            self.assertEqual(self.gate(h,m,manual=True,mode="morning",details=True),
                             ({"run":"false","collect":"false","morning":"false","settle":"false"},0,0))
        for kw in ({"attempt":"2"},{"ref":"refs/heads/test"}):
            self.assertEqual(self.gate(6,details=True,**kw),
                             ({"run":"false","collect":"false","morning":"false","settle":"false"},0,0))

    def test_recovery_duplicate_even_later_run_number_and_empty_card(self):
        for event in ("schedule","workflow_dispatch"):
            prior = [dict(self.prior()[0],id=11,run_number=11,event=event)]
            for h,m in ((6,15),(7,15)):
                values,db,api = self.gate(h,m,previous=prior,processed=True,details=True)
                self.assertEqual(values, {"run":"false","collect":"false","morning":"false","settle":"false"})
                self.assertEqual((db,api),(0,2))

    def test_failed_paid_attempt_blocks_second_automatic_collection(self):
        prior = [dict(self.prior()[0],conclusion="failure",event="schedule")]
        steps = [{"name":"Archive historical game, player and market data","conclusion":"failure"},
                 {"name":"Generate predictions","conclusion":"skipped"}]
        self.assertEqual(self.gate(7,15,previous=prior,prior_steps=steps,details=True),
                         ({"run":"false","collect":"false","morning":"false","settle":"false"},0,2))

    def test_failed_settlement_before_collection_can_recover(self):
        prior = [dict(self.prior()[0],conclusion="failure",event="schedule")]
        steps = [{"name":"Settle unresolved picks from previous days (ESPN only)","conclusion":"failure"},
                 {"name":"Archive historical game, player and market data","conclusion":"skipped"},
                 {"name":"Generate predictions","conclusion":"skipped"}]
        self.assertEqual(self.gate(6,15,previous=prior,prior_steps=steps,details=True)[0],
                         {"run":"true","collect":"true","morning":"true","settle":"true"})

    def test_metadata_failure_and_incomplete_listing_keep_settlement(self):
        for kw in ({"failure":True},{"incomplete":True}):
            self.assertEqual(self.gate(6,15,details=True,**kw),
                             ({"run":"false","collect":"false","morning":"false","settle":"true"},0,1))

    def test_existing_card_and_native_delayed_settlement(self):
        self.assertEqual(self.gate(6,15,existing=5,details=True)[0],
                         {"run":"false","collect":"false","morning":"false","settle":"true"})
        self.assertEqual(self.gate(13,details=True),
                         ({"run":"false","collect":"false","morning":"false","settle":"true"},0,0))
        self.assertEqual(self.gate(13,manual=True,mode="cached",details=True)[0]["morning"],"false")

    def test_publication_filter_rejects_elapsed_and_near_start(self):
        source = (ROOT / "sports_betting_cloud/daily_top5.py").read_text()
        node = next(x for x in ast.parse(source).body if isinstance(x, ast.FunctionDef)
                    and x.name == "upcoming_at_publication")
        ns = {"datetime":dt.datetime,"timedelta":dt.timedelta,"PT":PT}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"daily_top5.py","exec"),ns)
        now = dt.datetime(2026,11,28,11,tzinfo=PT)
        rows = [{"start":now+dt.timedelta(minutes=n)} for n in (-5,0,1,2,3,60,900)]
        rows += [{"start":None},{"start":now.replace(tzinfo=None)},{}]
        result = ns["upcoming_at_publication"](rows,now.date(),now)
        self.assertEqual(result,rows[4:6])
        later = now+dt.timedelta(minutes=2)
        self.assertEqual(ns["upcoming_at_publication"](result,now.date(),later),rows[5:6])
        self.assertIn("publish_now = datetime.now(timezone.utc)", source)
        self.assertIn("top = rank_candidates(fresh, today)", source)

"""Offline integration tests of deployed gate and freshness policy."""
import ast
import datetime as dt
import re
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from sea_publisher_gate import gate, PRIMARY, LEGACY, REPOSITORY
from sea_publisher_recovery import quote_current, REQUIRED_STEPS
from sea_guarded_retry import PRIMARY_CRONS, RECOVERY_CRONS

ROOT = Path(__file__).resolve().parents[1]
PT = ZoneInfo("America/Los_Angeles")


class LatePublishingRecoveryTests(unittest.TestCase):
    def fixture(self, hour, minute=0, *, month=11, manual=False, mode="cached",
                existing=False, prior=None, legacy_disabled=True, incomplete=False,
                attempt=1, wrong_actor=False, wrong_sha=False, recovery=False,
                enabled=True, claim=False, prior_settle='skipped', cron=None,
                external=False, probe=False, bad_payload=None, prior_external=False):
        now = dt.datetime(2026, month, 28, hour, minute, tzinfo=PT)
        event = "issue_comment" if external else ("workflow_dispatch" if manual else "schedule")
        current = dict(id=10, head_sha="fixture", head_branch="main", event=event,
                       path=".github/workflows/" + PRIMARY, status="in_progress",
                       run_attempt=attempt, repository={"full_name": REPOSITORY},
                       actor={"login": "cvoreck"}, created_at=now.isoformat())
        env = dict(GH_REPOSITORY=REPOSITORY, GITHUB_REF="refs/heads/main",
                   GH_RUN_ID="10", EVENT_NAME=event, RUN_MODE=mode,
                   SCHEDULE_CRON=cron or (RECOVERY_CRONS if recovery else PRIMARY_CRONS)[now.utcoffset()],
                   SEA_PUBLISHER_RECOVERY_ENABLED='true' if enabled else 'false',
                   GITHUB_SHA="wrong" if wrong_sha else "fixture",
                   GITHUB_RUN_ATTEMPT=str(attempt),
                   GITHUB_ACTOR="other" if wrong_actor else "cvoreck",
                   GITHUB_TRIGGERING_ACTOR="cvoreck")
        calls, reads = [], []
        rows = [current]
        if prior:
            rows.append(dict(current, id=9, status="completed",
                             event='issue_comment' if prior_external else event,
                             created_at=(now-dt.timedelta(minutes=1)).isoformat()))
        payload=dict(action='created',repository={'full_name':REPOSITORY},
                     issue={'number':54,'pull_request':{}},sender={'login':'cvoreck'},
                     comment={'id':1,'user':{'login':'cvoreck'},'author_association':'OWNER',
                              'created_at':now.isoformat(),
                              'body':'SEA_PUBLISHER_PROBE' if probe else 'SEA_PUBLISHER_RUN '+now.date().isoformat()})
        if bad_payload:
            bad_payload(payload)
        def fetch(path):
            calls.append(path)
            if path == "/actions/runs/10":
                return current
            if path == "/actions/workflows/" + LEGACY:
                return {"state": "disabled_manually" if legacy_disabled else "active"}
            if path.startswith("/actions/workflows/" + PRIMARY + "/runs?per_page=50&event="):
                event_filter=path.split('&event=')[1].split('&')[0]
                selected=[row for row in rows if row['event']==event_filter]
                return {"workflow_runs": selected, "total_count": len(selected) + int(incomplete)}
            if path == "/actions/workflows/" + LEGACY + "/runs?per_page=50":
                return {"workflow_runs": [], "total_count": 0}
            if path == "/actions/runs/9/jobs?filter=all&per_page=100":
                steps = [{"name": name, "conclusion": status}
                         for name, status in zip(REQUIRED_STEPS, prior)]
                steps.append(dict(name='Settle unresolved picks from previous days (ESPN only)', conclusion=prior_settle))
                return {"total_count": 1, "jobs": [
                    {"name": "publish", "status": "completed", "steps": steps}]}
            raise AssertionError(path)
        def card(day):
            reads.append(day)
            return existing
        return gate(now, env, fetch, card, lambda _: claim, payload if external else None), reads, calls

    def assert_flags(self, actual, run, collect, optional):
        self.assertEqual({k: actual[k] for k in ("run", "collect", "optional")},
                         dict(run=run, collect=collect, optional=optional))

    def test_independent_owner_signal_at_six_and_probe_no_io(self):
        d,reads,calls=self.fixture(6,0,external=True)
        self.assert_flags(d,True,True,False)
        self.assertEqual(d['reason'],'GUARDED_EXTERNAL:FIRST_COLLECTION')
        self.assertTrue(d['settle'])
        self.assertEqual(len(reads),1)
        d,reads,calls=self.fixture(10,0,external=True,probe=True)
        self.assertEqual(d['reason'],'EXTERNAL_TRANSPORT_PROBE')
        self.assert_flags(d,False,False,False)
        self.assertEqual(reads,[])
        self.assertEqual(calls,['/actions/runs/10'])

    def test_external_signal_wrong_identity_date_thread_or_action_refused(self):
        bad=[lambda p:p.update(action='edited'),
             lambda p:p['issue'].update(number=27),
             lambda p:p['issue'].pop('pull_request'),
             lambda p:p['sender'].update(login='other'),
             lambda p:p['comment']['user'].update(login='other'),
             lambda p:p['comment'].update(author_association='CONTRIBUTOR'),
             lambda p:p['comment'].update(body='SEA_PUBLISHER_RUN 2026-01-01'),
             lambda p:p['comment'].update(body='SEA_PUBLISHER_RUN 2026-11-28; arbitrary'),
             lambda p:p['comment'].update(created_at='2026-11-27T14:00:00Z')]
        for mutate in bad:
            d,reads,calls=self.fixture(6,0,external=True,bad_payload=mutate)
            self.assert_flags(d,False,False,False)
            self.assertEqual(d['reason'],'UNAUTHORIZED_CONTROL_SIGNAL')
            self.assertEqual((reads,calls),([],[]))
        self.assert_flags(self.fixture(6,0,external=True,wrong_actor=True)[0],False,False,False)
        self.assert_flags(self.fixture(5,59,external=True)[0],False,False,False)

    def test_external_and_cron_share_same_day_duplicate_guards(self):
        for kw in (dict(claim=True),dict(existing=True),dict(prior=('success','success','success')),dict(prior=('failure','skipped','skipped'))):
            self.assert_flags(self.fixture(7,0,external=True,**kw)[0],False,False,False)
        self.assert_flags(self.fixture(7,0,prior=('success','success','success'),prior_external=True)[0],False,False,False)
        self.assert_flags(self.fixture(7,0,prior=('skipped','skipped','skipped'),prior_external=True)[0],True,True,False)

    def test_scheduled_window_boundaries_and_dst(self):
        for month in (7, 11):
            for h, m in ((6,7),(7,59)):
                self.assert_flags(self.fixture(h,m,month=month)[0], True, True, False)
            self.assert_flags(self.fixture(6,0,month=month)[0], False, False, False)
            for h,m in ((8,0),(12,47),(17,59)):
                self.assert_flags(self.fixture(h,m,month=month)[0], True, True, False)
            for h,m in ((5,59),(18,0),(23,59)):
                d, reads, calls = self.fixture(h,m,month=month)
                self.assert_flags(d, False, False, False)
                self.assertEqual(reads, [])
                self.assertLessEqual(len(calls), 1)

    def test_prior_success_blocks_even_empty_card(self):
        for h in (6,7,12):
            d, reads, _ = self.fixture(h,15,prior=("success","success","success"))
            self.assert_flags(d, False, False, False)
            self.assertEqual(reads, [])

    def test_prior_skipped_job_allows_recovery(self):
        d, reads, _ = self.fixture(7, prior=("skipped","skipped","skipped"))
        self.assert_flags(d, True, True, False)
        self.assertEqual(len(reads), 1)

    def test_scheduled_prior_spend_refuses_automatic_replay(self):
        for status in ("success", "failure", "cancelled"):
            d, _, _ = self.fixture(7, prior=(status,"skipped","skipped"))
            self.assert_flags(d, False, False, False)

    def test_existing_card_and_unavailable_metadata_fail_closed(self):
        self.assert_flags(self.fixture(7, existing=True)[0], False, False, False)
        for kw in ({"legacy_disabled":False}, {"incomplete":True}, {"attempt":2},
                   {"wrong_sha":True}):
            with self.assertRaises(ValueError):
                self.fixture(7, **kw)

    def test_manual_cached_and_full_use_same_spend_gate(self):
        for h in (7,13):
            self.assert_flags(self.fixture(h,manual=True)[0], True, False, False)
            self.assert_flags(self.fixture(h,manual=True,mode="full")[0], True, True, False)
            self.assert_flags(self.fixture(h,manual=True,mode="full",
                              prior=("failure","skipped","skipped"))[0], True, False, False)
            self.assert_flags(self.fixture(h,manual=True,existing=True)[0], False, False, False)
        with self.assertRaises(ValueError):
            self.fixture(7,manual=True,wrong_actor=True)

    def test_explicit_utc_slots_keep_pacific_times(self):
        workflow = (ROOT / ".github/workflows/daily-top5.yml").read_text()
        schedule = workflow.split("  schedule:",1)[1].split("\npermissions:",1)[0]
        self.assertEqual(re.findall(r"- cron: '([^']+)'", schedule), ["7 13 * * *", "7 14 * * *", "37 14 * * *", "37 15 * * *"])
        self.assertEqual(re.findall(r"timezone: '([^']+)'", schedule), [])
        self.assertIn("run: python sports_betting_cloud/sea_publisher_gate.py", workflow)
        for month, utc_hour in ((7,13),(11,14)):
            utc = dt.datetime(2026,month,28,utc_hour,7,tzinfo=dt.timezone.utc)
            local = utc.astimezone(PT)
            self.assertEqual((local.hour,local.minute),(6,7))
            self.assert_flags(self.fixture(local.hour,local.minute,month=month)[0],
                              True, True, False)

    def test_inactive_season_no_io_and_observed_evening_miss(self):
        for month, cron in ((7,'7 14 * * *'),(11,'7 13 * * *')):
            d,reads,calls=self.fixture(7,7,month=month,cron=cron)
            self.assertEqual(d['reason'],'INACTIVE_SEASON')
            self.assertFalse(d['run'])
            self.assertEqual((reads,calls),([],[]))
        d,reads,calls=self.fixture(21,0,month=12,cron='7 14 * * *')
        self.assertEqual(d['reason'],'MISSED_WINDOW')
        self.assertFalse(d['run'])
        self.assertEqual(reads,[])
    def test_settlement_requires_explicit_gate(self):
        workflow = (ROOT / ".github/workflows/daily-top5.yml").read_text()
        settle = workflow.split("- name: Settle unresolved picks from previous days (ESPN only)",1)[1].split("- name:",1)[0]
        self.assertIn("if: steps.gate.outputs.settle == 'true'", settle)
        self.assertIn("run: python sports_betting_cloud/settle_picks.py", settle)

    def test_recovery_enable_time_and_durable_claim(self):
        self.assert_flags(self.fixture(7,36,recovery=True)[0],False,False,False)
        self.assert_flags(self.fixture(7,37,recovery=True,enabled=False)[0],False,False,False)
        d=self.fixture(7,37,recovery=True)[0]
        self.assert_flags(d,True,True,False)
        self.assertTrue(d['settle'])
        self.assert_flags(self.fixture(7,37,recovery=True,claim=True)[0],False,False,False)
        self.assert_flags(self.fixture(8,0,claim=True)[0],False,False,False)

    def test_recovery_never_repeats_prior_settlement_or_failed_publish(self):
        d=self.fixture(7,37,recovery=True,prior=('skipped','skipped','skipped'),prior_settle='failure')[0]
        self.assert_flags(d,True,True,False)
        self.assertFalse(d['settle'])
        self.assert_flags(self.fixture(7,37,recovery=True,prior=('skipped','skipped','failure'))[0],False,False,False)

    def test_publication_filter_rejects_elapsed_near_start_and_stale(self):
        source = (ROOT / "sports_betting_cloud/daily_top5.py").read_text()
        node = next(x for x in ast.parse(source).body if isinstance(x, ast.FunctionDef)
                    and x.name == "upcoming_at_publication")
        ns = {"datetime":dt.datetime,"timedelta":dt.timedelta,"PT":PT,
              "quote_current":quote_current}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"daily_top5.py","exec"),ns)
        now = dt.datetime(2026,11,28,11,tzinfo=PT)
        provenance = dict(odds_source="The Odds API",quote_at=now,
                          snapshot_at=now,prediction_at=now)
        rows = [dict(provenance,start=now+dt.timedelta(minutes=n))
                for n in (-5,0,1,2,3,60,900)]
        rows += [{"start":None},{"start":now.replace(tzinfo=None)}, {},
                 {"start":now+dt.timedelta(hours=1)},
                 dict(provenance,start=now+dt.timedelta(hours=1),
                      quote_at=now-dt.timedelta(minutes=14))]
        result = ns["upcoming_at_publication"](rows,now.date(),now)
        self.assertEqual(result,rows[4:6])
        later = now+dt.timedelta(minutes=2)
        self.assertEqual(ns["upcoming_at_publication"](result,now.date(),later),rows[5:6])
        self.assertIn("publish_now = datetime.now(timezone.utc)", source)
        self.assertIn("top = rank_candidates(fresh, today)", source)

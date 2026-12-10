import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from sea_guarded_retry import *

class Tests(unittest.TestCase):
    def setUp(self):
        self.d = dict(run=True, collect=True, optional=True, reason='MORNING:FULL_ALLOWED')
        self.current = {'id':'2','status':'in_progress'}
        self.prior = {'id':'1','status':'completed','_workflow':'primary'}
        self.jobs = {'1':[{'steps':[{'name':n,'conclusion':'skipped'} for n in (COLLECTION,PUBLISH,SETTLEMENT)]}]}
    def run_gate(self, kind='recovery', rows=None, jobs=None, card=False, claim=False, decision=None):
        return guarded_schedule(decision or self.d,kind,rows if rows is not None else [self.current],jobs if jobs is not None else {},'2','2026-12-09',lambda _:card,lambda _:claim)
    def test_missing_primary(self):
        x=self.run_gate(); self.assertTrue(x['collect'] and x['run'] and x['settle']); self.assertFalse(x['optional'])
    def test_primary(self): self.assertTrue(self.run_gate('primary')['run'])
    def test_existing_card_even_zero_pick(self): self.assertFalse(self.run_gate(card=True)['run'])
    def test_existing_claim(self): self.assertFalse(self.run_gate(claim=True)['collect'])
    def test_uncertain_card(self): self.assertFalse(self.run_gate(card=None)['run'])
    def test_uncertain_claim(self): self.assertFalse(self.run_gate(claim=None)['run'])
    def test_cached_only_refused(self): self.assertFalse(self.run_gate(decision=dict(self.d,collect=False))['run'])
    def test_prior_skipped_all(self): self.assertTrue(self.run_gate(rows=[self.prior,self.current],jobs=self.jobs)['collect'])
    def test_prior_settlement(self):
        self.jobs['1'][0]['steps'][2]['conclusion']='success'; x=self.run_gate(rows=[self.prior,self.current],jobs=self.jobs); self.assertTrue(x['collect']); self.assertFalse(x['settle'])
    def test_prior_failed_collection(self):
        self.jobs['1'][0]['steps'][0]['conclusion']='failure'; self.assertFalse(self.run_gate(rows=[self.prior,self.current],jobs=self.jobs)['collect'])
    def test_prior_failed_publish(self):
        self.jobs['1'][0]['steps'][1]['conclusion']='failure'; self.assertFalse(self.run_gate(rows=[self.prior,self.current],jobs=self.jobs)['run'])
    def test_missing_steps(self):
        self.jobs['1'][0]['steps'].pop(); self.assertFalse(self.run_gate(rows=[self.prior,self.current],jobs=self.jobs)['run'])
    def test_skipped_job_no_executed_steps(self):
        jobs={'1':[dict(name='publish',status='completed',conclusion='skipped',steps=[])]}
        self.assertTrue(self.run_gate(rows=[self.prior,self.current],jobs=jobs)['collect'])
        jobs['1'][0]['steps']=[dict(name='unexpected',conclusion='success')]
        self.assertFalse(self.run_gate(rows=[self.prior,self.current],jobs=jobs)['run'])
    def test_prior_running(self): self.assertFalse(self.run_gate(rows=[dict(self.prior,status='in_progress'),self.current])['run'])
    def test_queued_unstarted(self): self.assertTrue(self.run_gate(rows=[dict(self.prior,status='queued',run_attempt=1),self.current])['run'])
    def test_queued_uncertain(self): self.assertFalse(self.run_gate(rows=[dict(self.prior,status='queued',run_attempt=2),self.current])['run'])
    def test_disabled_recovery(self): self.assertIsNone(schedule_kind({'SCHEDULE_CRON':RECOVERY_CRONS[timedelta(hours=-8)]},datetime(2026,12,9,7,37,tzinfo=ZoneInfo('America/Los_Angeles'))))
    def test_recovery_boundary(self):
        e={'SCHEDULE_CRON':RECOVERY_CRONS[timedelta(hours=-8)],'SEA_PUBLISHER_RECOVERY_ENABLED':'true'}; z=ZoneInfo('America/Los_Angeles'); self.assertIsNone(schedule_kind(e,datetime(2026,12,9,7,36,tzinfo=z))); self.assertEqual(schedule_kind(e,datetime(2026,12,9,7,37,tzinfo=z)),'recovery')
    def test_primary_boundary(self):
        e={'SCHEDULE_CRON':PRIMARY_CRONS[timedelta(hours=-7)]}; z=ZoneInfo('America/Los_Angeles'); self.assertIsNone(schedule_kind(e,datetime(2026,7,9,6,6,tzinfo=z))); self.assertEqual(schedule_kind(e,datetime(2026,7,9,6,7,tzinfo=z)),'primary')
    def test_both_seasonal_slots_and_dst_transition(self):
        z=ZoneInfo('America/Los_Angeles')
        for month, day, offset in ((3,7,-8),(3,8,-7),(7,9,-7),(11,1,-8),(12,10,-8)):
            local=datetime(2026,month,day,6,7,tzinfo=z)
            self.assertEqual(local.utcoffset(),timedelta(hours=offset))
            for hours in (-8,-7):
                env={'SCHEDULE_CRON':PRIMARY_CRONS[timedelta(hours=hours)]}
                self.assertEqual(schedule_slot(env,local),('primary','ACTIVE') if hours==offset else (None,'INACTIVE_SEASON'))
            local=local.replace(hour=7,minute=37)
            for hours in (-8,-7):
                env={'SCHEDULE_CRON':RECOVERY_CRONS[timedelta(hours=hours)],'SEA_PUBLISHER_RECOVERY_ENABLED':'true'}
                self.assertEqual(schedule_slot(env,local),('recovery','ACTIVE') if hours==offset else (None,'INACTIVE_SEASON'))
    def test_unexpected_refusals_fail_but_expected_noops_do_not(self):
        for reason in ('MISSED_WINDOW','SCHEDULE_TOO_EARLY','UNKNOWN_SCHEDULE','GATE_UNVERIFIED','GATE_EXPIRED'):
            self.assertTrue(unexpected_refusal(reason))
        for reason in ('INACTIVE_SEASON','RECOVERY_DISABLED','CARD_RECEIPT_EXISTS_OR_UNCERTAIN','COLLECTION_CLAIM_EXISTS_OR_UNCERTAIN'):
            self.assertFalse(unexpected_refusal(reason))
    def test_unknown_trigger(self): self.assertIsNone(schedule_kind({'SCHEDULE_CRON':'0 8 * * *'},datetime(2026,12,9,9,tzinfo=ZoneInfo('America/Los_Angeles'))))
    def test_gate_failed(self): self.assertFalse(self.run_gate(decision=dict(self.d,run=False))['settle'])
    def test_database_error(self):
        def bad(_): raise TimeoutError('unavailable')
        with self.assertRaises(TimeoutError): guarded_schedule(self.d,'recovery',[self.current],{},'2','2026-12-09',bad,lambda _:False)

if __name__=='__main__':unittest.main()

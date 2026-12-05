"""Protected runtime diagnosis: public recorded metadata; synthetic secret only."""
import copy
import datetime as dt
import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import propline_live_runner as live
import propline_preflight as pre
import test_propline_independent as ind

NOW=dt.datetime.fromisoformat('2026-12-05T22:43:20.365620+00:00')
DAY=dt.date(2026,12,5)
SHA='2a9ab9fde1521c86a3068326894a3e3d424b4ea4'
RUN='47572839620'
COMMENT='SEA_NHL_SHADOW_V3 2026-12-05 '+SHA+' '+RUN+' 2026-12-05 1000 0 2026-12-05T22:41:42Z EXISTING_INPUT_SECRET FREE_NO_OVERAGE RESOURCES_OK OTHER_CLIENTS_CONTROLLED'
META=dict(id=int(RUN),head_sha=SHA,head_branch='main',event='workflow_dispatch',
    run_attempt=1,status='completed',path='.github/workflows/propline-live-shadow.yml',
    head_repository=dict(full_name='cvoreck/private-sports-betting-model',private=False),
    repository=dict(full_name='cvoreck/private-sports-betting-model',private=False),
    actor=dict(id=348980818,login='cvoreck'),triggering_actor=dict(id=348980818,login='cvoreck'))
REVIEW=[dict(state='approved',user=dict(id=348980818,login='cvoreck'),
             comment=COMMENT,environments=[dict(name='sea-propline-shadow')])]

class TestRuntimeDiagnostics(unittest.TestCase):
    def setUp(self):
        self.case=ind.TestIndependent()
        self.case.setUp()
        self.env=self.case.env
        self.env.update(GITHUB_SHA=SHA,GITHUB_WORKFLOW_SHA=SHA,GITHUB_RUN_ID=RUN,
                        SEA_NHL_SHADOW_MODE='diagnostic')
        self.meta=copy.deepcopy(META)
        # The historical in-flight response was not logged. Reconstruct only status.
        self.meta['status']='in_progress'
        self.review=copy.deepcopy(REVIEW)
        self.review[0]['comment']=COMMENT.replace('SEA_NHL_SHADOW_V3','SEA_NHL_SHADOW_DIAG_V3',1)
        self.get=Mock(side_effect=lambda path,token: self.review if path.endswith('/approvals') else self.meta)
        self.bundle=ind.research_bundle(dt.datetime.fromisoformat('2026-12-05T04:52:48+00:00'),DAY)
        self.bind()

    def bind(self):
        self.env['SEA_NHL_SHADOW_INPUT_JSON']=json.dumps(self.bundle,separators=(',',':'))

    def run_it(self):
        return live.execute(self.env,clock=lambda:NOW,get=self.get,
                            board_fetch=self.case.board,transport=self.case.transport)

    def no_sports(self):
        self.case.board.assert_not_called()
        self.case.transport.assert_not_called()

    def stopped(self,stage):
        with self.assertRaises(live.StageFailure) as cm:
            self.run_it()
        self.assertEqual(cm.exception.stage,stage)
        self.no_sports()

    def test_recorded_review_replay_and_completed_refusal(self):
        ctx=live.context_from_env(self.env)
        digest='a'*64
        # Actual completed metadata cannot authorize. In-flight reconstruction
        # changes only status and uses a synthetic digest, never the real secret.
        with self.assertRaises(live.StageFailure) as cm:
            live.exact_review(ctx,META,REVIEW,NOW,digest,DAY,reuse=True)
        self.assertEqual(cm.exception.stage,'RUN_METADATA')
        approval,quota=live.exact_review(ctx,self.meta,REVIEW,NOW,digest,DAY,reuse=True)
        self.assertTrue(approval.research_only)
        self.assertEqual(quota[:2],(1000,0))
        self.assertAlmostEqual((NOW-quota[2]).total_seconds(),98.36562)
        self.no_sports()

    def test_previous_expired_observation_replay(self):
        ctx=live.context_from_env(self.env)
        meta=dict(self.meta,id=47570519700)
        ctx=pre.Context(ctx.repository,ctx.workflow,ctx.environment,ctx.commit,'47570519700',ctx.event,1)
        review=copy.deepcopy(REVIEW)
        review[0]['comment']=COMMENT.replace(RUN,'47570519700').replace('22:41:42Z','21:19:46Z')
        with self.assertRaises(live.StageFailure) as cm:
            live.exact_review(ctx,meta,review,dt.datetime.fromisoformat('2026-12-05T21:25:27.526440+00:00'),
                              'a'*64,DAY,reuse=True)
        self.assertEqual(cm.exception.stage,'REVIEW_QUOTA')

    def test_diagnostic_validates_same_handoff_and_never_calls_sports(self):
        result=self.run_it()
        raw=self.env['SEA_NHL_SHADOW_INPUT_JSON'].encode()
        self.assertEqual(result['status'],'diagnostic_validated')
        self.assertEqual(result['input_sha256'],hashlib.sha256(raw).hexdigest())
        self.assertEqual(result['input_bytes'],len(raw))
        self.assertEqual(result['input_age_seconds'],int((NOW-dt.datetime.fromisoformat(self.bundle['exported_at'])).total_seconds()))
        self.assertEqual((result['espn_requests'],result['requests'],result['quota_before']),(0,0,1000))
        self.assertFalse(result['model_promoted'])
        self.assertIsNone(result['coverage_gaps'])
        self.assertNotIn('fixture-only',json.dumps(result))
        self.assertEqual(self.get.call_count,2)
        self.no_sports()

    def test_invalid_mode(self):
        self.env['SEA_NHL_SHADOW_MODE']='bad'
        self.stopped('MODE')
        self.get.assert_not_called()

    def test_runtime_identity(self):
        self.env['GITHUB_RUN_ATTEMPT']='2'
        self.stopped('RUNTIME_CONTEXT')
        self.get.assert_not_called()

    def test_missing_and_oversize_input(self):
        for raw in ('','x'*(live.MAX_HANDOFF+1)):
            self.env['SEA_NHL_SHADOW_INPUT_JSON']=raw
            self.stopped('INPUT_SIZE')
        self.get.assert_not_called()

    def test_malformed_and_duplicate_json(self):
        for raw in ('{','{"source":"a","source":"b"}','{"x":NaN}'):
            self.env['SEA_NHL_SHADOW_INPUT_JSON']=raw
            self.stopped('INPUT_JSON')
        self.get.assert_not_called()

    def test_wrong_source(self):
        self.env['SEA_NHL_SHADOW_INPUT_JSON']='{"source":"other"}'
        self.stopped('INPUT_SOURCE')
        self.get.assert_not_called()

    def test_missing_credentials(self):
        for key in ('SEA_NHL_SHADOW_KEY','SEA_SHADOW_GH_TOKEN'):
            old=self.env[key];self.env[key]=''
            self.stopped('CREDENTIAL_PRESENCE')
            self.env[key]=old
        self.get.assert_not_called()

    def test_wrong_target(self):
        self.bundle['target_day']='2026-12-07';self.bind()
        self.stopped('INPUT_TARGET')

    def test_metadata_read_failure(self):
        self.get.side_effect=OSError('private fixture not to log')
        self.stopped('GITHUB_RUN_READ')

    def test_approval_read_failure(self):
        self.get.side_effect=[self.meta,OSError('private fixture not to log')]
        self.stopped('GITHUB_APPROVALS_READ')

    def test_http_failure_categories(self):
        for suffix,stage in (('','GITHUB_RUN_READ'),('/approvals','GITHUB_APPROVALS_READ')):
            for status in (401,403,404,429,503):
                factory=Mock()
                factory.return_value.getresponse.return_value.status=status
                with self.assertRaises(live.StageFailure) as cm:
                    live.github_get('/repos/'+pre.REPOSITORY+'/actions/runs/'+RUN+suffix,'fixture-only',factory=factory)
                self.assertEqual(cm.exception.stage,stage+'_HTTP_'+(str(status) if status!=503 else 'OTHER'))
                factory.return_value.request.assert_called_once()
                factory.return_value.close.assert_called_once()

    def test_metadata_mismatch(self):
        self.meta['head_sha']='b'*40
        self.stopped('RUN_METADATA')

    def test_wrong_reviewer(self):
        self.review[0]['user']['id']=0
        self.stopped('REVIEW_IDENTITY')

    def test_missing_review(self):
        self.review.clear()
        self.stopped('REVIEW_IDENTITY')

    def test_live_comment_cannot_authorize_diagnostic(self):
        self.review[0]['comment']=COMMENT
        self.stopped('REVIEW_COMMENT')

    def test_diagnostic_comment_cannot_authorize_live(self):
        self.env['SEA_NHL_SHADOW_MODE']='live'
        self.stopped('REVIEW_COMMENT')

    def test_wrong_run(self):
        self.review[0]['comment']=self.review[0]['comment'].replace(RUN,'999')
        self.stopped('REVIEW_COMMENT')

    def test_stale_quota(self):
        self.review[0]['comment']=self.review[0]['comment'].replace('22:41:42Z','22:30:00Z')
        self.stopped('REVIEW_QUOTA')

    def test_insufficient_quota(self):
        self.review[0]['comment']=self.review[0]['comment'].replace('1000 0','1000 898')
        self.stopped('REVIEW_QUOTA')

    def test_expired_historical(self):
        self.bundle['exported_at']=(NOW-dt.timedelta(hours=24,seconds=1)).isoformat()
        self.bind();self.stopped('HANDOFF_AGE')

    def test_inconsistent_cache(self):
        self.bundle['cache_present']=True
        self.bind();self.stopped('HANDOFF_CACHE')

    def test_no_history(self):
        self.bundle['history']=[]
        self.bind();self.stopped('HANDOFF_HISTORY')

    def test_invalid_candidate(self):
        self.bundle['model']['coefficients']['weights']=[]
        self.bind();self.stopped('HANDOFF_MODEL')

    def test_sanitized_main_output(self):
        for exc,stage in ((live.StageFailure('GITHUB_APPROVALS_READ_HTTP_403'),'GITHUB_APPROVALS_READ_HTTP_403'),
                          (ValueError('private fixture not to log'),'UNCLASSIFIED')):
            with patch.object(live,'execute',side_effect=exc),redirect_stdout(io.StringIO()) as out:
                self.assertEqual(live.main(),2)
            self.assertEqual(out.getvalue(),'SEA_SHADOW_STOP stage='+stage+'; do not rerun\n')

if __name__=='__main__':
    unittest.main()

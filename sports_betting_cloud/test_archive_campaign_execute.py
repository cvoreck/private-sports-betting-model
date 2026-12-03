import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock,patch
from archive_bundle import stage_bundle,encode_row
from test_archive_bundle import example
from datetime import datetime,timezone,timedelta
from archive_campaign_execute import lease_expiry,check_budget,APPROVED_DIGEST,APPROVED_BATCHES,APPROVED_ROWS
import archive_campaign as campaign

NOW=datetime(2026,12,3,18,tzinfo=timezone.utc)
USAGE=dict(asof=NOW-timedelta(hours=1),period_end=NOW+timedelta(days=24),
           egress_bytes=1_200_000_000,storage_bytes=20_000_000)

class CampaignExecutionTests(unittest.TestCase):
    def test_lease_is_bounded(self):
        self.assertEqual(lease_expiry(USAGE,NOW),NOW+timedelta(hours=6))
        self.assertEqual(lease_expiry(USAGE,NOW,(NOW+timedelta(hours=1)).isoformat()),NOW+timedelta(hours=1))
        with self.assertRaises(ValueError):
            lease_expiry(dict(USAGE,asof=NOW-timedelta(hours=23,minutes=55)),NOW)
        with self.assertRaises(ValueError):
            lease_expiry(USAGE,NOW,"2026-12-03T19:00:00")

    def test_full_remaining_budget(self):
        prior=dict(egress=9_144_078,storage=2_448_026)
        batches=[{"raw_bytes":1_000_000} for _ in range(650)]
        check_budget(USAGE,prior,batches)
        with self.assertRaises(ValueError):
            check_budget(dict(USAGE,egress_bytes=3_999_999_999),prior,batches)
        with self.assertRaises(ValueError):
            check_budget(dict(USAGE,storage_bytes=799_999_999),prior,batches)

    def test_exact_validated_plan_scope(self):
        self.assertEqual(len(APPROVED_DIGEST),64)
        self.assertEqual(APPROVED_BATCHES,653)
        self.assertEqual(APPROVED_ROWS,35787)
        self.assertFalse(campaign.LIVE_ENABLED)

class EmptyCheckpointRecoveryTests(unittest.TestCase):
    def check_recovery(self, *, changed=False, existing_objects=0):
        source,registry,storage=MagicMock(),MagicMock(),MagicMock()
        raw=encode_row(example())
        with TemporaryDirectory() as tmp:
            path=Path(tmp)
            digest=stage_bundle([raw],path/"original")
            manifest=(path/"original"/"manifest.json").stat().st_size
            gzip=(path/"original"/"rows.jsonl.gz").stat().st_size
            p=dict(state="prepared",manifest_sha256=digest,run_id="test",approved_ids=[1],
                   raw_bytes=len(raw),manifest_bytes=manifest,gzip_bytes=gzip,object_bytes=manifest+gzip)
            registry.execute.return_value.fetchone.side_effect=[
                {"n":existing_objects},{"usage_asof":USAGE["asof"],"period_end":USAGE["period_end"],
                   "reserved_storage":manifest+gzip},{"n":0}]
            storage.put_verified_bundle.return_value=dict(authenticated_readback_verified=True,
                database_restore_verified=True,public_url_denied=True,prefix="v1/"+digest+"/",object_bytes=manifest+gzip)
            with patch("archive_bulk_safety.read_batch",return_value=[raw.replace(b"99",b"98") if changed else raw]), \
                 patch("archive_campaign.reserve") as reserve,patch("archive_campaign.current_usage"), \
                 patch("archive_campaign.finalize",return_value=digest) as finalize:
                if changed or existing_objects:
                    with self.assertRaises(ValueError):
                        campaign.recover_empty_checkpoint(source,registry,storage,p,path/"retry",USAGE,MagicMock())
                    storage.put_verified_bundle.assert_not_called()
                    finalize.assert_not_called()
                else:
                    self.assertEqual(campaign.recover_empty_checkpoint(source,registry,storage,p,path/"retry",USAGE,MagicMock()),digest)
                    storage.put_verified_bundle.assert_called_once()
                    finalize.assert_called_once()
                    reserve.assert_called_once()
                    self.assertEqual((path/"retry"/"rows.jsonl.gz").read_bytes(),(path/"original"/"rows.jsonl.gz").read_bytes())

    def test_exact_empty_reconstruction(self):
        self.check_recovery()
    def test_changed_source_rejected(self):
        self.check_recovery(changed=True)
    def test_existing_object_rejected(self):
        self.check_recovery(existing_objects=1)

if __name__=="__main__":
    unittest.main()

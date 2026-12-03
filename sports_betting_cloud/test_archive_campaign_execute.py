import unittest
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

if __name__=="__main__":
    unittest.main()

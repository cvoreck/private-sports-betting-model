import unittest
from datetime import datetime,timezone,timedelta
from unittest.mock import MagicMock,patch
from archive_campaign import (fingerprint,summary,normalize,require_target,refresh_usage,
                               MAX_BATCHES,MAX_RUN_RAW,LIVE_ENABLED)

class CampaignTests(unittest.TestCase):
    def test_plan_hash_preserves_order_and_exact_sizes(self):
        p=[{"ids":[1,2],"raw_bytes":100},{"ids":[3],"raw_bytes":200}]
        self.assertEqual(fingerprint(p),fingerprint(p))
        self.assertNotEqual(fingerprint(p),fingerprint(p[::-1]))
        self.assertNotEqual(fingerprint(p),fingerprint([dict(p[0],raw_bytes=101),p[1]]))
    def test_duplicate_and_oversize_rejected(self):
        for batches in ([{"ids":[1,1],"raw_bytes":1}],
                        [{"ids":[1],"raw_bytes":1000001}],
                        [{"ids":[3749],"raw_bytes":1}],
                        [{"ids":[2,1],"raw_bytes":1}],
                        [{"ids":[1],"raw_bytes":1},{"ids":[1],"raw_bytes":1}]):
            with self.assertRaises(ValueError):
                normalize(batches)
    def test_twenty_batch_capacity(self):
        p=[{"ids":[i],"raw_bytes":1000000} for i in range(1,22)]
        stats=summary(p)
        self.assertEqual(MAX_BATCHES,20)
        self.assertEqual(MAX_RUN_RAW,20000000)
        self.assertEqual(stats["minimum_runs_at_twenty_batches"],2)
        self.assertEqual(stats["reserved_egress_bytes"],73500000)
    def test_production_hard_gate(self):
        self.assertFalse(LIVE_ENABLED)
        with self.assertRaises(RuntimeError):
            require_target(MagicMock(),True)
    def test_old_snapshot_cannot_refresh(self):
        now=datetime.now(timezone.utc)
        registry=MagicMock()
        registry.execute.return_value.fetchone.return_value={"usage_asof":now-timedelta(hours=1),
            "period_end":now+timedelta(days=1),"egress_bytes":100,"storage_bytes":100}
        with patch("archive_campaign.lock"):
            with self.assertRaises(ValueError):
                refresh_usage(registry,{"asof":now-timedelta(hours=2),"period_end":now+timedelta(days=1),
                    "egress_bytes":100,"storage_bytes":100})
            with self.assertRaises(ValueError):
                refresh_usage(registry,{"asof":now,"period_end":now+timedelta(days=1),
                    "egress_bytes":99,"storage_bytes":100})

if __name__=="__main__":
    unittest.main()

import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from passport_workbuddy import nearest_expiring, split_balance  # noqa: E402


class BalanceSplitTest(unittest.TestCase):
    def test_splits_plan_and_reward_credits(self):
        accounts = [
            {
                "PackageName": "Buddy AI个人体验版",
                "SubProductName": "腾讯云代码助手 (IDE)",
                "CycleCapacityRemainPrecise": 13.65,
                "CycleCapacitySizePrecise": 500,
                "AccountAttributes": [{"Key": "payerType", "Value": "0"}],
            },
            {
                "PackageName": "Buddy AI个人国内运营裂变包",
                "SubProductName": "腾讯云代码助手 (IDE) - 赠送包",
                "CycleCapacityRemainPrecise": 100,
                "CycleCapacitySizePrecise": 100,
                "AccountAttributes": [{"Key": "grantSource", "Value": "daily_checkin"}],
            },
            {
                "PackageName": "Buddy AI个人国内运营裂变包",
                "SubProductName": "腾讯云代码助手 (IDE) - 赠送包",
                "CycleCapacityRemainPrecise": 150,
                "CycleCapacitySizePrecise": 150,
                "AccountAttributes": [{"Key": "grantSource", "Value": "redemption_28d"}],
            },
        ]
        got = split_balance(accounts)
        self.assertEqual(got["base_remain"], 13.65)
        self.assertEqual(got["base_total"], 500)
        self.assertEqual(got["bonus_remain"], 250)
        self.assertEqual(got["bonus_total"], 250)
        # The split always adds up to the legacy total.
        self.assertEqual(got["remain"], got["base_remain"] + got["bonus_remain"])
        self.assertEqual(got["total"], got["base_total"] + got["bonus_total"])

    def test_gift_package_without_attributes_is_reward(self):
        accounts = [{
            "PackageName": "Buddy AI个人拉新权益包",
            "SubProductName": "腾讯云代码助手 (IDE) - 赠送包",
            "CycleCapacityRemainPrecise": 8,
            "CycleCapacitySizePrecise": 8,
            "AccountAttributes": None,
        }]
        got = split_balance(accounts)
        self.assertEqual(got["base_remain"], 0)
        self.assertEqual(got["bonus_remain"], 8)
        self.assertEqual(got["remain"], 8)

    def test_empty_accounts(self):
        self.assertEqual(split_balance([]), {
            "remain": 0, "total": 0,
            "base_remain": 0, "base_total": 0,
            "bonus_remain": 0, "bonus_total": 0,
            "expire_amount": 0, "expire_time": "", "expire_label": "", "expire_days": -1,
        })

    def test_nearest_expiring_skips_zero_and_past(self):
        now = datetime(2026, 12, 29, 3, 0, 0)
        accounts = [
            {"CycleCapacityRemainPrecise": 0, "CycleEndTime": "2026-12-01 00:00:00"},
            {"CycleCapacityRemainPrecise": 0, "CycleEndTime": "2026-12-30 00:00:00"},
            {"CycleCapacityRemainPrecise": 100, "CycleEndTime": "2027-01-10 12:00:00",
             "AccountAttributes": [{"Key": "grantReason", "Value": "Buddy 加油站签到"}]},
            {"CycleCapacityRemainPrecise": 13.65, "CycleEndTime": "2026-12-31 23:59:59",
             "PackageName": "Buddy AI个人体验版"},
        ]
        got = nearest_expiring(accounts, now=now)
        self.assertEqual(got["expire_amount"], 13.65)
        self.assertEqual(got["expire_time"], "2026-12-31 23:59")
        self.assertEqual(got["expire_label"], "体验版套餐")
        self.assertEqual(got["expire_days"], 2)

    def test_nearest_expiring_falls_back_to_expired_time(self):
        now = datetime(2026, 12, 29, 3, 0, 0)
        accounts = [
            {"CycleCapacityRemainPrecise": 8, "ExpiredTime": "2027-01-05 01:28:06",
             "AccountAttributes": [{"Key": "grantReason", "Value": "官方活动发放"}]},
        ]
        got = nearest_expiring(accounts, now=now)
        self.assertEqual(got["expire_amount"], 8)
        self.assertEqual(got["expire_time"], "2027-01-05 01:28")
        self.assertEqual(got["expire_label"], "官方活动")
        self.assertEqual(got["expire_days"], 7)

    def test_nearest_expiring_none_when_all_spent_or_past(self):
        now = datetime(2026, 12, 29, 3, 0, 0)
        accounts = [
            {"CycleCapacityRemainPrecise": 0, "ExpiredTime": "2026-12-01 00:00:00"},
            {"CycleCapacityRemainPrecise": 5, "ExpiredTime": "2026-12-20 00:00:00"},
        ]
        self.assertEqual(nearest_expiring(accounts, now=now)["expire_amount"], 0)


if __name__ == "__main__":
    unittest.main()

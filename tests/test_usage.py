"""ユーザーの上限と全体予算を独立して検証する。"""

import unittest
from dataclasses import replace

from content.usage import Admission, Limits, Snapshot, decide


class UsageTests(unittest.TestCase):
    """既存の予約と新規要求の合計が境界に一致する例を基準にする。"""

    def setUp(self) -> None:
        """10回目、日次100回目、50,000文字目の直前を用意する。"""
        self.limits = Limits(daily_budget=100)
        self.snapshot = Snapshot(
            active=0, recent_requests=9, daily_requests=99, daily_scalars=49_995,
            settled_cost=80, reserved_cost=15,
        )

    def test_exact_limits(self) -> None:
        """残り費用を使い切る最後の要求を受け入れる。"""
        result = decide(self.limits, self.snapshot, scalars=5, maximum_cost=5)
        self.assertEqual(result, Admission(None, 5))

    def test_limits(self) -> None:
        """いずれの上限でも超過分は予約しない。"""
        for changes, code in (
            ({"active": 1}, "BUSY"),
            ({"recent_requests": 10}, "RATE_LIMIT"),
            ({"daily_requests": 100}, "DAILY_LIMIT"),
            ({"daily_scalars": 49_996}, "DAILY_LIMIT"),
            ({"reserved_cost": 16}, "SERVICE_BUDGET_EXCEEDED"),
        ):
            snapshot = replace(self.snapshot, **changes)
            result = decide(self.limits, snapshot, scalars=5, maximum_cost=5)
            self.assertEqual(result, Admission(code))

    def test_missing_or_invalid_costs(self) -> None:
        """単価・設定・状態が不明な場合や誤った金額では発信しない。"""
        for limits, snapshot, maximum in (
            (self.limits, self.snapshot, None),
            (Limits(daily_budget=None), self.snapshot, 5),
            (self.limits, None, 5),
            (self.limits, replace(self.snapshot, settled_cost=-1), 5),
            (self.limits, self.snapshot, -1),
        ):
            result = decide(limits, snapshot, scalars=5, maximum_cost=maximum)
            self.assertEqual(result, Admission("TEMPORARILY_UNAVAILABLE"))

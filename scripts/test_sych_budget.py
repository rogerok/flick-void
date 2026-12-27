"""Offline examples for the Q6 review budget. No model or account access."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from fractions import Fraction
from threading import Barrier

from sych_budget import (
    BASE,
    DEEPSEEK,
    GLM,
    MILLION,
    Guard,
    Meter,
    TenantUse,
    candidate,
    cost,
    multiplier,
)

# Synthetic provider cycle, no relation to a personal subscription.
NOW = 10_000
FRESH = Meter(observed=NOW, ends=(20_000, 30_000, 40_000), used=(0, 0, 0))


class CostTests(unittest.TestCase):
    def test_cache_is_a_subset_and_reasoning_already_counts(self):
        # 500k regular, 500k cached, 1M output including 900k reasoning.
        self.assertEqual(cost(DEEPSEEK, MILLION, 500_000, MILLION, 900_000), 676_500)
        self.assertEqual(cost(GLM, MILLION, 500_000, MILLION, 900_000), 5_230_000)
        self.assertEqual(cost(DEEPSEEK, 1, 1, 0, 0), 1)
        for args in [(1, 2, 0, 0), (1, 0, 0, 1), (-1, 0, 0, 0)]:
            with self.assertRaises(ValueError):
                cost(DEEPSEEK, *args)

    def test_utc_weekday_peak_boundaries(self):
        monday = datetime(2026, 12, 21, tzinfo=UTC)
        self.assertEqual(
            [multiplier(DEEPSEEK, monday.replace(hour=h)) for h in range(11)],
            [1, 2, 2, 2, 1, 1, 2, 2, 2, 2, 1],
        )
        self.assertEqual(multiplier(DEEPSEEK, monday.replace(day=20, hour=2)), 1)
        self.assertEqual(multiplier(GLM, monday.replace(hour=2)), 1)
        with self.assertRaises(ValueError):
            multiplier(DEEPSEEK, monday.replace(tzinfo=None))

    def test_only_output_fields_change(self):
        self.assertEqual(candidate(24), BASE.read_text())
        for size in (48, 96):
            changes = [
                line
                for line in candidate(size).splitlines()
                if line not in BASE.read_text().splitlines()
            ]
            self.assertEqual(
                changes,
                [
                    f"    max_output_tokens: {size * 1000}",
                    f"    max_output_tokens_per_request: {size * 1000 // 6}",
                ],
            )
        with self.assertRaises(ValueError):
            candidate(120)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = Guard()

    def test_mixed_models_draw_one_pool(self):
        amount = TenantUse(5 * MILLION, 10 * MILLION)
        self.assertEqual(amount.share(plus=False), Fraction(1, 10))
        self.assertEqual(amount.share(plus=True), Fraction(1, 20))
        self.assertTrue(self.guard.reserve("a", amount, FRESH, NOW))
        self.assertFalse(self.guard.reserve("b", amount, FRESH, NOW))

    def test_simultaneous_prs_and_redelivery(self):
        start = Barrier(2)

        def reserve(key):
            start.wait()
            return self.guard.reserve(key, TenantUse(10 * MILLION), FRESH, NOW)

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(reserve, ("a", "b"))), [False, True])
        # A duplicate never authorizes another dispatch, including after settlement.
        guard = Guard()
        self.assertTrue(guard.reserve("pr/1", TenantUse(1), FRESH, NOW))
        self.assertFalse(guard.reserve("pr/1", TenantUse(1), FRESH, NOW))
        guard.settle("pr/1", TenantUse(1))
        guard.settle("pr/1", TenantUse(1))
        self.assertFalse(guard.reserve("pr/1", TenantUse(1), FRESH, NOW))
        self.assertTrue(guard.reserve("pr/2", TenantUse(1), FRESH, NOW))

    def test_cancel_before_dispatch_and_lost_usage_after_dispatch(self):
        full = TenantUse(18 * MILLION)
        self.assertTrue(self.guard.reserve("a", full, FRESH, NOW))
        self.guard.settle("a", TenantUse())  # proved never sent
        self.assertTrue(self.guard.reserve("b", full, FRESH, NOW))
        self.guard.settle("b", None)  # cancellation after dispatch
        self.assertFalse(self.guard.reserve("c", TenantUse(1), FRESH, NOW))
        self.guard.settle("b", TenantUse(17 * MILLION))
        self.assertTrue(self.guard.reserve("d", TenantUse(MILLION), FRESH, NOW))
        self.assertFalse(self.guard.reserve("e", TenantUse(1), FRESH, NOW))

    def test_receipt_must_be_consistent_and_within_reservation(self):
        for first, bad in [
            (None, TenantUse(2)),
            (None, TenantUse(0, 1)),
            (TenantUse(1), TenantUse()),
            (TenantUse(), TenantUse(1)),
        ]:
            guard = Guard()
            self.assertTrue(guard.reserve("a", TenantUse(1), FRESH, NOW))
            if first is not None:
                guard.settle("a", first)
            with self.assertRaises(ValueError):
                guard.settle("a", bad)
            self.assertFalse(guard.reserve("b", TenantUse(1), FRESH, NOW))

    def test_meter_observed_before_reset_must_be_refreshed(self):
        self.assertTrue(self.guard.reserve("a", TenantUse(1), FRESH, NOW))
        self.guard.settle("a", TenantUse(1))
        crossed = Meter(19_999, (38_000, 30_000, 40_000), (0, 0, 0))
        self.assertFalse(self.guard.reserve("b", TenantUse(1), crossed, 20_001))
        fresh = replace(crossed, observed=20_001)
        self.assertTrue(self.guard.reserve("b", TenantUse(1), fresh, 20_001))

    def test_missing_stale_or_exhausted_meter(self):
        for meter in [
            None,
            replace(FRESH, observed=NOW - 61),
            replace(FRESH, observed=NOW + 1),
            replace(FRESH, ends=(NOW, 30_000, 40_000)),
            *(replace(FRESH, used=u) for u in [(90, 0, 0), (0, 90, 0), (0, 0, 90)]),
        ]:
            self.assertFalse(self.guard.reserve("a", TenantUse(1), meter, NOW))

    def test_cycle_change_keeps_outstanding_and_never_resurrects_duplicate(self):
        self.assertTrue(self.guard.reserve("a", TenantUse(10 * MILLION), FRESH, NOW))
        new = Meter(observed=40_001, ends=(50_000, 60_000, 70_000), used=(0, 0, 0))
        self.assertFalse(self.guard.reserve("b", TenantUse(1), new, 40_001))
        self.guard.settle("a", TenantUse(10 * MILLION))
        self.assertFalse(self.guard.reserve("a", TenantUse(1), new, 40_001))
        self.assertTrue(self.guard.reserve("b", TenantUse(18 * MILLION), new, 40_001))

    def test_reduced_plan_and_hard_monthly_dollar_ceiling(self):
        plus = replace(FRESH, plus=True)
        self.assertTrue(self.guard.reserve("a", TenantUse(16 * MILLION), plus, NOW))
        self.guard.settle("a", TenantUse(16 * MILLION))
        self.assertFalse(self.guard.reserve("b", TenantUse(3 * MILLION), FRESH, NOW))
        guard = Guard()
        for i in range(4):
            when = NOW + i * 10_000
            window = Meter(
                when, (when + 10_000, when + 20_000, 100_000), (0, 0, 0), plus=True
            )
            usage = TenantUse(0, 50 * MILLION)
            self.assertTrue(guard.reserve(str(i), usage, window, when))
            guard.settle(str(i), usage)
        self.assertFalse(guard.reserve("eval", TenantUse(1), window, when))


if __name__ == "__main__":
    unittest.main()

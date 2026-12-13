"""模拟组合整数权重换算单元测试。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import tempfile
import unittest
from pathlib import Path

import generate_xueqiu_order as order


class PlanDOrderTests(unittest.TestCase):
    def test_cap_remains_fixed_when_multiple_rounds_are_needed(self):
        weights = order.inv_vol_weights([(str(i), v) for i, v in enumerate([.001, .002, .003] + [.1] * 17)])
        self.assertAlmostEqual(sum(weights.values()), 1)
        self.assertLessEqual(max(weights.values()), .10 + 1e-12)

    def test_60_day_missing_history_cannot_use_20_day_window(self):
        days = [str(i) for i in range(61)]
        prices = {day: 100 + i + (i % 3) for i, day in enumerate(days)}
        full = order.realized_vol_60(prices, days)
        self.assertGreater(full, 0)
        del prices[days[0]]
        self.assertIsNone(order.realized_vol_60(prices, days))
        weights = order.inv_vol_weights([("missing", None)] + [(str(i), .01 + i / 100) for i in range(19)])
        self.assertTrue(all(abs(w - .05) < 1e-12 for w in weights.values()))

    def test_hamilton_all_assets_allows_zero_without_forcing_one(self):
        self.assertEqual(order.hamilton_int_weights({"stock": 99.8, "bond": .1, "gold": .1}, 100),
                         {"stock": 100, "bond": 0, "gold": 0})

    def test_stock_bond_gold_targets_rounded_together(self):
        q = {str(i): .05 for i in range(20)}
        targets, rounded = order.account_order_weights(q, .25)
        self.assertAlmostEqual(sum(targets.values()), 1)
        self.assertEqual(targets["511010.SH"], .375)
        self.assertEqual(targets["518880.SH"], .375)
        self.assertEqual(sum(rounded.values()), 100)
        self.assertEqual(rounded["511010.SH"], 38)
        self.assertEqual(rounded["518880.SH"], 38)
        self.assertEqual(sum(rounded[str(i)] for i in range(20)), 24)

    def test_shadow_uses_only_history_and_requires_formation_coverage(self):
        from datetime import date, timedelta
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shadow.csv"
            rows = [{"date": (date(2026, 1, 1) + timedelta(days=i)).strftime("%Y%m%d"),
                     "nav": 1 + .001 * i + .002 * (i % 2)} for i in range(23)]
            with path.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=["date", "nav"])
                writer.writeheader()
                writer.writerows(rows)
            info = order.load_shadow_exposure(path, "20260121")
            rows[-1]["nav"] = 1000
            with path.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=["date", "nav"])
                writer.writeheader()
                writer.writerows(rows)
            self.assertEqual(order.load_shadow_exposure(path, "20260121"), info)
            with self.assertRaisesRegex((ValueError, RuntimeError), "影子|shadow|覆盖|formation"):
                order.load_shadow_exposure(path, "20261130")
            with self.assertRaisesRegex((ValueError, RuntimeError), "影子|shadow"):
                order.load_shadow_exposure(Path(tmp) / "missing.csv", "20260121")

    def test_offline_missing_cache_never_requests_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex((ValueError, RuntimeError), "离线|offline|缓存"):
                order.fetch_or_load(Path(tmp) / "missing.csv", "daily", {}, [], "", None, offline=True)

    def test_shadow_rejects_missing_market_day_even_with_21_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shadow.csv"
            days = [f"202601{i:02d}" for i in range(1, 23)]
            with path.open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=["date", "nav"])
                writer.writeheader()
                writer.writerows({"date": d, "nav": 1 + i * .001} for i, d in enumerate(days) if d != "20260110")
            with self.assertRaisesRegex((ValueError, RuntimeError), "交易日|影子|shadow"):
                order.load_shadow_exposure(path, "20260122", calendar=days)


if __name__ == "__main__":
    unittest.main()

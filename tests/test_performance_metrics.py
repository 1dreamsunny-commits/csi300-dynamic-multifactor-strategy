"""年化收益、夏普比率与最大回撤指标单元测试。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import math
import unittest

from backtest_engine import compute_metrics


class TestPerformanceMetrics(unittest.TestCase):
    def test_positive_mean_negative_compound_uses_arithmetic_sharpe(self):
        returns = [0.5, -0.4]
        monthly = [dict(monthly_return=r, two_way_turnover_ratio=0,
                        commission=0, stamp_duty=0, slippage=0,
                        total_cost=0, blocked_count=0) for r in returns]
        result = compute_metrics(monthly, [dict(nav=1.5), dict(nav=0.9)])
        std = 0.9 / math.sqrt(2)
        self.assertLess(result['annualized_return'], 0)
        self.assertAlmostEqual(result['sharpe_daily'], 0.05/std*math.sqrt(252))
        self.assertAlmostEqual(result['sharpe_monthly'], 0.05/std*math.sqrt(12))
        self.assertAlmostEqual(result['total_return'], -0.1)


class TestContinuousAccount(unittest.TestCase):
    def test_first_day_carries_overnight_return(self):
        from evaluate_dyn3_lecture09 import segment, daily_returns_from_nav
        from run_t07_product_analysis import product_window, simulate_product_fees
        dates = ["20181228", "20190102", "20190103"]
        navs = [1.20, 1.08, 1.32]
        _, returns = segment(dates, daily_returns_from_nav(navs), "201901", "201901")
        self.assertAlmostEqual(returns[0], -0.10)
        window = product_window([dict(date=d, nav=v) for d, v in zip(dates, navs)])
        self.assertAlmostEqual(window[0]["nav"], 0.90)
        self.assertAlmostEqual(simulate_product_fees(window, 0, 0)["total_return"], 0.10)

    def test_incomplete_horizon_fails(self):
        from evaluate_dyn3_lecture09 import segment
        with self.assertRaises(ValueError):
            segment(["20190201"], [0.0], "201901", "201902")


if __name__ == '__main__':
    unittest.main()

"""统一回测引擎单元测试。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import unittest

from backtest_engine import CostConfig, MarketDataAdapter, QuoteBar, rebalance_step, run_backtest


def _bar(d: str, op: float, cl: float, fac: float = 1.0, vol: float = 1000.0) -> QuoteBar:
    return QuoteBar(
        trade_date=d,
        raw_open=op,
        raw_close=cl,
        adj_factor=fac,
        adj_open=op * fac,
        adj_close=cl * fac,
        vol=vol,
    )


class TestBacktestEngine(unittest.TestCase):
    def test_missing_year_coverage_is_not_a_suspension(self):
        market = MarketDataAdapter({'A': {'20161230': _bar('20161230',10,10)}})
        market._file_coverage = {'A': {2016: {'daily','adj_factor'}}}
        with self.assertRaisesRegex(ValueError, 'missing_source_coverage'):
            rebalance_step({'A':.1},0,{},market,'20170103',CostConfig())

    def test_confirmed_suspension_can_keep_stale_mark(self):
        market = MarketDataAdapter({'A': {'20161230': _bar('20161230',10,10)}},
                                   suspended_by_code={'A': {'20170103'}})
        market._file_coverage = {'A': {2016: {'daily','adj_factor'}}}
        res=rebalance_step({'A':.1},0,{},market,'20170103',CostConfig())
        self.assertEqual(res['positions'],{'A':.1})

    def test_stamp_duty_cut_and_exact_nav_identity(self):
        cfg = CostConfig()
        self.assertAlmostEqual(cfg.stamp_duty_rate("20230825"), 0.0010, places=12)
        self.assertAlmostEqual(cfg.stamp_duty_rate("20230828"), 0.0005, places=12)

        bars = {
            "A": {"20230825": _bar("20230825", 10.0, 10.0), "20230828": _bar("20230828", 10.0, 10.0)},
            "B": {"20230825": _bar("20230825", 20.0, 20.0), "20230828": _bar("20230828", 20.0, 20.0)},
        }
        market = MarketDataAdapter(bars)

        res1 = rebalance_step({}, 1.0, {"A": 1.0}, market, "20230825", cfg)
        expected_buy = 1.0 / (1.0 + 0.0008)
        self.assertAlmostEqual(res1["buy_notional"], expected_buy, places=12)
        self.assertAlmostEqual(res1["stamp_duty"], 0.0, places=12)
        self.assertAlmostEqual(res1["total_cost"], expected_buy * 0.0008, places=12)
        self.assertAlmostEqual(res1["nav_after"], 1.0 - res1["total_cost"], places=12)
        self.assertAlmostEqual(res1["cash"], 0.0, places=12)

        res2 = rebalance_step(res1["positions"], res1["cash"], {"B": 1.0}, market, "20230828", cfg)
        self.assertAlmostEqual(res2["stamp_duty"], res2["sell_notional"] * 0.0005, places=12)
        self.assertAlmostEqual(res2["nav_after"], res2["nav_before"] - res2["total_cost"], places=12)
        self.assertGreaterEqual(res2["cash"], 0.0)

    def test_asymmetric_limit_up_limit_down_and_suspension(self):
        cfg = CostConfig()
        bars = {
            "UP": {"20230103": _bar("20230103", 11.0, 11.0)},
            "DOWN": {"20230103": _bar("20230103", 9.0, 9.0)},
            "SUSP": {"20221230": _bar("20221230", 10.0, 10.0)},
            "OK": {"20230103": _bar("20230103", 10.0, 10.0)},
        }
        limits = {
            "UP": {"20230103": (11.0, 9.0)},
            "DOWN": {"20230103": (11.0, 9.0)},
            "OK": {"20230103": (11.0, 9.0)},
        }
        market = MarketDataAdapter(bars, limits)

        pos = {"DOWN": 0.04, "SUSP": 0.03}
        res = rebalance_step(pos, 0.34, {"UP": 0.5, "OK": 0.5}, market, "20230103", cfg)

        self.assertAlmostEqual(res["positions"]["DOWN"], 0.04, places=12)
        self.assertAlmostEqual(res["positions"]["SUSP"], 0.03, places=12)
        self.assertNotIn("UP", res["positions"])
        self.assertIn("OK", res["positions"])
        self.assertAlmostEqual(res["buy_notional"], 0.34 / (1.0 + 0.0008), places=12)
        self.assertAlmostEqual(res["nav_after"], res["nav_before"] - res["total_cost"], places=12)
        blocked_keys = {(b["ts_code"], b["side"], b["reason"]) for b in res["blocked_events"]}
        self.assertEqual(
            blocked_keys,
            {
                ("DOWN", "SELL", "limit_down_at_open"),
                ("SUSP", "SELL", "no_valid_quote"),
                ("UP", "BUY", "limit_up_at_open"),
            },
        )

    def test_exposure_C_zero_partial_and_full_transitions(self):
        cfg = CostConfig()
        cal = ["20230103", "20230104", "20230105", "20230106", "20230109", "20230110"]
        bars = {
            "A": {d: _bar(d, 10.0, 10.0) for d in cal},
            "B": {d: _bar(d, 20.0, 20.0) for d in cal},
        }
        market = MarketDataAdapter(bars)
        schedule = [
            {"exec_date": "20230103", "end_date": "20230104", "return_month": "P1", "targets": {"A": 0.5, "B": 0.5}, "exposure": 1.0},
            {"exec_date": "20230105", "end_date": "20230106", "return_month": "P2", "targets": {"A": 0.5, "B": 0.5}, "exposure": 0.5},
            {"exec_date": "20230109", "end_date": "20230110", "return_month": "P3", "targets": {"A": 0.5, "B": 0.5}, "exposure": 0.0},
        ]
        out = run_backtest(schedule, market, cal, cfg, initial_nav=1.0)
        m1, m2, m3 = out["monthly"]
        self.assertAlmostEqual(m1["stock_weight_end"], 1.0, places=9)
        self.assertAlmostEqual(m1["cash"], 0.0, places=9)
        self.assertAlmostEqual(m2["stock_weight_end"], 0.5 / (1.0 - m2["total_cost"] / m2["nav_before_rebalance"]), places=6)
        self.assertGreater(m2["cash"], 0.49)
        self.assertEqual(m3["held_count"], 0)
        self.assertAlmostEqual(m3["stock_weight_end"], 0.0, places=12)
        self.assertAlmostEqual(m3["cash"], m3["month_end_nav"], places=12)


if __name__ == "__main__":
    unittest.main()

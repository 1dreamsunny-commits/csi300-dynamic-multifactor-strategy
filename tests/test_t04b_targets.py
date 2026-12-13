"""月度资格筛选与目标持仓单元测试。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import unittest

from fundamental_factors import compute_disclosure_and_available_date, index_statement_rows, select_period_field
from model_composition import compose_scores
from target_holdings import build_top_n_equal_targets


class TestT04bTargets(unittest.TestCase):
    def test_normal_top20_and_tie_breaking_by_code(self):
        rows = []
        for i in range(1, 23):
            code = f"{i:06d}.SZ"
            ep_val = 0.20 if i <= 19 else 0.05
            rows.append(
                {
                    "formation_date": "20150430",
                    "ts_code": code,
                    "ep_valid": True,
                    "ep_raw": ep_val,
                    "lowvol_valid": True,
                    "vol_daily": 0.02 + i * 0.0001,
                    "window_end": "20150430",
                }
            )
        scored = compose_scores(rows, ep_weight=0.5)
        targets, summaries = build_top_n_equal_targets(
            scored,
            model_id="ep_only",
            score_field="baseline_score",
            eligible_field="baseline_eligible",
            top_n=20,
            planned_exec_by_formation={"20150430": "20150504"},
        )
        self.assertEqual(len(targets), 20)
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertEqual(summary["selected_count"], 20)
        self.assertEqual(summary["shortfall_count"], 0)
        self.assertAlmostEqual(summary["target_stock_weight_sum"], 1.0, places=15)
        self.assertAlmostEqual(summary["target_cash_weight"], 0.0, places=15)
        self.assertTrue(summary["tie_at_cutoff"])
        self.assertEqual(targets[-1]["ts_code"], "000020.SZ")
        self.assertEqual(targets[-1]["rank"], 20)
        self.assertAlmostEqual(targets[-1]["target_stock_weight"], 0.05, places=15)

    def test_shortfall_keeps_5pct_each_and_explicit_cash(self):
        rows = []
        for i in range(1, 19):
            rows.append(
                {
                    "formation_date": "20150430",
                    "ts_code": f"{i:06d}.SH",
                    "ep_valid": True,
                    "ep_raw": 0.01 * i,
                    "lowvol_valid": True,
                    "vol_daily": 0.01 + 0.001 * i,
                    "window_end": "20150430",
                }
            )
        scored = compose_scores(rows, ep_weight=0.5)
        targets, summaries = build_top_n_equal_targets(
            scored,
            model_id="ep50_lv50",
            score_field="research_score",
            eligible_field="research_eligible",
            top_n=20,
            planned_exec_by_formation={"20150430": "20150504"},
        )
        self.assertEqual(len(targets), 18)
        self.assertTrue(all(abs(t["target_stock_weight"] - 0.05) < 1e-15 for t in targets))
        summary = summaries[0]
        self.assertEqual(summary["selected_count"], 18)
        self.assertEqual(summary["shortfall_count"], 2)
        self.assertAlmostEqual(summary["target_stock_weight_sum"], 0.90, places=15)
        self.assertAlmostEqual(summary["target_cash_weight"], 0.10, places=15)

    def test_ep_targets_invariant_when_lowvol_removed(self):
        rows = []
        for i in range(1, 26):
            rows.append(
                {
                    "formation_date": "20150430",
                    "ts_code": f"{i:06d}.SH",
                    "ep_valid": True,
                    "ep_raw": 0.01 * i,
                    "lowvol_valid": (i % 2 == 0),
                    "vol_daily": (0.015 + 0.001 * i) if (i % 2 == 0) else None,
                    "window_end": "20150430" if (i % 2 == 0) else None,
                }
            )
        scored_full = compose_scores(rows, ep_weight=0.5)
        scored_no_lv = compose_scores(
            [dict(r, lowvol_valid=False, vol_daily=None, window_end=None) for r in rows],
            ep_weight=0.5,
        )
        t1, s1 = build_top_n_equal_targets(
            scored_full,
            model_id="ep_only",
            score_field="baseline_score",
            eligible_field="baseline_eligible",
            top_n=20,
            planned_exec_by_formation={"20150430": "20150504"},
        )
        t2, s2 = build_top_n_equal_targets(
            scored_no_lv,
            model_id="ep_only",
            score_field="baseline_score",
            eligible_field="baseline_eligible",
            top_n=20,
            planned_exec_by_formation={"20150430": "20150504"},
        )
        self.assertEqual([(r["rank"], r["ts_code"], r["score"], r["target_stock_weight"]) for r in t1],
                         [(r["rank"], r["ts_code"], r["score"], r["target_stock_weight"]) for r in t2])
        self.assertEqual(s1, s2)

    def test_pit_friday_announcement_not_available_on_friday_formation(self):
        calendar = ["20150429", "20150430", "20150504", "20150505"]
        raw_rows = [
            {
                "report_type": "1",
                "end_date": "20150331",
                "ann_date": "20150430",
                "f_ann_date": "20150430",
                "n_income_attr_p": "1000000",
                "update_flag": "1",
            }
        ]
        disc, avail = compute_disclosure_and_available_date(raw_rows[0], calendar)
        self.assertEqual(disc, "20150430")
        self.assertEqual(avail, "20150504")
        indexed = index_statement_rows(raw_rows, "n_income_attr_p", calendar)
        sel_fri = select_period_field(indexed, "20150331", "20150430")
        self.assertEqual(sel_fri.status, "missing_report")
        sel_mon = select_period_field(indexed, "20150331", "20150504")
        self.assertEqual(sel_mon.status, "ok")


if __name__ == "__main__":
    unittest.main()

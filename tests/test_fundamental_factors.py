"""基础财报公告日校验与因子计算单元测试。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import json
import unittest
from pathlib import Path

from fundamental_factors import (
    DEFAULT_CALENDAR_PATH,
    DEFAULT_DATA_ROOT,
    FinancialDataStore,
    compute_ep_asof,
    compute_roe_asof,
    compute_ttm_profit_asof,
    load_csi300_weight_snapshots,
)


def _inc_row(
    end_date: str,
    ann_date: str,
    val: str,
    *,
    f_ann_date: str | None = None,
    report_type: str = "1",
    update_flag: str = "0",
    extra: dict | None = None,
) -> dict:
    row = {
        "ts_code": "000001.SZ",
        "ann_date": ann_date,
        "f_ann_date": f_ann_date if f_ann_date is not None else ann_date,
        "end_date": end_date,
        "report_type": report_type,
        "update_flag": update_flag,
        "n_income_attr_p": val,
    }
    if extra:
        row.update(extra)
    return row


def _bal_row(
    end_date: str,
    ann_date: str,
    val: str,
    *,
    f_ann_date: str | None = None,
    report_type: str = "1",
    update_flag: str = "0",
    extra: dict | None = None,
) -> dict:
    row = {
        "ts_code": "000001.SZ",
        "ann_date": ann_date,
        "f_ann_date": f_ann_date if f_ann_date is not None else ann_date,
        "end_date": end_date,
        "report_type": report_type,
        "update_flag": update_flag,
        "total_hldr_eqy_exc_min_int": val,
    }
    if extra:
        row.update(extra)
    return row


class TestFundamentalFactorsSynthetic(unittest.TestCase):

    CALENDAR = [
        "20220331",
        "20220401",
        "20220429",
        "20220505",
        "20221028",
        "20221031",
        "20230331",
        "20230403",
        "20230428",
        "20230504",
        "20231027",
        "20231030",
        "20231031",
        "20231101",
        "20240329",
        "20240401",
        "20240430",
        "20240506",
        "20241022",
        "20241023",
        "20241129",
        "20250430",
        "20250506",
    ]

    def test_announcement_day_excluded_and_next_market_day_available(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "SYN001.SZ": [
                    _inc_row("20231231", "20240329", "100"),
                ]
            },
            balance_by_code={
                "SYN001.SZ": [
                    _bal_row("20231231", "20240329", "1000"),
                    _bal_row("20221231", "20230331", "1000"),
                ]
            },
        )
        before = store.compute_roe_asof("2024-03-29", ["SYN001.SZ"])[0]
        self.assertEqual(before["status"], "missing")
        self.assertEqual(before["missing_reason"], "no_available_income_report")

        after = store.compute_roe_asof("2024-04-01", ["SYN001.SZ"])[0]
        self.assertEqual(after["status"], "ok")
        self.assertEqual(after["report_period"], "20231231")
        self.assertAlmostEqual(after["roe_ttm_raw"], 0.10, places=12)

    def test_future_revision_does_not_contaminate_earlier_date_even_if_queried_later_first(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "SYN002.SZ": [
                    _inc_row("20231231", "20240329", "100", update_flag="0"),
                    _inc_row("20231231", "20240430", "120", update_flag="1"),
                ]
            },
            balance_by_code={
                "SYN002.SZ": [
                    _bal_row("20231231", "20240329", "1000"),
                    _bal_row("20221231", "20230331", "1000"),
                ]
            },
        )
        later = store.compute_roe_asof("20240506", ["SYN002.SZ"])[0]
        earlier = store.compute_roe_asof("20240430", ["SYN002.SZ"])[0]

        self.assertEqual(later["status"], "ok")
        self.assertAlmostEqual(later["profit_ttm_yuan"], 120.0)
        self.assertAlmostEqual(later["roe_ttm_raw"], 0.12)

        self.assertEqual(earlier["status"], "ok")
        self.assertAlmostEqual(earlier["profit_ttm_yuan"], 100.0)
        self.assertAlmostEqual(earlier["roe_ttm_raw"], 0.10)

    def test_same_day_conflict_quarantined_and_update_flag_ignored(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "SYN003.SZ": [
                    _inc_row("20231231", "20240329", "100", update_flag="0"),
                    _inc_row("20231231", "20240329", "105", update_flag="1"),
                ]
            },
            balance_by_code={
                "SYN003.SZ": [
                    _bal_row("20231231", "20240329", "1000"),
                    _bal_row("20221231", "20230331", "1000"),
                ]
            },
        )
        res = store.compute_roe_asof("20240401", ["SYN003.SZ"])[0]
        self.assertEqual(res["status"], "missing")
        self.assertIn("income_q_ambiguous_conflict", res["missing_reason"])
        self.assertIsNone(res["roe_ttm_raw"])

    def test_same_day_identical_values_deduplicated(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "SYN004.SZ": [
                    _inc_row("20231231", "20240329", "100", update_flag="0"),
                    _inc_row("20231231", "20240329", "100.00", update_flag="1"),
                ]
            },
            balance_by_code={
                "SYN004.SZ": [
                    _bal_row("20231231", "20240329", "1000"),
                    _bal_row("20221231", "20230331", "1000"),
                ]
            },
        )
        res = store.compute_roe_asof("20240401", ["SYN004.SZ"])[0]
        self.assertEqual(res["status"], "ok")
        self.assertAlmostEqual(res["roe_ttm_raw"], 0.10)

    def test_strict_period_matching_and_no_fallback_when_latest_q_incomplete(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "SYN005.SZ": [
                    _inc_row("20230331", "20230428", "30"),
                    _inc_row("20231231", "20240329", "100"),
                    _inc_row("20240331", "20240430", "35"),
                ]
            },
            balance_by_code={
                "SYN005.SZ": [
                    _bal_row("20221231", "20230331", "900"),
                    _bal_row("20230331", "20230428", "950"),
                    _bal_row("20231231", "20240329", "1000"),
                ]
            },
        )
        res_before = store.compute_roe_asof("20240430", ["SYN005.SZ"])[0]
        self.assertEqual(res_before["status"], "ok")
        self.assertEqual(res_before["report_period"], "20231231")

        res_after = store.compute_roe_asof("20240506", ["SYN005.SZ"])[0]
        self.assertEqual(res_after["report_period"], "20240331")
        self.assertEqual(res_after["profit_status"], "ok")
        self.assertAlmostEqual(res_after["profit_ttm_yuan"], 105.0)
        self.assertEqual(res_after["status"], "missing")
        self.assertEqual(res_after["missing_reason"], "equity_end_missing_report")
        self.assertIsNone(res_after["roe_ttm_raw"])

    def test_nonpositive_equity_rejected_while_zero_and_negative_profit_preserved(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "ZERO_PROFIT.SZ": [_inc_row("20231231", "20240329", "0")],
                "NEG_PROFIT.SZ": [_inc_row("20231231", "20240329", "-50")],
                "NEG_EQ_END.SZ": [_inc_row("20231231", "20240329", "50")],
                "ZERO_EQ_START.SZ": [_inc_row("20231231", "20240329", "50")],
            },
            balance_by_code={
                "ZERO_PROFIT.SZ": [
                    _bal_row("20221231", "20230331", "500"),
                    _bal_row("20231231", "20240329", "500"),
                ],
                "NEG_PROFIT.SZ": [
                    _bal_row("20221231", "20230331", "500"),
                    _bal_row("20231231", "20240329", "500"),
                ],
                "NEG_EQ_END.SZ": [
                    _bal_row("20221231", "20230331", "500"),
                    _bal_row("20231231", "20240329", "-10"),
                ],
                "ZERO_EQ_START.SZ": [
                    _bal_row("20221231", "20230331", "0"),
                    _bal_row("20231231", "20240329", "500"),
                ],
            },
        )
        rows = {
            r["ts_code"]: r
            for r in store.compute_roe_asof(
                "20240401",
                ["ZERO_PROFIT.SZ", "NEG_PROFIT.SZ", "NEG_EQ_END.SZ", "ZERO_EQ_START.SZ"],
            )
        }
        self.assertEqual(rows["ZERO_PROFIT.SZ"]["status"], "ok")
        self.assertEqual(rows["ZERO_PROFIT.SZ"]["roe_ttm_raw"], 0.0)

        self.assertEqual(rows["NEG_PROFIT.SZ"]["status"], "ok")
        self.assertAlmostEqual(rows["NEG_PROFIT.SZ"]["roe_ttm_raw"], -0.10)

        self.assertEqual(rows["NEG_EQ_END.SZ"]["status"], "missing")
        self.assertEqual(rows["NEG_EQ_END.SZ"]["missing_reason"], "equity_end_nonpositive")
        self.assertIsNone(rows["NEG_EQ_END.SZ"]["roe_ttm_raw"])

        self.assertEqual(rows["ZERO_EQ_START.SZ"]["status"], "missing")
        self.assertEqual(rows["ZERO_EQ_START.SZ"]["missing_reason"], "equity_start_nonpositive")
        self.assertIsNone(rows["ZERO_EQ_START.SZ"]["roe_ttm_raw"])

    def test_carry_forward_records_age_without_arbitrary_cutoff(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={"STALE.SZ": [_inc_row("20231231", "20240329", "80")]},
            balance_by_code={
                "STALE.SZ": [
                    _bal_row("20221231", "20230331", "800"),
                    _bal_row("20231231", "20240329", "800"),
                ]
            },
        )
        res = store.compute_roe_asof("20250506", ["STALE.SZ"])[0]
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["report_period"], "20231231")
        self.assertEqual(res["report_age_calendar_days"], 492)
        self.assertAlmostEqual(res["roe_ttm_raw"], 0.10)

    def test_report_type_filter_nonfinite_currency_and_duplicate_codes(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "BAD_CURR.SZ": [
                    _inc_row("20231231", "20240329", "100", extra={"currency": "USD"}),
                ],
                "NONFIN.SZ": [
                    _inc_row("20231231", "20240329", "NaN"),
                ],
                "PARENT_ONLY.SZ": [
                    _inc_row("20231231", "20240329", "100", report_type="6"),
                ],
            },
            balance_by_code={
                "BAD_CURR.SZ": [
                    _bal_row("20221231", "20230331", "1000"),
                    _bal_row("20231231", "20240329", "1000"),
                ],
                "NONFIN.SZ": [
                    _bal_row("20221231", "20230331", "1000"),
                    _bal_row("20231231", "20240329", "1000"),
                ],
                "PARENT_ONLY.SZ": [
                    _bal_row("20221231", "20230331", "1000"),
                    _bal_row("20231231", "20240329", "1000"),
                ],
            },
        )
        rows = {
            r["ts_code"]: r
            for r in store.compute_roe_asof("20240401", ["BAD_CURR.SZ", "NONFIN.SZ", "PARENT_ONLY.SZ"])
        }
        self.assertEqual(rows["BAD_CURR.SZ"]["missing_reason"], "income_q_currency_unit_error")
        self.assertEqual(rows["NONFIN.SZ"]["missing_reason"], "income_q_nonfinite_value")
        self.assertEqual(rows["PARENT_ONLY.SZ"]["missing_reason"], "no_available_income_report")

        with self.assertRaises(ValueError):
            store.compute_roe_asof("20240401", ["BAD_CURR.SZ", "BAD_CURR.SZ"])


class TestFundamentalFactorsRealData(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        if not DEFAULT_DATA_ROOT.exists() or not DEFAULT_CALENDAR_PATH.exists():
            raise unittest.SkipTest("CSI 300 local dataset not present")
        cls.store = FinancialDataStore(DEFAULT_DATA_ROOT, DEFAULT_CALENDAR_PATH)

    def test_zte_20241129_real_case_matches_t03a(self) -> None:
        res = compute_roe_asof("2024-11-29", ["000063.SZ"], store=self.store)[0]
        self.assertEqual(res["formation_date"], "20241129")
        self.assertEqual(res["ts_code"], "000063.SZ")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["report_period"], "20240930")
        self.assertEqual(res["report_age_calendar_days"], 60)
        self.assertAlmostEqual(res["profit_ttm_yuan"], 9390990000.0, places=2)
        self.assertAlmostEqual(res["equity_end_yuan"], 72315851000.0, places=2)
        self.assertAlmostEqual(res["equity_start_yuan"], 66272222000.0, places=2)
        self.assertAlmostEqual(res["equity_avg_yuan"], 69294036500.0, places=2)
        self.assertAlmostEqual(res["roe_ttm_raw"], 0.1355237834932592, places=15)

        ttm_res = compute_ttm_profit_asof("20241129", ["000063.SZ"], store=self.store)[0]
        self.assertEqual(ttm_res["profit_status"], "ok")
        self.assertEqual(ttm_res["profit_ttm_yuan"], res["profit_ttm_yuan"])

    def test_zte_2024q3_announcement_day_boundary(self) -> None:
        on_ann = compute_roe_asof("20241022", ["000063.SZ"], store=self.store)[0]
        next_day = compute_roe_asof("20241023", ["000063.SZ"], store=self.store)[0]
        self.assertEqual(on_ann["report_period"], "20240630")
        self.assertEqual(next_day["report_period"], "20240930")

    def test_t02_income_conflicts_quarantined_and_cashflow_conflict_isolated(self) -> None:
        conflict_file = Path(__file__).resolve().parents[1] / "data_audit" / "t02_unresolved_financial_versions.json"
        if not conflict_file.exists():
            self.skipTest("historical t02 audit json removed during cleanup")
        conflicts = json.loads(conflict_file.read_text(encoding="utf-8"))
        for item in conflicts:
            if item["api"] == "income":
                ann = max(item["ann_date"], item["f_ann_date"])
                import bisect
                pos = bisect.bisect_right(self.store.calendar, ann)
                avail_day = self.store.calendar[pos]
                res = compute_roe_asof(avail_day, [item["code"]], store=self.store)[0]
                self.assertEqual(res["report_period"], item["period"])
                self.assertEqual(res["status"], "missing")
                self.assertIn("ambiguous_conflict", res["missing_reason"])
            elif item["api"] == "cashflow":
                res = compute_roe_asof("20250901", [item["code"]], store=self.store)[0]
                self.assertEqual(res["report_period"], item["period"])
                self.assertEqual(res["status"], "ok")


def _db_row(
    trade_date: str,
    total_mv: str,
    *,
    pe_ttm: str = "",
    ts_code: str = "000001.SZ",
) -> dict:
    return {
        "ts_code": ts_code,
        "trade_date": trade_date,
        "total_mv": total_mv,
        "pe_ttm": pe_ttm,
    }


class TestEPFactorSynthetic(unittest.TestCase):

    CALENDAR = TestFundamentalFactorsSynthetic.CALENDAR

    def test_ep_positive_zero_negative_profit_and_unit_conversion(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "POS.SZ": [_inc_row("20231231", "20240329", "1000000")],
                "ZERO.SZ": [_inc_row("20231231", "20240329", "0")],
                "NEG.SZ": [_inc_row("20231231", "20240329", "-500000")],
            },
            daily_basic_by_code={
                "POS.SZ": [_db_row("20240401", "1000", pe_ttm="10.0")],
                "ZERO.SZ": [_db_row("20240401", "1000", pe_ttm="")],
                "NEG.SZ": [_db_row("20240401", "1000", pe_ttm="")],
            },
        )
        rows = {
            r["ts_code"]: r
            for r in store.compute_ep_asof("2024-04-01", ["POS.SZ", "ZERO.SZ", "NEG.SZ"])
        }
        self.assertEqual(rows["POS.SZ"]["status"], "ok")
        self.assertAlmostEqual(rows["POS.SZ"]["market_cap_yuan"], 10000000.0)
        self.assertAlmostEqual(rows["POS.SZ"]["ep_raw"], 0.10, places=12)

        self.assertEqual(rows["ZERO.SZ"]["status"], "ok")
        self.assertEqual(rows["ZERO.SZ"]["ep_raw"], 0.0)

        self.assertEqual(rows["NEG.SZ"]["status"], "ok")
        self.assertAlmostEqual(rows["NEG.SZ"]["ep_raw"], -0.05, places=12)

    def test_ep_rejects_missing_nonpositive_nonfinite_market_cap_without_forward_fill(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "NO_DAY.SZ": [_inc_row("20231231", "20240329", "1000000")],
                "ZERO_MV.SZ": [_inc_row("20231231", "20240329", "1000000")],
                "NEG_MV.SZ": [_inc_row("20231231", "20240329", "1000000")],
                "NAN_MV.SZ": [_inc_row("20231231", "20240329", "1000000")],
            },
            daily_basic_by_code={
                "NO_DAY.SZ": [_db_row("20240329", "1000")],
                "ZERO_MV.SZ": [_db_row("20240401", "0")],
                "NEG_MV.SZ": [_db_row("20240401", "-50")],
                "NAN_MV.SZ": [_db_row("20240401", "NaN")],
            },
        )
        rows = {
            r["ts_code"]: r
            for r in store.compute_ep_asof(
                "20240401", ["NO_DAY.SZ", "ZERO_MV.SZ", "NEG_MV.SZ", "NAN_MV.SZ"]
            )
        }
        self.assertEqual(rows["NO_DAY.SZ"]["status"], "missing")
        self.assertEqual(rows["NO_DAY.SZ"]["missing_reason"], "market_cap_missing_daily_basic")
        self.assertIsNone(rows["NO_DAY.SZ"]["ep_raw"])

        self.assertEqual(rows["ZERO_MV.SZ"]["status"], "missing")
        self.assertEqual(rows["ZERO_MV.SZ"]["missing_reason"], "market_cap_nonpositive")

        self.assertEqual(rows["NEG_MV.SZ"]["status"], "missing")
        self.assertEqual(rows["NEG_MV.SZ"]["missing_reason"], "market_cap_nonpositive")

        self.assertEqual(rows["NAN_MV.SZ"]["status"], "missing")
        self.assertEqual(rows["NAN_MV.SZ"]["missing_reason"], "market_cap_nonfinite_value")

    def test_ep_respects_announcement_delay_conflict_and_cache_order(self) -> None:
        store = FinancialDataStore.from_in_memory_rows(
            calendar=self.CALENDAR,
            income_by_code={
                "REV.SZ": [
                    _inc_row("20231231", "20240329", "1000000", update_flag="0"),
                    _inc_row("20231231", "20240430", "1200000", update_flag="1"),
                ],
                "CONF.SZ": [
                    _inc_row("20231231", "20240329", "1000000", update_flag="0"),
                    _inc_row("20231231", "20240329", "1100000", update_flag="1"),
                ],
            },
            daily_basic_by_code={
                "REV.SZ": [
                    _db_row("20240329", "1000"),
                    _db_row("20240430", "1000"),
                    _db_row("20240506", "1000"),
                ],
                "CONF.SZ": [_db_row("20240401", "1000")],
            },
        )
        later = store.compute_ep_asof("20240506", ["REV.SZ"])[0]
        earlier = store.compute_ep_asof("20240430", ["REV.SZ"])[0]
        on_ann = store.compute_ep_asof("20240329", ["REV.SZ"])[0]
        conf = store.compute_ep_asof("20240401", ["CONF.SZ"])[0]

        self.assertAlmostEqual(later["ep_raw"], 0.12, places=12)
        self.assertAlmostEqual(earlier["ep_raw"], 0.10, places=12)
        self.assertEqual(on_ann["status"], "missing")
        self.assertEqual(on_ann["missing_reason"], "no_available_income_report")
        self.assertEqual(conf["status"], "missing")
        self.assertIn("income_q_ambiguous_conflict", conf["missing_reason"])

        with self.assertRaises(ValueError):
            store.compute_ep_asof("20240401", ["REV.SZ", "REV.SZ"])


class TestEPFactorRealData(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        if not DEFAULT_DATA_ROOT.exists() or not DEFAULT_CALENDAR_PATH.exists():
            raise unittest.SkipTest("CSI 300 local dataset not present")
        cls.store = FinancialDataStore(DEFAULT_DATA_ROOT, DEFAULT_CALENDAR_PATH)

    def test_zte_20241129_real_ep_matches_t03a(self) -> None:
        res = compute_ep_asof("2024-11-29", ["000063.SZ"], store=self.store)[0]
        self.assertEqual(res["formation_date"], "20241129")
        self.assertEqual(res["ts_code"], "000063.SZ")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["report_period"], "20240930")
        self.assertEqual(res["report_age_calendar_days"], 60)
        self.assertAlmostEqual(res["profit_ttm_yuan"], 9390990000.0, places=2)
        self.assertAlmostEqual(res["market_cap_yuan"], 149054361271.0, places=2)
        self.assertAlmostEqual(res["ep_raw"], 0.0630037921730178, places=15)

        ttm_res = compute_ttm_profit_asof("20241129", ["000063.SZ"], store=self.store)[0]
        self.assertEqual(ttm_res["profit_ttm_yuan"], res["profit_ttm_yuan"])

    def test_vanke_20241129_real_negative_ep_preserved(self) -> None:
        res = compute_ep_asof("20241129", ["000002.SZ"], store=self.store)[0]
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["report_period"], "20240930")
        self.assertAlmostEqual(res["profit_ttm_yuan"], -19402091500.85, places=2)
        self.assertAlmostEqual(res["market_cap_yuan"], 102604101451.0, places=2)
        self.assertAlmostEqual(res["ep_raw"], -0.1890966465, places=9)
        self.assertIsNone(res["pe_ttm_ref"])

    def test_20241129_positive_ep_matches_inverse_pe_ttm(self) -> None:
        snaps = load_csi300_weight_snapshots(DEFAULT_DATA_ROOT)
        _, fdate, codes = next(s for s in snaps if s[1] == "20241129")
        rows = compute_ep_asof(fdate, codes, store=self.store)
        self.assertEqual(len(rows), 300)
        compared = 0
        max_rel_diff = 0.0
        for r in rows:
            if r["status"] == "ok" and r["ep_raw"] > 0 and r["pe_ttm_ref"] and r["pe_ttm_ref"] > 0:
                inv_pe = 1.0 / r["pe_ttm_ref"]
                rel_diff = abs(r["ep_raw"] - inv_pe) / inv_pe
                max_rel_diff = max(max_rel_diff, rel_diff)
                compared += 1
        self.assertEqual(compared, 277)
        self.assertLess(max_rel_diff, 1e-4)


if __name__ == "__main__":
    unittest.main()

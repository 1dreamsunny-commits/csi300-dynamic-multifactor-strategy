"""2026 增量数据准备与缓存逻辑单元测试。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import tempfile
import unittest
from pathlib import Path

import prepare_planD_live_2026 as live


class PrepareLiveTests(unittest.TestCase):
    def test_financial_windows_are_announcement_dates(self):
        job = live.make_job("income", "600000.SH", "20260101", "20261130")
        self.assertEqual(job["params"]["start_date"], "20260101")
        self.assertEqual(job["date_field"], "ann_date")
        self.assertIn("f_ann_date", job["fields"])

    def test_wrong_code_and_future_date_are_rejected(self):
        job = live.make_job("daily", "600000.SH", "20260101", "20261130")
        for code, day in [("600001.SH", "20260105"), ("600000.SH", "20261201")]:
            row = dict.fromkeys(job["fields"], "1")
            row.update(ts_code=code, trade_date=day)
            with self.assertRaises(ValueError):
                live.validate_rows(job, [row])

    def test_output_cannot_escape_workspace_data_directory(self):
        with self.assertRaises(ValueError):
            live.checked_output(Path("D:/spyder/data/csi300"))

    def test_plan_with_no_sources_records_missing_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = live.build_plan(Path(tmp), [])
            self.assertEqual(audit["status"], "blocked_metadata")
            self.assertEqual(audit["missing"][0]["api"], "trade_cal")
            self.assertFalse(audit["shadow_written"])

    def test_carried_exit_stock_is_retained_in_download_universe(self):
        rows = [{"date": "20251230", "ts_code": "600000.SH", "adjusted_units_delta": ".01"},
                {"date": "20251231", "ts_code": "600001.SH", "adjusted_units_delta": ".02"},
                {"date": "20260105", "ts_code": "600002.SH", "adjusted_units_delta": ".03"}]
        self.assertEqual(live.carry_codes(rows), ["600000.SH", "600001.SH"])

    def test_trading_paths_and_empty_suspend_event_semantics(self):
        job = live.make_job("suspend_d", "600000.SH", "20260101", "20261130")
        self.assertEqual(job["relative"], "trading/suspend_d/600000.SH/20260101_20261130.csv")
        self.assertEqual(live.validate_rows(job, []), [])
        limit = live.make_job("stk_limit", "600000.SH", "20260101", "20261130")
        self.assertEqual(limit["relative"], "trading/stk_limit/600000.SH/20260101_20261130.csv")
        with self.assertRaises(ValueError):
            live.validate_rows(limit, [])

    def test_empty_suspend_cache_is_reused_without_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = live.make_job("suspend_d", "600000.SH", "20260101", "20261130")
            path = root / job["relative"]
            path.parent.mkdir(parents=True)
            path.write_text(",".join(job["fields"]) + "\n", encoding="utf-8")
            found, rows = live.resolve(job, root, [])
            self.assertEqual(found, path)
            self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()

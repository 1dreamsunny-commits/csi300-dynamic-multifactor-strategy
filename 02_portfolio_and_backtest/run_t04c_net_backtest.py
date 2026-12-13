"""CSV 读写、沪深300基准加载、绩效指标统计与逐日独立流水重建核验模块。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from backtest_engine import CostConfig, MarketDataAdapter, compute_metrics, run_backtest
from fundamental_factors import DEFAULT_DATA_ROOT, load_market_calendar

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data_audit" / "t04c_net_backtest_2015_2025"
ALPHA_DIR = ROOT / "experiments" / "momentum_alpha_20261202"
MODELS = ["ep_only", "ep50_lv50", "mom_a025", "mom_a050", "mom_a075"]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fieldnames is None:
        if not rows:
            raise ValueError(f"Empty rows without fieldnames: {path}")
        fieldnames = list(rows[0].keys())
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)


def load_csi300_index(data_root: Path, start_date: str, end_date: str) -> dict[str, tuple[float, float]]:
    idx: dict[str, tuple[float, float]] = {}
    for path in sorted((data_root / "index").glob("*.csv")):
        for r in read_csv(path):
            d = r["trade_date"].strip()
            if start_date <= d <= end_date:
                idx[d] = (float(r["open"]), float(r["close"]))
    return idx


def compute_index_metrics(
    idx_bars: dict[str, tuple[float, float]],
    schedule: list[dict[str, Any]],
    cal_sorted: list[str],
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    first_exec = schedule[0]["exec_date"]
    base_price = idx_bars[first_exec][0]
    daily_rows: list[dict[str, Any]] = []
    monthly_rows: list[dict[str, Any]] = []
    prev_nav = 1.0
    for step in schedule:
        exec_d = step["exec_date"]
        end_d = step["end_date"]
        ret_m = step["return_month"]
        sub_days = [d for d in cal_sorted if exec_d <= d <= end_d]
        for d in sub_days:
            nv = idx_bars[d][1] / base_price
            daily_rows.append({"date": d, "return_month": ret_m, "nav": nv})
        end_nav = idx_bars[end_d][1] / base_price
        monthly_rows.append(
            {
                "return_month": ret_m,
                "exec_date": exec_d,
                "end_date": end_d,
                "month_end_nav": end_nav,
                "monthly_return": end_nav / prev_nav - 1.0,
                "two_way_turnover_ratio": 0.0,
                "commission": 0.0,
                "stamp_duty": 0.0,
                "slippage": 0.0,
                "total_cost": 0.0,
                "blocked_count": 0,
            }
        )
        prev_nav = end_nav
    metrics = compute_metrics(monthly_rows, daily_rows, initial_nav=1.0)
    return monthly_rows, metrics


def independent_reconstruct_ledger(
    monthly_rows: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    holdings: list[dict[str, Any]],
    initial_nav: float = 1.0,
) -> dict[str, Any]:
    trades_by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        trades_by_month[t["return_month"]].append(t)
    holdings_by_month: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for h in holdings:
        holdings_by_month[h["return_month"]][h["ts_code"]] = h

    pos: dict[str, float] = {}
    cash = float(initial_nav)
    max_nav_err = 0.0
    max_cash_err = 0.0

    for m in monthly_rows:
        rm = m["return_month"]
        for t in trades_by_month.get(rm, []):
            c = t["ts_code"]
            delta = float(t["adjusted_units_delta"])
            notional = float(t["notional"])
            cost = float(t["commission"]) + float(t["stamp_duty"]) + float(t["slippage"])
            assert abs(cost - float(t["total_cost"])) < 1e-12
            if t["side"] == "SELL":
                cash += notional - cost
            else:
                cash -= notional + cost
            pos[c] = pos.get(c, 0.0) + delta
            if abs(pos[c]) < 1e-12:
                pos.pop(c, None)
        assert cash > -1e-9, f"Independent ledger negative cash on {rm}: {cash}"
        cash = max(0.0, cash)
        max_cash_err = max(max_cash_err, abs(cash - float(m["cash"])))

        h_map = holdings_by_month.get(rm, {})
        assert set(pos.keys()) == set(h_map.keys()), f"Holdings key mismatch on {rm}"
        stock_val = 0.0
        for c, q in pos.items():
            assert abs(q - float(h_map[c]["adjusted_units"])) < 1e-9
            stock_val += q * float(h_map[c]["adjusted_price"])
        nav_rebuilt = cash + stock_val
        max_nav_err = max(max_nav_err, abs(nav_rebuilt - float(m["month_end_nav"])))

    assert max_nav_err < 1e-9, f"Independent NAV mismatch: {max_nav_err}"
    assert max_cash_err < 1e-9, f"Independent cash mismatch: {max_cash_err}"
    return {"max_nav_err": max_nav_err, "max_cash_err": max_cash_err, "months_checked": len(monthly_rows)}


def summarize_period(
    label: str,
    model: str,
    monthly_all: list[dict[str, Any]],
    daily_all: list[dict[str, Any]],
    start_m: str,
    end_m: str,
) -> dict[str, Any]:
    m_sub = [r for r in monthly_all if start_m <= r["return_month"] <= end_m]
    d_sub = [r for r in daily_all if start_m <= r["return_month"] <= end_m]
    idx0 = monthly_all.index(m_sub[0])
    base_nav = float(monthly_all[idx0 - 1]["month_end_nav"]) if idx0 > 0 else 1.0
    m = compute_metrics(m_sub, d_sub, initial_nav=base_nav)
    nav_ratio_ret = float(m_sub[-1]["month_end_nav"]) / base_nav - 1.0
    assert abs(m["total_return"] - nav_ratio_ret) < 1e-9
    return {"period": label, "model": model, **m}


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-exit-overlay', action='store_true',
                        help='conditional local-wide-table exit bridge; writes separate output, no downloads')
    args = parser.parse_args()
    global OUT_DIR
    if args.local_exit_overlay:
        OUT_DIR = ROOT / 'data_audit' / 't04c_local_exit_repair_20261202'
    targets_path = ALPHA_DIR / "targets.csv"
    alpha_ver = json.loads((ALPHA_DIR / "verification.json").read_text(encoding="utf-8"))
    if "hashes" in alpha_ver and str(targets_path.relative_to(ROOT)) in alpha_ver["hashes"]:
        assert digest(targets_path) == alpha_ver["hashes"][str(targets_path.relative_to(ROOT))]

    calendar = load_market_calendar()
    by_month: dict[str, list[str]] = defaultdict(list)
    for d in calendar:
        by_month[d[:6]].append(d)

    raw_targets = read_csv(targets_path)
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    all_codes: set[str] = set()
    for r in raw_targets:
        model = r["model"]
        rm = r["return_month"]
        code = r["ts_code"]
        all_codes.add(code)
        key = (model, rm)
        if key not in grouped:
            grouped[key] = {
                "exec_date": r["planned_execution_date"],
                "end_date": by_month[rm][-1],
                "return_month": rm,
                "exposure": 1.0,
                "targets": {},
            }
        grouped[key]["targets"][code] = float(r["target_weight"])

    schedules: dict[str, list[dict[str, Any]]] = {}
    for model in MODELS:
        sched = [grouped[(model, rm)] for (_, rm) in sorted(k for k in grouped if k[0] == model)]
        assert len(sched) == 128 and sched[0]["return_month"] == "201505" and sched[-1]["return_month"] == "202512"
        schedules[model] = sched

    market = MarketDataAdapter.from_csi300_root(all_codes, data_root=DEFAULT_DATA_ROOT, min_year=2015, max_year=2025)
    overlay_audit = None
    if args.local_exit_overlay:
        from local_exit_quotes import apply_local_exit_quotes
        overlay_audit = apply_local_exit_quotes(market, OUT_DIR)

    main_cfg = CostConfig(
        commission_rate=0.0003,
        slippage_rate=0.0005,
        stamp_duty_before_cut=0.0010,
        stamp_duty_from_cut=0.0005,
        enforce_limit_rules=True,
        enforce_suspend_rules=True,
    )
    c_test_months = [("202307", 1.0), ("202308", 0.5), ("202309", 0.0), ("202310", 1.0)]
    c_sched = []
    for rm, c_val in c_test_months:
        base_step = dict(grouped[("ep50_lv50", rm)])
        base_step["exposure"] = c_val
        c_sched.append(base_step)
    c_out = run_backtest(c_sched, market, calendar, main_cfg, initial_nav=1.0)
    c_recon = independent_reconstruct_ledger(c_out["monthly"], c_out["trades"], c_out["holdings"], initial_nav=1.0)
    m_aug = c_out["monthly"][1]
    m_sep = c_out["monthly"][2]
    assert abs(m_aug["stamp_duty"] - m_aug["sell_notional"] * 0.0010) < 1e-12
    assert abs(m_sep["stamp_duty"] - m_sep["sell_notional"] * 0.0005) < 1e-12
    assert m_sep["held_count"] == 0 and abs(m_sep["cash"] - m_sep["month_end_nav"]) < 1e-12

    gross_cfg = CostConfig(
        commission_rate=0.0,
        slippage_rate=0.0,
        stamp_duty_before_cut=0.0,
        stamp_duty_from_cut=0.0,
        enforce_limit_rules=False,
        enforce_suspend_rules=False,
    )
    old_monthly_by_key = {
        (r["model"], r["return_month"]): float(r["monthly_return"])
        for r in read_csv(ALPHA_DIR / "monthly.csv")
    }
    gross_parity: dict[str, Any] = {}
    for model in MODELS:
        g_out = run_backtest(schedules[model], market, calendar, gross_cfg, initial_nav=1.0)
        diffs = [
            (r["return_month"], abs(r["monthly_return"] - old_monthly_by_key[(model, r["return_month"])]))
            for r in g_out["monthly"]
        ]
        max_m, max_d = max(diffs, key=lambda x: x[1])
        g_cum = compute_metrics(g_out["monthly"], g_out["daily_nav"])["total_return"]
        gross_parity[model] = {
            "gross_total_return": g_cum,
            "max_monthly_diff_vs_old_prototype": max_d,
            "max_diff_month": max_m,
            "months_with_diff_gt_1e9": sum(d > 1e-9 for _, d in diffs),
        }

    slip10_cfg = CostConfig(
        commission_rate=0.0003,
        slippage_rate=0.0010,
        stamp_duty_before_cut=0.0010,
        stamp_duty_from_cut=0.0005,
        enforce_limit_rules=True,
        enforce_suspend_rules=True,
    )

    idx_bars = load_csi300_index(DEFAULT_DATA_ROOT, "20150504", "20251231")
    idx_monthly, idx_full_metrics = compute_index_metrics(idx_bars, schedules["ep_only"], calendar)
    idx_daily = []
    base_idx = idx_bars["20150504"][0]
    for step in schedules["ep_only"]:
        for d in calendar:
            if step["exec_date"] <= d <= step["end_date"]:
                idx_daily.append({"date": d, "return_month": step["return_month"], "nav": idx_bars[d][1] / base_idx})

    periods_spec = [
        ("201505-202512", "201505", "202512"),
        ("201505-201912", "201505", "201912"),
        ("202001-202512", "202001", "202512"),
        ("201505-201512", "201505", "201512"),
    ] + [(str(y), f"{y}01", f"{y}12") for y in range(2016, 2026)]

    summary_main: list[dict[str, Any]] = []
    summary_slip10: list[dict[str, Any]] = []
    all_monthly_main: list[dict[str, Any]] = []
    all_daily_main: list[dict[str, Any]] = []
    all_trades_main: list[dict[str, Any]] = []
    all_blocked_main: list[dict[str, Any]] = []
    recon_report: dict[str, Any] = {}
    blocked_summary: dict[str, Any] = {}

    for label, s_m, e_m in periods_spec:
        summary_main.append(summarize_period(label, "csi300_price_index", idx_monthly, idx_daily, s_m, e_m))

    for model in MODELS:
        out_main = run_backtest(schedules[model], market, calendar, main_cfg, initial_nav=1.0)
        recon_report[model] = independent_reconstruct_ledger(
            out_main["monthly"], out_main["trades"], out_main["holdings"], initial_nav=1.0
        )
        b_counts = Counter((b["side"], b["reason"]) for b in out_main["blocked_events"])
        blocked_summary[model] = {f"{k[0]}:{k[1]}": v for k, v in b_counts.most_common()}

        for r in out_main["monthly"]:
            all_monthly_main.append({"model": model, **r})
        for r in out_main["daily_nav"]:
            all_daily_main.append({"model": model, **r})
        for r in out_main["trades"]:
            all_trades_main.append({"model": model, **r})
        for r in out_main["blocked_events"]:
            all_blocked_main.append({"model": model, **r})

        for label, s_m, e_m in periods_spec:
            summary_main.append(summarize_period(label, model, out_main["monthly"], out_main["daily_nav"], s_m, e_m))

        out_s10 = run_backtest(schedules[model], market, calendar, slip10_cfg, initial_nav=1.0)
        independent_reconstruct_ledger(out_s10["monthly"], out_s10["trades"], out_s10["holdings"], initial_nav=1.0)
        for label, s_m, e_m in periods_spec[:3]:
            summary_slip10.append(summarize_period(label, model, out_s10["monthly"], out_s10["daily_nav"], s_m, e_m))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    p_sum_main = OUT_DIR / "summary_net_main.csv"
    p_sum_s10 = OUT_DIR / "summary_net_slip10bp.csv"
    p_mon = OUT_DIR / "monthly_net_main.csv"
    p_day = OUT_DIR / "daily_nav_net_main.csv"
    p_trd = OUT_DIR / "trades_net_main.csv"
    p_blk = OUT_DIR / "blocked_events_net_main.csv"
    p_cexp = OUT_DIR / "c_exposure_verification.csv"

    write_csv(p_sum_main, summary_main)
    write_csv(p_sum_s10, summary_slip10)
    write_csv(p_mon, all_monthly_main)
    write_csv(p_day, all_daily_main)
    write_csv(p_trd, all_trades_main)
    write_csv(
        p_blk,
        all_blocked_main,
        fieldnames=["model", "return_month", "date", "ts_code", "side", "reason", "desired_notional", "executed_notional"],
    )
    write_csv(p_cexp, c_out["monthly"])

    tracked = [
        targets_path,
        ROOT / "backtest_engine.py",
        ROOT / "test_backtest_engine.py",
        Path(__file__),
        p_sum_main,
        p_sum_s10,
        p_mon,
        p_day,
        p_trd,
        p_blk,
        p_cexp,
    ]

    full_main_table = {r["model"]: r for r in summary_main if r["period"] == "201505-202512"}
    full_s10_table = {r["model"]: r for r in summary_slip10 if r["period"] == "201505-202512"}

    verification = {
        "task": "T04-c_engine_and_5strategy_net_backtest",
        "local_exit_overlay": overlay_audit,
        "result_status": 'conditional_local_exit_reconstruction' if overlay_audit else 'strict_source_coverage',
        "no_new_downloads": True,
        "cost_config_main": {
            "commission_rate_each_side": main_cfg.commission_rate,
            "slippage_rate_each_side": main_cfg.slippage_rate,
            "stamp_duty_before_20230828_sell_only": main_cfg.stamp_duty_before_cut,
            "stamp_duty_from_20230828_sell_only": main_cfg.stamp_duty_from_cut,
            "enforce_limit_rules": True,
            "enforce_suspend_rules": True,
            "cash_return_rate": 0.0,
            "rf_rate": 0.0,
        },
        "csi300_index_note": "000300.SH is a price index excluding dividends; stock returns use adjusted prices including dividends. Excess return vs 000300.SH includes dividend-basis difference.",
        "source_file_counts": market.source_file_counts,
        "c_exposure_verification": {
            "test_months": c_test_months,
            "stamp_duty_202308_rate_verified_10bp": True,
            "stamp_duty_202309_rate_verified_5bp": True,
            "c_zero_100pct_cash_verified": True,
            "independent_ledger_recon": c_recon,
        },
        "gross_parity_check": gross_parity,
        "independent_ledger_reconstruction_main": recon_report,
        "blocked_events_summary_main": blocked_summary,
        "full_period_net_main": full_main_table,
        "full_period_net_slip10bp": full_s10_table,
        "hashes": {str(p.relative_to(ROOT)): digest(p) for p in tracked},
    }

    ver_path = OUT_DIR / "verification.json"
    ver_path.write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=== FULL PERIOD NET MAIN (201505-202512, 5bp slippage) ===")
    for m in ["csi300_price_index"] + MODELS:
        r = full_main_table[m]
        print(
            f"{m:20s} | tot={r['total_return']*100:6.2f}% | ann={r['annualized_return']*100:5.2f}% | "
            f"volD={r['annualized_vol_daily']*100:5.2f}% | shD={r['sharpe_daily']:5.3f} | "
            f"mddD={r['max_drawdown_daily']*100:6.2f}% | mddM={r['max_drawdown_monthly']*100:6.2f}% | "
            f"turn={r['avg_monthly_two_way_turnover']*100:5.2f}% | blk={r['total_blocked_events']}"
        )
    print("\n=== FULL PERIOD NET SENSITIVITY (10bp slippage) ===")
    for m in MODELS:
        r = full_s10_table[m]
        print(
            f"{m:20s} | tot={r['total_return']*100:6.2f}% | ann={r['annualized_return']*100:5.2f}% | "
            f"shD={r['sharpe_daily']:5.3f} | mddD={r['max_drawdown_daily']*100:6.2f}%"
        )
    print("\n=== GROSS PARITY CHECK ===")
    print(json.dumps(gross_parity, ensure_ascii=False, indent=2))
    print("\n=== BLOCKED EVENTS SUMMARY ===")
    print(json.dumps(blocked_summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

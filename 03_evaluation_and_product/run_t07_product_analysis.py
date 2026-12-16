"""私募四档费率净收益测算与基于历史 ADV20 的资金容量情景估算脚本。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fundamental_factors import DEFAULT_DATA_ROOT, load_market_calendar
from run_t04c_net_backtest import read_csv, write_csv

DYN3_DIR = ROOT / "data_audit/dyn3_unified_20261203"
OUT_DIR = ROOT / "data_audit/t07_product_economics"
FIG_DIR = ROOT / "figures/dyn3_20261203"

plt.rcParams.update(
    {
        "font.family": "sans-serif",
        "font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"],
        "font.size": 10,
        "axes.unicode_minus": False,
        "pdf.fonttype": 42,
        "svg.fonttype": "none",
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.linewidth": 0.7,
        "legend.frameon": False,
        "figure.facecolor": "white",
        "savefig.facecolor": "white",
    }
)


def simulate_product_fees(
    daily_rows: list[dict],
    mgmt_fee_ann: float,
    perf_fee_rate: float,
    hurdle_ann: float = 0.0,
) -> dict:
    navs_gross = [float(r["nav"]) for r in daily_rows]
    dates = [r["date"] for r in daily_rows]
    rets_gross = [navs_gross[0] - 1.0] + [navs_gross[i] / navs_gross[i - 1] - 1.0 for i in range(1, len(navs_gross))]

    daily_mgmt = mgmt_fee_ann / 252.0
    nav = 1.0
    hwm = 1.0
    year_start_nav = 1.0
    net_navs = []
    total_mgmt_paid = 0.0
    total_perf_paid = 0.0

    for i, (d, r) in enumerate(zip(dates, rets_gross)):
        nav_before_mgmt = nav * (1.0 + r)
        mgmt_cost = nav_before_mgmt * daily_mgmt
        nav = nav_before_mgmt - mgmt_cost
        total_mgmt_paid += mgmt_cost

        is_year_end = (i == len(dates) - 1) or (dates[i + 1][:4] != d[:4])
        if is_year_end:
            if perf_fee_rate > 0:
                hurdle_base = max(hwm, year_start_nav * (1.0 + hurdle_ann))
                if nav > hurdle_base:
                    perf_cost = (nav - hurdle_base) * perf_fee_rate
                    nav -= perf_cost
                    total_perf_paid += perf_cost
            hwm = max(hwm, nav)
            year_start_nav = nav
        net_navs.append(nav)

    arr = np.asarray(net_navs, dtype=float)
    net_rets = arr / np.r_[1.0, arr[:-1]] - 1.0
    n_months = len({d[:6] for d in dates})
    total_ret = float(arr[-1] - 1.0)
    cagr_m = (1.0 + total_ret) ** (12.0 / n_months) - 1.0
    cagr_252 = (1.0 + total_ret) ** (252.0 / len(net_rets)) - 1.0
    vol = float(np.std(net_rets, ddof=1) * math.sqrt(252.0))
    sharpe = float(np.mean(net_rets) / np.std(net_rets, ddof=1) * math.sqrt(252.0))
    dd_dev = float(np.sqrt(np.mean(np.minimum(net_rets, 0.0) ** 2)))
    sortino = float(np.mean(net_rets) / dd_dev * math.sqrt(252.0)) if dd_dev > 0 else 0.0
    peaks = np.maximum.accumulate(np.r_[1.0, arr])[1:]
    mdd = float(np.min(arr / peaks - 1.0))
    return dict(
        total_return=total_ret,
        cagr_months=cagr_m,
        cagr_252=cagr_252,
        ann_vol=vol,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown=mdd,
        calmar=(cagr_m / abs(mdd)) if mdd < 0 else 0.0,
        cum_mgmt_fee_units=total_mgmt_paid,
        cum_perf_fee_units=total_perf_paid,
        net_navs=net_navs,
    )


def estimate_aum_capacity() -> dict:
    cal = load_market_calendar()
    cal_idx = {d: i for i, d in enumerate(cal)}
    trades = read_csv(DYN3_DIR / "201505_dyn3_bond50_gold50_5bp_trades.csv")
    daily_nav = {r["date"]: float(r["nav"]) for r in read_csv(DYN3_DIR / "201505_dyn3_bond50_gold50_5bp_daily_nav.csv")}

    stock_trades = [t for t in trades if t["return_month"] >= "201901" and t["ts_code"] not in ("511010.SH", "518880.SH")]
    codes = sorted({t["ts_code"] for t in stock_trades})

    amt_by_code: dict[str, dict[str, float]] = {}
    for c in codes:
        m = {}
        for p in sorted((DEFAULT_DATA_ROOT / "daily" / c).glob("*.csv")):
            if p.name[:4].isdigit() and int(p.name[:4]) < 2018:
                continue
            for r in read_csv(p):
                try:
                    a = float(r["amount"]) * 1000.0
                except (ValueError, KeyError, TypeError):
                    continue
                if math.isfinite(a) and a > 0:
                    m[r["trade_date"]] = a
        amt_by_code[c] = m

    nav_dates = sorted(daily_nav)
    prev_nav_map = {}
    for i, d in enumerate(nav_dates):
        prev_nav_map[d] = 1.0 if i == 0 else daily_nav[nav_dates[i - 1]]

    monthly_caps_1pct_1d = []
    monthly_p10_caps_1pct_1d = []
    adv_records = []

    by_rm = defaultdict(list)
    for t in stock_trades:
        by_rm[t["return_month"]].append(t)

    for rm, ts in sorted(by_rm.items()):
        caps = []
        for t in ts:
            c = t["ts_code"]
            d = t["date"]
            notional = float(t["notional"])
            pnav = prev_nav_map.get(d, 1.0)
            tw = notional / pnav if pnav > 0 else 0.0
            if tw <= 1e-6:
                continue
            idx = cal_idx.get(d, -1)
            if idx < 20:
                continue
            win_days = cal[idx - 20 : idx]
            amts = [amt_by_code[c][wd] for wd in win_days if wd in amt_by_code[c]]
            if len(amts) < 10:
                continue
            adv20 = statistics.mean(amts)
            adv_records.append(adv20)
            cap_yi = (0.01 * adv20 / tw) / 1e8
            caps.append(cap_yi)
        if caps:
            caps.sort()
            monthly_caps_1pct_1d.append(caps[0])
            p10_idx = max(0, int(0.10 * len(caps)))
            monthly_p10_caps_1pct_1d.append(caps[p10_idx])

    etf_adv = {}
    from run_dyn3_unified import ETF_ROOT
    for etf in ("511010.SH", "518880.SH"):
        p = ETF_ROOT / f"{etf}_fund_daily.csv"
        rows = [r for r in read_csv(p) if r["trade_date"] >= "20190101"]
        amts = [float(r["amount"]) * 1000.0 for r in rows if r.get("amount") and float(r["amount"]) > 0]
        etf_adv[etf] = statistics.median(amts) / 1e8 if amts else None

    scenarios = []
    base_strict_med = statistics.median(monthly_caps_1pct_1d)
    base_p10_med = statistics.median(monthly_p10_caps_1pct_1d)
    for part in (0.01, 0.02, 0.05):
        for days in (1, 2):
            mult = (part / 0.01) * days
            scenarios.append(
                dict(
                    participation_rate=part,
                    exec_days=days,
                    strict_bottleneck_median_yi=base_strict_med * mult,
                    p10_practical_median_yi=base_p10_med * mult,
                    buf_k30_estimated_yi=base_p10_med * mult * (89.8 / 64.2),
                )
            )
    return dict(
        trades_analyzed=len(adv_records),
        median_stock_adv20_yi=statistics.median(adv_records) / 1e8,
        p10_stock_adv20_yi=float(np.percentile(adv_records, 10)) / 1e8,
        etf_median_daily_turnover_yi=etf_adv,
        strict_bottleneck_1pct_1d_median_yi=base_strict_med,
        p10_practical_1pct_1d_median_yi=base_p10_med,
        scenarios=scenarios,
    )


def plot_t07(fee_curves_19: dict[str, list[float]], dates_19: list[str], cap_info: dict) -> None:
    from datetime import datetime

    dt = [datetime.strptime(d, "%Y%m%d") for d in dates_19]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.5, 5.8), gridspec_kw={"width_ratios": [1.3, 1.0]})

    styles = [
        ("gross_trade_only", "交易扣费后（不含产品费）", "#BB4B45", 2.2, "-"),
        ("inst_1p0_15", "机构费率（1.0% 管理 + 15% HWM）", "#3975A4", 1.7, "-"),
        ("hurdle_1p5_20_h5", "门槛费率（1.5% 管理 + 20% 超5% HWM）", "#C58436", 1.7, "--"),
        ("std_1p5_20", "私募标准（1.5% 管理 + 20% HWM）", "#555B63", 1.7, ":"),
    ]
    for key, label, color, lw, ls in styles:
        ax1.plot(dt, fee_curves_19[key], color=color, lw=lw, ls=ls, label=label)
    ax1.set_ylabel("客户实际累计净值（初始 = 1）")
    ax1.set_title("a  不同私募费率结构下的净值侵蚀（2019—2025）", loc="left", fontsize=12, pad=10)
    ax1.grid(axis="y", color="#E6E7E9", lw=0.6)
    ax1.legend(loc="upper left", fontsize=8.8)

    labels = ["1% 参与\n(1日执行)", "2% 参与\n(1日执行)", "2% 参与\n(2日拆单)", "5% 参与\n(2日拆单)"]
    picks = [
        next(s for s in cap_info["scenarios"] if s["participation_rate"] == 0.01 and s["exec_days"] == 1),
        next(s for s in cap_info["scenarios"] if s["participation_rate"] == 0.02 and s["exec_days"] == 1),
        next(s for s in cap_info["scenarios"] if s["participation_rate"] == 0.02 and s["exec_days"] == 2),
        next(s for s in cap_info["scenarios"] if s["participation_rate"] == 0.05 and s["exec_days"] == 2),
    ]
    x = np.arange(len(labels))
    w = 0.34
    v_std = [p["p10_practical_median_yi"] for p in picks]
    v_buf = [p["buf_k30_estimated_yi"] for p in picks]
    b1 = ax2.bar(x - w / 2, v_std, w, color="#3975A4", label="现行标准版（dyn3 + 一级行业≤4只）")
    b2 = ax2.bar(x + w / 2, v_buf, w, color="#8DAA9D", label="潜在扩容（按换手比例推算）")
    for bars in (b1, b2):
        for bar in bars:
            h = bar.get_height()
            ax2.text(bar.get_x() + bar.get_width() / 2, h + max(v_buf) * 0.02, f"{h:.1f}亿", ha="center", va="bottom", fontsize=8.5)
    ax2.set_xticks(x, labels, fontsize=9)
    ax2.set_ylabel("估算可承载资金规模上限（亿元）")
    ax2.set_ylim(0, max(v_buf) * 1.18)
    ax2.grid(axis="y", color="#E6E7E9", lw=0.6)
    ax2.legend(loc="upper left", fontsize=8.8)
    ax2.set_title("b  基于实际成交额的产品资金容量测算", loc="left", fontsize=12, pad=10)

    fig.suptitle("产品要素分析：私募费率净值侵蚀与流动性容量上限", fontsize=15.5, weight="bold", x=0.06, ha="left")
    fig.text(
        0.06,
        0.02,
        "注：管理费按日计提（年化/252），业绩报酬按自然年末高水位法（HWM）计提；容量基于 2019—2025 实际入选股调仓前 20 日均成交额测算。",
        fontsize=9.5,
        color="#606970",
    )
    fig.subplots_adjust(left=0.06, right=0.97, top=0.84, bottom=0.14, wspace=0.22)
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    for ext in ("png", "pdf", "svg"):
        fig.savefig(FIG_DIR / f"08_产品费率与容量测算_2019_2025.{ext}", dpi=300)
    plt.close(fig)


def product_window(ledger):
    """Start fee accrual at 1, without liquidating the 2018 positions."""
    base = [r for r in ledger if r["date"].startswith("201812")][-1]
    scale = float(base["nav"])
    return [dict(r, nav=float(r["nav"]) / scale) for r in ledger if r["date"] >= "20190101"]


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fee_specs = [
        ("gross_trade_only", "纯交易扣费(0%/0%)", 0.0, 0.0, 0.0),
        ("inst_1p0_15", "机构费率(1.0%/15% HWM)", 0.010, 0.15, 0.0),
        ("hurdle_1p5_20_h5", "门槛费率(1.5%/20%超5% HWM)", 0.015, 0.20, 0.05),
        ("std_1p5_20", "私募标准(1.5%/20% HWM)", 0.015, 0.20, 0.0),
    ]

    fee_rows = []
    fee_curves_19 = {}
    dates_19 = []

    start = "201901"
    ledger = read_csv(DYN3_DIR / "201505_dyn3_bond50_gold50_5bp_daily_nav.csv")
    ds = product_window(ledger)
    dates_19 = [r["date"] for r in ds]
    print(f"\n=== Fee Erosion ({start}-202512, dyn3_bond50_gold50 5bp) ===")
    for key, label, mf, pf, hd in fee_specs:
        res = simulate_product_fees(ds, mf, pf, hd)
        fee_curves_19[key] = res["net_navs"]
        row = {k: v for k, v in res.items() if k != "net_navs"}
        fee_rows.append(dict(horizon=f"{start}-202512", fee_plan=key, label=label, mgmt_fee=mf, perf_fee=pf, hurdle=hd, **row))
        print(
            f"  {label:28s} | Total={res['total_return']:+7.2%}, CAGR={res['cagr_months']:+6.2%}, "
            f"Sh={res['sharpe']:+.3f}, Sortino={res['sortino']:+.3f}, MDD={res['max_drawdown']:+6.2%}"
        )

    write_csv(OUT_DIR / "fee_erosion_summary.csv", fee_rows)

    cap = estimate_aum_capacity()
    write_csv(OUT_DIR / "capacity_scenarios.csv", cap["scenarios"])
    print("\n=== AUM Capacity Estimation (2019-2025 Actual Holdings ADV20) ===")
    print(
        f"  Trades analyzed={cap['trades_analyzed']}, Median Stock ADV20={cap['median_stock_adv20_yi']:.2f}亿元, "
        f"P10 Stock ADV20={cap['p10_stock_adv20_yi']:.2f}亿元"
    )
    for code, amount in cap["etf_median_daily_turnover_yi"].items():
        label = f"{amount:.2f}亿元" if amount is not None else "无成交额字段"
        print(f"  ETF {code} 日成交额中位数: {label}")
    for s in cap["scenarios"]:
        print(
            f"  Part={s['participation_rate']:4.0%}, Days={s['exec_days']}d | "
            f"Strict Bottleneck={s['strict_bottleneck_median_yi']:5.2f}亿元 | "
            f"Practical(P10)={s['p10_practical_median_yi']:5.2f}亿元 | "
            f"With buf_K30={s['buf_k30_estimated_yi']:5.2f}亿元"
        )

    plot_t07(fee_curves_19, dates_19, cap)
    (OUT_DIR / "t07_summary.json").write_text(
        json.dumps(dict(fee_erosion=fee_rows, capacity=cap), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("\nDONE. T07 outputs saved to", OUT_DIR, "and", FIG_DIR / "08_产品费率与容量测算_2019_2025.png")


if __name__ == "__main__":
    main()

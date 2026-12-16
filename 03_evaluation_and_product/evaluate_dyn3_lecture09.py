"""绩效评估（Sortino/CVaR.95）、40组504日配对子区间检验与集中度诊断脚本。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import json
import math
import random
import statistics
from pathlib import Path

import numpy as np
from fundamental_factors import DEFAULT_DATA_ROOT
from run_t04c_net_backtest import load_csi300_index, read_csv, write_csv

ROOT = Path(__file__).resolve().parents[1]
DYN3 = ROOT / "data_audit/dyn3_unified_20261203"
PLAND = ROOT / "data_audit/planD_unified_20261203"


def daily_returns_from_nav(navs: list[float]) -> np.ndarray:
    arr = np.asarray(navs, dtype=float)
    prev = np.r_[1.0, arr[:-1]]
    return arr / prev - 1.0


def lecture09_metrics(rets: np.ndarray, n_months: int | None = None) -> dict:
    t = len(rets)
    wealth = float(np.prod(1.0 + rets))
    total_ret = wealth - 1.0
    cagr_252 = wealth ** (252.0 / t) - 1.0
    cagr_m = (wealth ** (12.0 / n_months) - 1.0) if n_months else cagr_252
    mean_d = float(np.mean(rets))
    std_d = float(np.std(rets, ddof=1))
    vol_ann = std_d * math.sqrt(252.0)
    sharpe = (mean_d / std_d * math.sqrt(252.0)) if std_d > 0 else 0.0
    downside = np.minimum(rets, 0.0)
    downside_dev = float(np.sqrt(np.mean(downside ** 2)))
    sortino = (mean_d / downside_dev * math.sqrt(252.0)) if downside_dev > 0 else 0.0
    curve = np.cumprod(1.0 + rets)
    peaks = np.maximum.accumulate(np.r_[1.0, curve])[1:]
    mdd = float(np.min(curve / peaks - 1.0))
    k = max(1, int(math.ceil(0.05 * t)))
    worst_k = np.sort(rets)[:k]
    cvar_95 = float(-np.mean(worst_k))
    return dict(
        days=t,
        total_return=total_ret,
        cagr_months=cagr_m,
        cagr_252=cagr_252,
        ann_vol=vol_ann,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown=mdd,
        cvar_95=cvar_95,
    )


def load_series(start: str) -> dict[str, tuple[list[str], np.ndarray, int]]:
    out = {}
    specs = [
        ("dyn3_bond50_gold50", DYN3 / f"{start}_dyn3_bond50_gold50_5bp_daily_nav.csv", DYN3 / f"{start}_dyn3_bond50_gold50_5bp_monthly.csv"),
        ("dyn3_cash", DYN3 / f"{start}_dyn3_cash_5bp_daily_nav.csv", DYN3 / f"{start}_dyn3_cash_5bp_monthly.csv"),
        ("planD_bond50_gold50", PLAND / f"{start}_planD_bond50_gold50_5bp_daily_nav.csv", PLAND / f"{start}_planD_bond50_gold50_5bp_monthly.csv"),
        ("ep_only", DYN3 / f"{start}_ep_only_5bp_daily_nav.csv", DYN3 / f"{start}_ep_only_5bp_monthly.csv"),
    ]
    dates_ref = None
    first_exec = None
    last_end = None
    n_months = None
    for name, dp, mp in specs:
        ds = read_csv(dp)
        ms = read_csv(mp)
        dates = [r["date"] for r in ds]
        rets = daily_returns_from_nav([float(r["nav"]) for r in ds])
        out[name] = (dates, rets, len(ms))
        if name == "dyn3_bond50_gold50":
            dates_ref = dates
            first_exec = ms[0]["exec_date"]
            last_end = ms[-1]["end_date"]
            n_months = len(ms)

    cache = DYN3 / "benchmark_nav.csv"
    if (DEFAULT_DATA_ROOT / "index").is_dir():
        bars = load_csi300_index(DEFAULT_DATA_ROOT, first_exec, last_end)
        missing = [d for d in dates_ref if d not in bars]
        if missing:
            raise ValueError(f"Incomplete CSI300 index directory, first missing date {missing[0]}")
        idx_navs = [bars[d][1] / bars[first_exec][0] for d in dates_ref]
    else:
        bench = {row["date"]: float(row["nav"]) for row in read_csv(cache)
                 if row["horizon"] == first_exec[:6]}
        if set(bench) != set(dates_ref):
            raise ValueError(f"Benchmark dates mismatch for {first_exec}: {cache}")
        idx_navs = [bench[d] for d in dates_ref]
    out["csi300"] = (dates_ref, daily_returns_from_nav(idx_navs), n_months)
    return out


PERIODS = (("201505", "202512", 128), ("201505", "201812", 44), ("201901", "202512", 84))


def segment(dates, returns, start, end):
    # Returns are calculated BEFORE slicing so the first overnight P&L survives.
    from bisect import bisect_left, bisect_right
    lo = bisect_left(dates, start + "01")
    hi = bisect_right(dates, end + "31")
    if lo >= hi or dates[lo][:6] != start or dates[hi - 1][:6] != end:
        raise ValueError(f"Incomplete segment {start}-{end}")
    return dates[lo:hi], returns[lo:hi]


def main() -> None:
    s15 = load_series("201505")
    reference = s15["dyn3_bond50_gold50"][0]
    if reference != sorted(set(reference)):
        raise ValueError("Invalid trading calendar")
    metric_rows, pressure = [], []
    for name, (dates, returns, _) in s15.items():
        if dates != reference:
            raise ValueError(f"Calendar mismatch: {name}")
        folder = PLAND if name == "planD_bond50_gold50" else DYN3
        monthly = [] if name == "csi300" else read_csv(folder / f"201505_{name}_5bp_monthly.csv")
        for start, end, count in PERIODS:
            days, part = segment(dates, returns, start, end)
            if len({d[:6] for d in days}) != count:
                raise ValueError(f"Missing month in {name}")
            m = lecture09_metrics(part, count)
            turn = [float(r["two_way_turnover_ratio"]) for r in monthly if start <= r["return_month"] <= end]
            if name != "csi300" and len(turn) != count:
                raise ValueError(f"Missing turnover in {name}")
            metric_rows.append(dict(horizon=f"{start}-{end}", strategy=name, months=count,
                                    avg_monthly_two_way_turnover=statistics.mean(turn) if turn else None,
                                    calmar=m["cagr_months"] / abs(m["max_drawdown"]) if m["max_drawdown"] else None,
                                    **m))
            print(f"{start}-{end} {name}: {m['total_return']:+.2%}, CAGR {m['cagr_months']:.2%}")
            if name in ("dyn3_bond50_gold50", "dyn3_cash"):
                pressure.append(dict(horizon=f"{start}-{end}", strategy=name, slippage_bp=5, **m))
    stress = read_csv(DYN3 / "201505_dyn3_bond50_gold50_10bp_daily_nav.csv")
    if [r["date"] for r in stress] != reference:
        raise ValueError("Stress calendar mismatch")
    returns = daily_returns_from_nav([float(r["nav"]) for r in stress])
    for start, end, count in PERIODS:
        _, part = segment(reference, returns, start, end)
        pressure.append(dict(horizon=f"{start}-{end}", strategy="dyn3_bond50_gold50",
                             slippage_bp=10, **lecture09_metrics(part, count)))
    write_csv(DYN3 / "lecture09_metrics.csv", metric_rows)
    write_csv(DYN3 / "continuous_stress.csv", pressure)

    dates = s15["dyn3_bond50_gold50"][0]
    n_days = len(dates)
    win_len = 504
    rng = random.Random(20261203)
    starts = sorted(rng.sample(range(0, n_days - win_len + 1), 40))

    paired_rows = []
    for i, st in enumerate(starts, 1):
        ed = st + win_len
        md = lecture09_metrics(s15["dyn3_bond50_gold50"][1][st:ed])
        mp = lecture09_metrics(s15["planD_bond50_gold50"][1][st:ed])
        me = lecture09_metrics(s15["ep_only"][1][st:ed])
        mi = lecture09_metrics(s15["csi300"][1][st:ed])
        paired_rows.append(
            dict(
                sample_id=i,
                start_date=dates[st],
                end_date=dates[ed - 1],
                dyn3_sharpe=md["sharpe"],
                planD_sharpe=mp["sharpe"],
                ep_sharpe=me["sharpe"],
                csi300_sharpe=mi["sharpe"],
                dyn3_cagr=md["cagr_252"],
                planD_cagr=mp["cagr_252"],
                ep_cagr=me["cagr_252"],
                csi300_cagr=mi["cagr_252"],
                dyn3_mdd=md["max_drawdown"],
                planD_mdd=mp["max_drawdown"],
                ep_mdd=me["max_drawdown"],
                csi300_mdd=mi["max_drawdown"],
                diff_sh_vs_planD=md["sharpe"] - mp["sharpe"],
                diff_sh_vs_ep=md["sharpe"] - me["sharpe"],
                diff_sh_vs_csi300=md["sharpe"] - mi["sharpe"],
            )
        )
    write_csv(DYN3 / "lecture09_paired_40x504d.csv", paired_rows)

    def summarize_diff(col: str) -> dict:
        vals = [r[col] for r in paired_rows]
        wins = sum(1 for v in vals if v > 0)
        return dict(
            n_valid=len(vals),
            n_win=wins,
            win_rate=wins / len(vals),
            median_diff=statistics.median(vals),
            mean_diff=statistics.mean(vals),
            q25=float(np.percentile(vals, 25)),
            q75=float(np.percentile(vals, 75)),
        )

    paired_summary = {
        "vs_planD_bond50_gold50": summarize_diff("diff_sh_vs_planD"),
        "vs_ep_only": summarize_diff("diff_sh_vs_ep"),
        "vs_csi300": summarize_diff("diff_sh_vs_csi300"),
    }
    print("\n=== Lecture 09 Paired 40 x 504d Subperiods (seed=20261203) ===")
    for k, v in paired_summary.items():
        print(f"  dyn3 {k:22s}: WinRate={v['win_rate']:5.1%} ({v['n_win']}/{v['n_valid']}), MedianΔSharpe={v['median_diff']:+.3f}, IQR=[{v['q25']:+.3f}, {v['q75']:+.3f}]")

    obs_path = ROOT / "data_audit/dyn3_cross_section_20261203/regression_observations.csv"
    outlier_summary = {}
    if obs_path.exists():
        obs_by_m = {}
        for r in read_csv(obs_path):
            obs_by_m[(r["return_month"], r["ts_code"])] = float(r["realized_open_to_close"])
        holdings = read_csv(DYN3 / "201505_dyn3_bond50_gold50_5bp_holdings.csv")
        by_m = {}
        for h in holdings:
            if h["ts_code"] in ("511010.SH", "518880.SH"):
                continue
            by_m.setdefault(h["return_month"], set()).add(h["ts_code"])
        full_ew = []
        trim2_ew = []
        for rm, codes_m in sorted(by_m.items()):
            rets_s = [obs_by_m[(rm, c)] for c in sorted(codes_m) if (rm, c) in obs_by_m]
            if len(rets_s) >= 10:
                rets_s.sort()
                full_ew.append(statistics.mean(rets_s))
                trim2_ew.append(statistics.mean(rets_s[:-2]))
        if len(full_ew) != 128:
            raise ValueError("Rebuild full-period attribution before concentration analysis")
        cagr_full = math.prod(1.0 + x for x in full_ew) ** (12.0 / len(full_ew)) - 1.0
        cagr_trim2 = math.prod(1.0 + x for x in trim2_ew) ** (12.0 / len(trim2_ew)) - 1.0
        outlier_summary = dict(
            months=len(full_ew),
            stock_sleeve_ew_cagr=cagr_full,
            ex_top2_monthly_winners_cagr=cagr_trim2,
            note=(
                "Ex-post concentration diagnostic removing the 2 highest-return stocks each month "
                f"(Lecture 09 p.31-32): EW CAGR {cagr_full:+.2%} vs {cagr_trim2:+.2%}, indicating right-skewed "
                "returns with material reliance on top monthly winners (ex-post trimming also introduces "
                "selection bias, so this serves as a concentration risk diagnostic rather than proof of invalidity)."
            ),
        )
        print(f"\n=== Lecture 09 Outlier Check (201505-202512 stock sleeve) ===\n  Full EW CAGR={cagr_full:+.2%} | Ex-Top2 Winners Each Month={cagr_trim2:+.2%}")

    report = dict(
        course_reference="lecture09_backtest_performance.pdf (p.6 metrics, p.31-32 outlier check, p.67-72 & p.90-92 paired subperiod evaluation)",
        seed=20261203,
        subperiod_days=win_len,
        paired_summary=paired_summary,
        outlier_summary=outlier_summary,
    )
    (DYN3 / "lecture09_evaluation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

"""基于平均总资产的应计质量因子计算与按报表类型分组排名模块。"""

from __future__ import annotations

import csv
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import project_paths as _project_paths

from backtest_engine import CostConfig, MarketDataAdapter, compute_metrics, rebalance_step
from fundamental_factors import (
    DEFAULT_DATA_ROOT,
    compute_disclosure_and_available_date,
    find_latest_available_period,
    index_statement_rows,
    load_market_calendar,
    previous_annual_period,
    previous_year_period,
    select_period_field,
)
from local_exit_quotes import apply_local_exit_quotes
from model_composition import _rank
from run_t04c_net_backtest import load_csi300_index, read_csv, write_csv

OUT = Path(__file__).resolve().parent


class FullAccrualStore:

    def __init__(self, calendar: list[str], root: Path):
        self.calendar = calendar
        self.root = root
        self.cache: dict[str, tuple[dict, list[dict]]] = {}

    def load(self, code: str):
        if code in self.cache:
            return self.cache[code]
        tables: dict[str, list[dict]] = {}
        for api in ("income", "balancesheet", "cashflow"):
            rows: list[dict] = []
            folder = self.root / "financial" / api / code
            if folder.exists():
                for path in sorted(folder.glob("*.csv")):
                    with path.open(encoding="utf-8-sig", newline="") as f:
                        for r in csv.DictReader(f):
                            if r["ts_code"] == code:
                                rows.append(r)
            tables[api] = rows
        indices = {
            "cfo": index_statement_rows(
                tables["cashflow"], "n_cashflow_act", self.calendar, source_file=f"cashflow/{code}"
            ),
            "n_income": index_statement_rows(
                tables["income"], "n_income", self.calendar, source_file=f"income/{code}"
            ),
            "total_assets": index_statement_rows(
                tables["balancesheet"], "total_assets", self.calendar, source_file=f"balancesheet/{code}"
            ),
        }
        self.cache[code] = (indices, tables["cashflow"])
        return self.cache[code]

    def compute(self, code: str, formation_date: str) -> dict:
        indices, cf_rows = self.load(code)
        q = find_latest_available_period(indices["cfo"], formation_date)
        res = {"accrual_valid": False, "neg_accrual_raw": None, "comp_type": "", "max_available_date": ""}
        if not q:
            return res

        avail_dates: list[str] = []

        def select(field: str, period: str) -> float:
            s = select_period_field(indices[field], period, formation_date)
            if s.status != "ok" or s.value_yuan is None:
                raise ValueError(f"{field}:{period}:{s.status}")
            assert s.available_date <= formation_date
            avail_dates.append(s.available_date)
            return float(s.value_yuan)

        def ttm(field: str, period: str) -> float:
            v = select(field, period)
            if period.endswith("1231"):
                return v
            return v + select(field, previous_annual_period(period)) - select(field, previous_year_period(period))

        ct_candidates = []
        for r in cf_rows:
            if r.get("end_date") != q or r.get("report_type") != "1":
                continue
            disc, avail = compute_disclosure_and_available_date(r, self.calendar)
            if avail and avail <= formation_date:
                ct_candidates.append((disc, r.get("comp_type", "").strip()))
        if not ct_candidates:
            return res
        latest_disc = max(d for d, _ in ct_candidates)
        cts = {c for d, c in ct_candidates if d == latest_disc and c}
        if len(cts) != 1:
            return res
        res["comp_type"] = next(iter(cts))

        try:
            cfo_ttm = ttm("cfo", q)
            ni_ttm = ttm("n_income", q)
            qp = previous_year_period(q)
            a0 = select("total_assets", q)
            a1 = select("total_assets", qp)
            avg_a = 0.5 * (a0 + a1)
            if a0 > 0 and a1 > 0 and avg_a > 0:
                neg_acc = -(ni_ttm - cfo_ttm) / avg_a
                if math.isfinite(neg_acc):
                    res["accrual_valid"] = True
                    res["neg_accrual_raw"] = neg_acc
        except ValueError:
            pass

        res["max_available_date"] = max(avail_dates) if avail_dates else ""
        return res


def rank_within_groups(rows: list[dict], value_key: str, group_key: str) -> dict[str, float]:
    scores: dict[str, float] = {}
    by_grp: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_grp[r[group_key]].append(r)
    for grp_rows in by_grp.values():
        scores.update(_rank(grp_rows, value_key))
    return scores


def run_monthly_sim(
    name: str,
    start_rm: str,
    end_rm: str,
    month_meta: list[tuple[str, str, str]],
    targets_by_rm: dict[str, dict[str, float]],
    market: MarketDataAdapter,
    calendar: list[str],
    cost_cfg: CostConfig,
    *,
    c_by_rm: dict[str, float] | None = None,
    fixed_c: float | None = None,
) -> dict[str, Any]:
    active_meta = [(rm, fd, ed) for rm, fd, ed in month_meta if start_rm <= rm <= end_rm]
    first_exec = active_meta[0][2]
    last_date = [d for d in calendar if d[:6] == end_rm][-1]
    exec_to_rm = {ed: rm for rm, _, ed in active_meta}
    cal_sim = [d for d in calendar if first_exec <= d <= last_date]
    month_ends = {d for i, d in enumerate(cal_sim) if i + 1 == len(cal_sim) or cal_sim[i + 1][:6] != d[:6]}

    pos: dict[str, float] = {}
    cash = 1.0
    prev_m_nav = 1.0
    daily_rows: list[dict[str, Any]] = []
    monthly_rows: list[dict[str, Any]] = []
    trades_all: list[dict[str, Any]] = []
    c_used: list[float] = []

    m_turn = m_comm = m_stamp = m_slip = m_cost = 0.0
    m_blk = 0

    for d in cal_sim:
        if d in exec_to_rm:
            rm = exec_to_rm[d]
            q_map = targets_by_rm[rm]
            if c_by_rm is not None:
                c_val = c_by_rm[rm]
            elif fixed_c is not None:
                c_val = fixed_c
            else:
                c_val = 1.0
            c_used.append(c_val)
            target_w = {k: c_val * v for k, v in q_map.items() if v > 0.0}
            res = rebalance_step(pos, cash, target_w, market, d, cost_cfg)
            pos = res["positions"]
            cash = res["cash"]
            m_turn = res["two_way_turnover_ratio"]
            m_comm = res["commission"]
            m_stamp = res["stamp_duty"]
            m_slip = res["slippage"]
            m_cost = res["total_cost"]
            m_blk = len(res["blocked_events"])
            for t in res["trades"]:
                t["strategy"] = name
                t["return_month"] = d[:6]
                trades_all.append(t)

        sv = sum(q * market.mark(c, d, "close")[0] for c, q in pos.items())
        nav_d = cash + sv
        daily_rows.append(
            {
                "strategy": name,
                "date": d,
                "return_month": d[:6],
                "nav": nav_d,
                "stock_value": sv,
                "cash": cash,
                "stock_weight": sv / nav_d if nav_d > 0 else 0.0,
            }
        )
        if d in month_ends:
            monthly_rows.append(
                {
                    "strategy": name,
                    "return_month": d[:6],
                    "end_date": d,
                    "month_end_nav": nav_d,
                    "monthly_return": nav_d / prev_m_nav - 1.0,
                    "cash": cash,
                    "stock_weight_end": sv / nav_d if nav_d > 0 else 0.0,
                    "two_way_turnover_ratio": m_turn,
                    "commission": m_comm,
                    "stamp_duty": m_stamp,
                    "slippage": m_slip,
                    "total_cost": m_cost,
                    "blocked_count": m_blk,
                }
            )
            prev_m_nav = nav_d

    r_pos: dict[str, float] = {}
    r_cash = 1.0
    t_by_d: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades_all:
        t_by_d[t["date"]].append(t)
    max_err = 0.0
    for dr in daily_rows:
        d = dr["date"]
        for t in t_by_d.get(d, []):
            c = t["ts_code"]
            if t["side"] == "SELL":
                r_cash += float(t["notional"]) - float(t["total_cost"])
            else:
                r_cash -= float(t["notional"]) + float(t["total_cost"])
            r_pos[c] = r_pos.get(c, 0.0) + float(t["adjusted_units_delta"])
            if abs(r_pos[c]) < 1e-12:
                r_pos.pop(c, None)
        r_sv = sum(q * market.mark(c, d, "close")[0] for c, q in r_pos.items())
        max_err = max(max_err, abs((r_cash + r_sv) - dr["nav"]), abs(r_cash - dr["cash"]))

    metrics = compute_metrics(monthly_rows, daily_rows)
    mdd = metrics["max_drawdown_daily"]
    calmar = metrics["annualized_return"] / abs(mdd) if mdd < 0 else 0.0
    metrics.update(
        {
            "strategy": name,
            "calmar_daily": calmar,
            "avg_target_exposure": statistics.mean(c_used),
            "avg_actual_exposure": statistics.mean(r["stock_weight"] for r in daily_rows),
            "max_recon_err": max_err,
        }
    )

    by_yr: dict[str, list[float]] = defaultdict(list)
    for r in monthly_rows:
        by_yr[r["return_month"][:4]].append(r["monthly_return"])
    yearly = {}
    for y, rs in sorted(by_yr.items()):
        nav = 1.0
        for x in rs:
            nav *= 1.0 + x
        yearly[y] = nav - 1.0

    return {
        "metrics": metrics,
        "yearly": yearly,
        "daily": daily_rows,
        "monthly": monthly_rows,
    }


def compute_csi300_summary(
    bars: dict[str, tuple[float, float]],
    start_rm: str,
    end_rm: str,
    month_meta: list[tuple[str, str, str]],
    calendar: list[str],
) -> tuple[dict[str, Any], dict[str, float]]:
    active_meta = [(rm, fd, ed) for rm, fd, ed in month_meta if start_rm <= rm <= end_rm]
    first_exec = active_meta[0][2]
    last_date = [d for d in calendar if d[:6] == end_rm][-1]
    cal_sim = [d for d in calendar if first_exec <= d <= last_date and d in bars]
    base = bars[first_exec][0]
    d_rows = [{"nav": bars[d][1] / base} for d in cal_sim]
    month_ends = {d for i, d in enumerate(cal_sim) if i + 1 == len(cal_sim) or cal_sim[i + 1][:6] != d[:6]}
    m_rows: list[dict[str, Any]] = []
    by_yr: dict[str, list[float]] = defaultdict(list)
    prev = 1.0
    for d in cal_sim:
        if d in month_ends:
            nav = bars[d][1] / base
            ret = nav / prev - 1.0
            m_rows.append(
                {
                    "monthly_return": ret,
                    "two_way_turnover_ratio": 0.0,
                    "commission": 0.0,
                    "stamp_duty": 0.0,
                    "slippage": 0.0,
                    "total_cost": 0.0,
                    "blocked_count": 0,
                }
            )
            by_yr[d[:4]].append(ret)
            prev = nav
    metrics = compute_metrics(m_rows, d_rows)
    mdd = metrics["max_drawdown_daily"]
    metrics.update(
        {
            "strategy": "csi300_price_index",
            "calmar_daily": metrics["annualized_return"] / abs(mdd) if mdd < 0 else 0.0,
            "avg_target_exposure": 1.0,
            "avg_actual_exposure": 1.0,
            "max_recon_err": 0.0,
        }
    )
    yearly = {}
    for y, rs in sorted(by_yr.items()):
        nav = 1.0
        for x in rs:
            nav *= 1.0 + x
        yearly[y] = nav - 1.0
    return metrics, yearly


def main() -> None:
    only_2019 = "--only-2019" in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    calendar = load_market_calendar()
    cal_idx = {d: i for i, d in enumerate(calendar)}

    t04b = read_csv(ROOT / "data_audit/t04b_targets_2015_2025/all_period_eligibility_scores.csv")
    groups: dict[str, list[dict]] = defaultdict(list)
    all_codes: set[str] = set()
    min_rm = "201801" if only_2019 else "201505"
    for r in t04b:
        if r["return_month"] >= min_rm:
            groups[r["return_month"]].append(r)
            all_codes.add(r["ts_code"])

    min_yr = 2017 if only_2019 else 2015
    print(f"Loading market data for {len(all_codes)} CSI300 stocks ({min_yr}-2025)...", flush=True)
    market = MarketDataAdapter.from_csi300_root(
        all_codes, data_root=DEFAULT_DATA_ROOT, min_year=min_yr, max_year=2025
    )
    overlay_report = apply_local_exit_quotes(market, OUT) if not only_2019 else {}
    overlay_count = len(overlay_report.get("rows", [])) if isinstance(overlay_report, dict) else 0
    print("Local exit overlay applied:", overlay_count, "quotes", flush=True)

    store = FullAccrualStore(calendar, DEFAULT_DATA_ROOT)

    def adj_close(code: str, date: str) -> float | None:
        entry = market._bars.get(code)
        if not entry:
            return None
        bar = entry[1].get(date)
        return bar.adj_close if bar else None

    month_meta: list[tuple[str, str, str]] = []
    targets_ep_only: dict[str, dict[str, float]] = {}
    targets_l1: dict[str, dict[str, float]] = {}
    targets_l12: dict[str, dict[str, float]] = {}
    coverage_rows: list[dict[str, Any]] = []
    l2_fallback_months: list[str] = []

    for rm, members in sorted(groups.items()):
        fdate = members[0]["formation_date"]
        exec_date = members[0]["planned_execution_date"]
        month_meta.append((rm, fdate, exec_date))

        idx = cal_idx[fdate]
        d21 = calendar[idx - 21] if idx >= 21 else None
        d126 = calendar[idx - 126] if idx >= 126 else None

        ep_elig = [m for m in members if m["ep_valid"] == "True"]
        ep_solo_sc = _rank([{"ts_code": m["ts_code"], "ep": float(m["ep_raw"])} for m in ep_elig], "ep")
        ep_top20 = sorted(ep_solo_sc.items(), key=lambda x: (-x[1], x[0]))[:20]
        targets_ep_only[rm] = {c: 0.05 for c, _ in ep_top20}

        enriched = []
        for m in members:
            code = m["ts_code"]
            if m["ep_valid"] != "True":
                continue
            acc = store.compute(code, fdate)
            assert acc["max_available_date"] <= fdate
            if not acc["accrual_valid"]:
                continue
            pm1 = adj_close(code, d21) if d21 else None
            pm0 = adj_close(code, d126) if d126 else None
            mom = (pm1 / pm0 - 1.0) if (pm1 and pm0 and pm0 > 0) else None
            enriched.append(
                {
                    "ts_code": code,
                    "ep_raw": float(m["ep_raw"]),
                    "neg_accrual_raw": acc["neg_accrual_raw"],
                    "comp_type": acc["comp_type"],
                    "mom": mom,
                }
            )

        coverage_rows.append(
            {
                "return_month": rm,
                "formation_date": fdate,
                "ep_valid": len(ep_elig),
                "ep_acc_valid": len(enriched),
            }
        )
        ep_sc = _rank(enriched, "ep_raw")
        acc_sc = rank_within_groups(enriched, "neg_accrual_raw", "comp_type")
        scored = [
            (r["ts_code"], 0.5 * ep_sc[r["ts_code"]] + 0.5 * acc_sc[r["ts_code"]], r["mom"])
            for r in enriched
        ]
        scored.sort(key=lambda x: (-x[1], x[0]))
        top20 = scored[:20]
        targets_l1[rm] = {c: 0.05 for c, _, _ in top20}

        if all(m is not None for _, _, m in top20):
            mom_rank = _rank([{"ts_code": c, "mom": m} for c, _, m in top20], "mom")
            w_map = {c: 0.05 * (1.0 + 0.25 * (2.0 * mom_rank[c] - 1.0)) for c, _, _ in top20}
            s_w = sum(w_map.values())
            targets_l12[rm] = {c: w / s_w for c, w in w_map.items()}
        else:
            l2_fallback_months.append(rm)
            targets_l12[rm] = {c: 0.05 for c, _, _ in top20}

    missing_exits: list[dict[str, str]] = []
    seen_missing: set[tuple[str, str]] = set()
    for sched_name, tgt_map in (("ep_only", targets_ep_only), ("l1_ep50_acc50", targets_l1)):
        prev_codes: set[str] = set()
        for rm, fdate, exec_date in month_meta:
            curr_codes = set(tgt_map[rm])
            for c in sorted(prev_codes | curr_codes):
                entry = market._bars.get(c)
                has_bar = bool(entry and exec_date in entry[1])
                yr = int(exec_date[:4])
                cov = (market._file_coverage or {}).get(c, {}).get(yr, set())
                missing_kinds = [k for k in ("adj_factor", "daily") if k not in cov]
                if not has_bar and missing_kinds:
                    if (c, exec_date) not in seen_missing:
                        seen_missing.add((c, exec_date))
                        missing_exits.append(
                            {
                                "ts_code": c,
                                "exit_date": exec_date,
                                "return_month": rm,
                                "triggered_by": sched_name,
                                "missing_kinds": ",".join(missing_kinds),
                            }
                        )
            prev_codes = curr_codes

    write_csv(OUT / "missing_exit_quotes.csv", missing_exits) if missing_exits else None
    print(f"Missing annual exit-quote gaps across 2015-2025: {len(missing_exits)}", flush=True)
    for item in missing_exits:
        print("  GAP:", item, flush=True)

    can_run_2015 = (not only_2019) and (len(missing_exits) == 0)
    shadow_start_rm = "201505" if can_run_2015 else "201801"
    print(f"Running continuous shadow NAV from {shadow_start_rm}..202512 (can_run_2015={can_run_2015})", flush=True)

    shadow_res = run_monthly_sim(
        "shadow_l12_5bp",
        shadow_start_rm,
        "202512",
        month_meta,
        targets_l12,
        market,
        calendar,
        CostConfig(slippage_rate=5 / 10000),
    )
    sig_dates = [r["date"] for r in shadow_res["daily"]]
    sig_vals = [r["nav"] for r in shadow_res["daily"]]
    sig_idx = {d: i for i, d in enumerate(sig_dates)}

    c_schedule: dict[str, float] = {}
    c_log: list[dict[str, Any]] = []
    for rm, fdate, exec_date in month_meta:
        if fdate in sig_idx and sig_idx[fdate] + 1 >= 21:
            hist = sig_vals[: sig_idx[fdate] + 1]
            from run_t04g_layer3_round2 import calc_monthly_c
            info = calc_monthly_c(hist, mode="vol_only", target_vol=0.15)
            c_val = info["C"]
            sigma = info["sigma_ann"]
            warmup_fallback = False
        else:
            c_val = 1.0
            sigma = None
            warmup_fallback = True
        c_schedule[rm] = c_val
        c_log.append(
            {
                "return_month": rm,
                "formation_date": fdate,
                "exec_date": exec_date,
                "sigma_20d_ann": sigma,
                "target_C": c_val,
                "warmup_fallback": warmup_fallback,
            }
        )

    bars = load_csi300_index(DEFAULT_DATA_ROOT, "20150105", "20251231")

    if can_run_2015:
        horizons = [
            ("201505-202512", "201505", "202512"),
            ("201601-202512", "201601", "202512"),
            ("201901-202512", "201901", "202512"),
        ]
    else:
        horizons = [
            ("201901-202512", "201901", "202512"),
        ]

    summary_rows: list[dict[str, Any]] = []
    yearly_rows: list[dict[str, Any]] = []

    for h_label, s_rm, e_rm in horizons:
        avg_c = statistics.mean(c_schedule[rm] for rm, _, _ in month_meta if s_rm <= rm <= e_rm)
        print(f"\n================ {h_label} (avg target C = {avg_c:.3%}) ================", flush=True)
        for bp in (5, 10):
            cfg = CostConfig(slippage_rate=bp / 10000)
            runs = [
                ("ep_only", targets_ep_only, None, None),
                ("l1_ep50_acc50", targets_l1, None, None),
                ("l12_ep50_acc50_a025", targets_l12, None, None),
                ("l123_monthly_vol_shadow", targets_l12, c_schedule, None),
                ("fixed_matched_exposure", targets_l12, None, avg_c),
            ]
            for name, tgt, c_map, f_c in runs:
                res = run_monthly_sim(name, s_rm, e_rm, month_meta, tgt, market, calendar, cfg, c_by_rm=c_map, fixed_c=f_c)
                m = res["metrics"]
                assert m["max_recon_err"] < 1e-9, f"Ledger error on {h_label} {bp}bp {name}: {m['max_recon_err']}"
                summary_rows.append({"horizon": h_label, "slippage_bp": bp, **m})
                if bp == 5:
                    yearly_rows.append({"horizon": h_label, "strategy": name, **res["yearly"]})
                    print(
                        f"  [ 5bp] {name:24s}: total={m['total_return']:+7.2%}, CAGR={m['annualized_return']:+6.2%}, "
                        f"vol={m['annualized_vol_daily']:5.2%}, sharpe={m['sharpe_daily']:+.3f}, "
                        f"mdd={m['max_drawdown_daily']:+6.2%}, calmar={m['calmar_daily']:.3f}, "
                        f"exp={m['avg_actual_exposure']:5.1%}, turn={m['avg_monthly_two_way_turnover']:5.1%}",
                        flush=True,
                    )
                else:
                    print(
                        f"  [10bp] {name:24s}: total={m['total_return']:+7.2%}, CAGR={m['annualized_return']:+6.2%}, "
                        f"sharpe={m['sharpe_daily']:+.3f}, mdd={m['max_drawdown_daily']:+6.2%}",
                        flush=True,
                    )

        idx_m, idx_y = compute_csi300_summary(bars, s_rm, e_rm, month_meta, calendar)
        summary_rows.append({"horizon": h_label, "slippage_bp": 0, **idx_m})
        yearly_rows.append({"horizon": h_label, "strategy": "csi300_price_index", **idx_y})
        print(
            f"  [ idx] {'csi300_price_index':24s}: total={idx_m['total_return']:+7.2%}, CAGR={idx_m['annualized_return']:+6.2%}, "
            f"vol={idx_m['annualized_vol_daily']:5.2%}, sharpe={idx_m['sharpe_daily']:+.3f}, "
            f"mdd={idx_m['max_drawdown_daily']:+6.2%}, calmar={idx_m['calmar_daily']:.3f}",
            flush=True,
        )

    write_csv(OUT / "summary.csv", summary_rows)
    write_csv(OUT / "yearly_5bp.csv", yearly_rows, fieldnames=list(dict.fromkeys(k for r in yearly_rows for k in r)))
    write_csv(OUT / "layer3_exposure_schedule.csv", c_log)
    write_csv(OUT / "coverage.csv", coverage_rows)
    (OUT / "verification.json").write_text(
        json.dumps(
            {
                "status": "completed full 3-layer backtest (ep50_acc50 + mom_a025 + monthly_vol_shadow)",
                "l2_fallback_months_count": len(l2_fallback_months),
                "l2_fallback_months": l2_fallback_months,
                "local_exit_overlay_quotes_loaded": overlay_count,
                "max_recon_err_all_runs": max(r["max_recon_err"] for r in summary_rows),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print("\nALL DONE. Saved to", OUT, flush=True)


if __name__ == "__main__":
    main()

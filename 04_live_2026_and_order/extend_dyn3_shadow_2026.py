"""2026 年连续影子净值续算与月度目标建仓清单导出脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
from pathlib import Path

from scipy.stats import spearmanr

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "experiments/ep50_acc50_full_chain_20261202"))
from run_full_chain import rank_within_groups
from run_t04c_net_backtest import read_csv, write_csv
from fundamental_factors import (
    index_statement_rows,
    select_period_field,
    find_latest_available_period,
    previous_annual_period,
    previous_year_period,
    compute_disclosure_and_available_date,
)
from backtest_engine import MarketDataAdapter, QuoteBar, CostConfig, run_backtest
from model_composition import _rank
from planD_portfolio import capped_inverse_vol, shadow_exposure, ETFS
from generate_xueqiu_order import account_order_weights
from run_dyn3_unified import normalize_dynamic_weights
from sector_mapping import STOCK_BASIC_PATH, load_sector_map, select_top_n_with_sector_cap

DATA = ROOT / "data_live/planD_2026"
HISTORY = ROOT / "data_audit/dyn3_unified_20261203"
OUT = ROOT / "data_audit/dyn3_live_2026"
XUEQIU_OUT = ROOT / "experiments/xueqiu_live_order"


class Inputs:
    def __init__(self) -> None:
        audit = DATA / "download_audit.json"
        if not audit.exists():
            raise ValueError("Run prepare_planD_live_2026.py first")
        self.audit = json.loads(audit.read_text(encoding="utf-8"))
        self.refs = {r["relative"]: Path(r["source"]) for r in self.audit.get("reused", [])}
        self.used = set()

    def read(self, relative: str) -> list[dict]:
        local = DATA / relative
        if local.exists():
            p = local
        else:
            p = self.refs.get(relative, local)
            if not p.exists():
                s = str(p).replace("\\", "/")
                if s.startswith("D:/spyder/data/csi300_live/"):
                    p = STOCK_BASIC_PATH.parents[1] / s.split("D:/spyder/data/csi300_live/", 1)[1]
                elif s.startswith("D:/spyder/data/csi300/"):
                    p = DEFAULT_DATA_ROOT / s.split("D:/spyder/data/csi300/", 1)[1]
        if not p.exists():
            raise ValueError(f"Missing verified local input: {relative}")
        self.used.add(p)
        rows = read_csv(p)
        window = re.search(r"(\d{8})_(\d{8})\.csv$", relative)
        if window:
            field = "ann_date" if relative.startswith("financial/") else "trade_date"
            rows = [r for r in rows if window[1] <= str(r.get(field, "") or r.get("f_ann_date", "")) <= window[2]]
        return rows


def restore_shadow_and_ics():
    daily = read_csv(HISTORY / "shadow_daily.csv")
    if daily[-1]["date"] != "20251231":
        raise ValueError("Historical shadow must end at 20251231")
    positions = {}
    for t in read_csv(HISTORY / "shadow_trades.csv"):
        c = t["ts_code"]
        positions[c] = positions.get(c, 0.0) + float(t["adjusted_units_delta"])
        if abs(positions[c]) < 1e-12:
            positions.pop(c, None)

    past_ics: list[tuple[str, float, float, float]] = []
    for r in read_csv(HISTORY / "monthly_factor_weights.csv"):
        if r.get("realized_ic_ep") not in (None, ""):
            past_ics.append(
                (
                    r["return_month"],
                    float(r["realized_ic_ep"]),
                    float(r["realized_ic_acc"]),
                    float(r["realized_ic_ramom"]),
                )
            )
    if len(past_ics) < 12:
        raise ValueError(f"Expected >= 12 historical completed IC months, got {len(past_ics)}")
    return daily, positions, float(daily[-1]["cash"]), float(daily[-1]["nav"]), past_ics


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()

    inputs = Inputs()
    if inputs.audit.get("status") != "inputs_ready_shadow_continuation_required":
        raise ValueError(f"2026 inputs not ready: {inputs.audit.get('status')}")

    calrows = inputs.read("meta/trade_cal.csv")
    calendar = sorted({r["cal_date"] for r in calrows if r["is_open"] == "1"})
    dates = inputs.audit["formation_dates"]
    last = dates[-1]
    assert dates[0] == "20251231" and last == "20261130"

    historical, positions, cash, base_nav, past_ics = restore_shadow_and_ics()
    members = {}
    all_codes = set(positions)
    for d in dates:
        rows = inputs.read(f"weights/{d[:6]}.csv")
        eligible = [r for r in rows if r["trade_date"] <= d]
        snap = max(r["trade_date"] for r in eligible)
        codes = sorted({r["con_code"] for r in eligible if r["trade_date"] == snap})
        if len(codes) != 300:
            raise ValueError(f"Not 300 PIT constituents at {d}")
        members[d] = codes
        all_codes.update(codes)

    bars = {}
    limits = {}
    suspended = {}
    financial = {}
    price_windows = ["20250601_20251231", f"20260101_{last}"]
    fin_windows = ["20240101_20251231", f"20260101_{last}"]
    for i, c in enumerate(sorted(all_codes)):
        tables = {}
        for kind in ["daily", "adj_factor"]:
            merged = {}
            for window in price_windows:
                for r in inputs.read(f"{kind}/{c}/{window}.csv"):
                    if r["ts_code"] != c:
                        raise ValueError(f"Code mismatch {c}")
                    if r["trade_date"] in merged and merged[r["trade_date"]] != r:
                        raise ValueError("Conflicting market rows")
                    merged[r["trade_date"]] = r
            tables[kind] = merged
        bs = {}
        for d, r in tables["daily"].items():
            a = tables["adj_factor"].get(d)
            if not a:
                continue
            vals = [float(r["open"]), float(r["close"]), float(r["vol"]), float(a["adj_factor"])]
            if all(math.isfinite(v) and v > 0 for v in vals):
                op, cl, vol, fac = vals
                bs[d] = QuoteBar(d, op, cl, fac, op * fac, cl * fac, vol)
        bars[c] = bs
        limits[c] = {
            r["trade_date"]: (float(r["up_limit"]), float(r["down_limit"]))
            for r in inputs.read(f"trading/stk_limit/{c}/20260101_{last}.csv")
            if r.get("up_limit") and r.get("down_limit")
        }
        suspended[c] = {
            r["trade_date"]
            for r in inputs.read(f"trading/suspend_d/{c}/20260101_{last}.csv")
            if r.get("suspend_type") == "S" and not r.get("suspend_timing", "").strip()
        }
        tables_fin = {}
        for api in ["income", "balancesheet", "cashflow"]:
            table = []
            for window in fin_windows:
                table.extend(inputs.read(f"financial/{api}/{c}/{window}.csv"))
            tables_fin[api] = table
        financial[c] = (
            dict(
                attr=index_statement_rows(tables_fin["income"], "n_income_attr_p", calendar),
                net=index_statement_rows(tables_fin["income"], "n_income", calendar),
                cfo=index_statement_rows(tables_fin["cashflow"], "n_cashflow_act", calendar),
                assets=index_statement_rows(tables_fin["balancesheet"], "total_assets", calendar),
            ),
            tables_fin["cashflow"],
        )
        if (i + 1) % 100 == 0:
            print("Validated live inputs", i + 1, flush=True)

    market = MarketDataAdapter(bars, limits, suspended)
    market._file_coverage = {c: {2025: {"daily", "adj_factor"}, 2026: {"daily", "adj_factor"}} for c in all_codes}

    anchor = cash + sum(q * market.mark(c, "20251231", "close")[0] for c, q in positions.items())
    if abs(anchor - base_nav) > 1e-8:
        raise ValueError(f"20251231 mark/factor continuity mismatch: diff={abs(anchor - base_nav)}")

    qmap = {}
    selected_rows = []
    factor_rows = []
    weight_log = []
    sec_map = load_sector_map()
    ci = {d: i for i, d in enumerate(calendar)}

    for idx_d, d in enumerate(dates):
        next_d = dates[idx_d + 1] if idx_d + 1 < len(dates) else None
        valuation = {r["ts_code"]: r for r in inputs.read(f"daily_basic/{d}.csv") if r["trade_date"] == d}
        records = []
        for c in members[d]:
            indices, cf = financial[c]
            evidence = []

            def sel(field, period):
                s = select_period_field(indices[field], period, d)
                if s.status != "ok":
                    raise ValueError(s.status)
                assert s.available_date <= d
                evidence.append(
                    dict(
                        field=field,
                        period=period,
                        available_date=s.available_date,
                        disclosure_date=s.disclosure_date,
                        value=float(s.value_yuan),
                    )
                )
                return float(s.value_yuan)

            def ttm(field, period):
                v = sel(field, period)
                return v if period.endswith("1231") else v + sel(field, previous_annual_period(period)) - sel(field, previous_year_period(period))

            try:
                q_ep = find_latest_available_period(indices["attr"], d)
                q_cf = find_latest_available_period(indices["cfo"], d)
                if not q_ep or not q_cf:
                    continue
                mv = float(valuation[c]["total_mv"]) * 10000.0
                if mv <= 0:
                    continue
                ep = ttm("attr", q_ep) / mv
                ni = ttm("net", q_cf)
                cfo = ttm("cfo", q_cf)
                a0, a1 = sel("assets", q_cf), sel("assets", previous_year_period(q_cf))
                if a0 <= 0 or a1 <= 0:
                    continue
                ac = -(ni - cfo) / ((a0 + a1) / 2.0)
                types = []
                for r in cf:
                    if r.get("report_type") == "1" and r.get("end_date") == q_cf:
                        disc, avail = compute_disclosure_and_available_date(r, calendar)
                        if avail and avail <= d:
                            types.append((disc, r.get("comp_type", "").strip()))
                newest = max(x[0] for x in types)
                cts = {ct for disc, ct in types if disc == newest and ct}
                if len(cts) != 1:
                    continue
                i = ci[d]
                d0, d1 = calendar[i - 126], calendar[i - 21]
                p0, p1 = bars[c].get(d0), bars[c].get(d1)
                if not p0 or not p1:
                    continue
                mom = p1.adj_close / p0.adj_close - 1.0
                window = [bars[c].get(day) for day in calendar[i - 60 : i + 1]]
                if len(window) != 61 or not all(window):
                    continue
                sigma = statistics.stdev(b.adj_close / a.adj_close - 1.0 for a, b in zip(window, window[1:]))
                if sigma <= 0:
                    continue
                ramom = mom / (sigma * math.sqrt(252.0))
                fwd = None
                if next_d and bars[c].get(d) and bars[c].get(next_d):
                    fwd = bars[c][next_d].adj_close / bars[c][d].adj_close - 1.0
                records.append(
                    dict(
                        ts_code=c,
                        ep_raw=ep,
                        neg_accrual_raw=ac,
                        comp_type=next(iter(cts)),
                        mom=mom,
                        ramom=ramom,
                        vol_daily=sigma,
                        fwd=fwd,
                        ep_report_period=q_ep,
                        quality_report_period=q_cf,
                        market_cap=mv,
                        max_available_date=max(x["available_date"] for x in evidence),
                        mom_start=d0,
                        mom_end=d1,
                        evidence=json.dumps(evidence, ensure_ascii=False),
                    )
                )
            except (ValueError, KeyError, TypeError):
                continue

        if len(records) < 20:
            raise ValueError(f"Insufficient PIT factor coverage at {d}: {len(records)}")

        ep_r = _rank(records, "ep_raw")
        ac_r = rank_within_groups(records, "neg_accrual_raw", "comp_type")
        mo_r = _rank(records, "ramom")

        win = past_ics[-12:]
        m_ep = statistics.mean(x[1] for x in win)
        m_ac = statistics.mean(x[2] for x in win)
        m_mo = statistics.mean(x[3] for x in win)
        w_ep, w_ac, w_mo = normalize_dynamic_weights([m_ep, m_ac, m_mo], floor=0.05)

        for r in records:
            c = r["ts_code"]
            r["l1_sector"] = sec_map.get(c, "MISSING")
            r["w_ep"] = w_ep
            r["w_acc"] = w_ac
            r["w_ramom"] = w_mo
            r["score"] = w_ep * ep_r[c] + w_ac * ac_r[c] + w_mo * mo_r[c]
        top = select_top_n_with_sector_cap(records, sec_map, top_n=20, max_per_sector=4)
        qmap[d] = capped_inverse_vol([(r["ts_code"], r["vol_daily"]) for r in top])
        selected_rows.extend(dict(formation_date=d, q=qmap[d][r["ts_code"]], **{k: v for k, v in r.items() if k != "fwd"}) for r in top)
        factor_rows.extend(dict(formation_date=d, selected=r["ts_code"] in qmap[d], **{k: v for k, v in r.items() if k != "fwd"}) for r in records)

        realized_ep = realized_ac = realized_mo = None
        if next_d is not None:
            ic_sub = [r for r in records if r["fwd"] is not None]
            if len(ic_sub) >= 50:
                y = [r["fwd"] for r in ic_sub]
                ic_ep = float(spearmanr([ep_r[r["ts_code"]] for r in ic_sub], y).statistic)
                ic_ac = float(spearmanr([ac_r[r["ts_code"]] for r in ic_sub], y).statistic)
                ic_mo = float(spearmanr([mo_r[r["ts_code"]] for r in ic_sub], y).statistic)
                if all(math.isfinite(v) for v in (ic_ep, ic_ac, ic_mo)):
                    realized_ep, realized_ac, realized_mo = ic_ep, ic_ac, ic_mo
                    past_ics.append((next_d[:6], ic_ep, ic_ac, ic_mo))

        weight_log.append(
            dict(
                formation_date=d,
                next_formation_date=next_d or "",
                w_ep=w_ep,
                w_acc=w_ac,
                w_ramom=w_mo,
                trailing_mean_ic_ep=m_ep,
                trailing_mean_ic_acc=m_ac,
                trailing_mean_ic_ramom=m_mo,
                realized_ic_ep=realized_ep,
                realized_ic_acc=realized_ac,
                realized_ic_ramom=realized_mo,
            )
        )
        print(f"  {d} | w=(EP {w_ep:.1%}, Acc {w_ac:.1%}, RAMom {w_mo:.1%}) | n={len(records)}", flush=True)

    if args.check_only:
        print("Data, PIT selections and account anchor checked; no continuation executed")
        return

    schedule = []
    for i, d in enumerate(dates[:-1]):
        ed = calendar[ci[d] + 1]
        end = dates[i + 1]
        schedule.append(dict(exec_date=ed, end_date=end, return_month=ed[:6], exposure=1.0, targets=qmap[d]))
    continuation = run_backtest(
        schedule,
        market,
        calendar,
        CostConfig(),
        initial_nav=base_nav,
        initial_positions=positions,
        initial_cash=cash,
    )
    joined = historical + continuation["daily_nav"]
    if len({r["date"] for r in joined}) != len(joined):
        raise ValueError("Duplicate dates at shadow splice")
    signal = shadow_exposure(joined, last)
    expected = calendar[ci[last] - 20 : ci[last] + 1]
    if [r["date"] for r in joined[-21:]] != expected:
        raise ValueError("Shadow has missing recent market dates")

    targets, rounded = account_order_weights(qmap[last], signal["C"])
    names_path = STOCK_BASIC_PATH
    names = {r["ts_code"]: r.get("name", r["ts_code"]) for r in read_csv(names_path)} if names_path.exists() else {}
    order = [
        dict(
            formation_date=last,
            planned_execution_date=calendar[ci[last] + 1],
            ts_code=c,
            name="国债ETF" if c == ETFS[0] else "黄金ETF" if c == ETFS[1] else names.get(c, c),
            asset_class="bond" if c == ETFS[0] else "gold" if c == ETFS[1] else "stock",
            l1_sector="债券ETF" if c == ETFS[0] else "商品ETF" if c == ETFS[1] else sec_map.get(c, "MISSING"),
            exact_target_pct=100.0 * targets.get(c, 0.0),
            xueqiu_int_pct=rounded.get(c, 0),
        )
        for c in [*qmap[last], *ETFS]
    ]

    OUT.mkdir(parents=True, exist_ok=True)
    XUEQIU_OUT.mkdir(parents=True, exist_ok=True)
    for name, rows in [
        ("shadow_daily.csv", joined),
        ("shadow_continuation_trades.csv", continuation["trades"]),
        ("selected_factors.csv", selected_rows),
        ("factor_panel.csv", factor_rows),
        ("monthly_factor_weights_2026.csv", weight_log),
        (f"order_dyn3_{last}.csv", order),
    ]:
        write_csv(OUT / name, rows, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
    write_csv(XUEQIU_OUT / f"order_dyn3_{last}.csv", order, fieldnames=list(dict.fromkeys(k for r in order for k in r)))

    inputs.used.update(
        [
            HISTORY / "shadow_daily.csv",
            HISTORY / "shadow_trades.csv",
            HISTORY / "monthly_factor_weights.csv",
            Path(__file__),
            ROOT / "02_portfolio_and_backtest/run_dyn3_unified.py",
            ROOT / "01_data_and_factors/sector_mapping.py",
            STOCK_BASIC_PATH,
            ROOT / "02_portfolio_and_backtest/planD_portfolio.py",
            ROOT / "02_portfolio_and_backtest/backtest_engine.py",
        ]
    )
    verification = dict(
        status="continuous dyn3 (sector_max4) shadow resumed from real historical units, cash, and trailing 12m IC history",
        model="dyn3_factor_mom_ramom_sector_max4",
        formation_date=last,
        latest_dynamic_weights=weight_log[-1],
        signal=signal,
        anchor_error=abs(anchor - base_nav),
        continuation_days=len(continuation["daily_nav"]),
        continuation_trades=len(continuation["trades"]),
        no_download_in_this_program=True,
        stock_total_int=sum(r["xueqiu_int_pct"] for r in order if r["asset_class"] == "stock"),
        total_int=sum(rounded.values()),
        source_hashes={str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(inputs.used)},
    )
    (OUT / "verification.json").write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"\nDONE. 2026 dyn3 shadow ({len(continuation['daily_nav'])} days, {len(continuation['trades'])} trades): "
        f"sigma_20d={signal['sigma_ann']:.2%}, C={signal['C']:.2%}, order saved to {OUT / f'order_dyn3_{last}.csv'}",
        flush=True,
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError) as exc:
        raise SystemExit(str(exc))

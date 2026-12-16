"""策略主回测脚本：实现三阶段动态三因子选股、行业上限与统一22资产账本回测及对账。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import argparse
import hashlib
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path

from scipy.stats import spearmanr

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "experiments/ep50_acc50_full_chain_20261202"))
from run_full_chain import FullAccrualStore, rank_within_groups
from fundamental_factors import DEFAULT_DATA_ROOT, load_market_calendar
from model_composition import _rank
from backtest_engine import CostConfig, MarketDataAdapter, QuoteBar, run_backtest, compute_metrics
from run_t04c_net_backtest import read_csv, write_csv, independent_reconstruct_ledger
from planD_portfolio import capped_inverse_vol, account_targets, shadow_exposure, ETFS, BOND, GOLD
from sector_mapping import STOCK_BASIC_PATH, load_sector_map, select_top_n_with_sector_cap

OUT = ROOT / "data_audit/dyn3_unified_20261203"
ETF_ROOT = Path("D:/spyder/data/etf_safe_haven")


def normalize_dynamic_weights(raw: list[float], floor: float = 0.05) -> list[float]:
    clipped = [max(floor, x) for x in raw]
    s = sum(clipped)
    return [x / s for x in clipped]


def save(name: str, rows: list[dict]) -> None:
    if rows:
        write_csv(OUT / name, rows, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
    else:
        fields = (
            ["date", "ts_code", "side", "reason", "desired_notional", "executed_notional", "return_month"]
            if "blocked_events" in name
            else ["date", "ts_code", "stage", "held", "target", "mark_date", "return_month"]
        )
        write_csv(OUT / name, [], fieldnames=fields)


def prepare() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    source = ROOT / "data_audit/t04b_targets_2015_2025/all_period_eligibility_scores.csv"
    raw = read_csv(source)
    groups = defaultdict(list)
    for r in raw:
        groups[r["return_month"]].append(r)

    calendar = load_market_calendar()
    indices = {d: i for i, d in enumerate(calendar)}
    by_month = defaultdict(list)
    for d in calendar:
        by_month[d[:6]].append(d)

    endpoints = {}
    needed = set()
    for rm, members in groups.items():
        fd = members[0]["formation_date"]
        edate = by_month[rm][-1]
        i = indices[fd]
        d21, d126 = (calendar[i - 21], calendar[i - 126]) if i >= 126 else (None, None)
        endpoints[rm] = (d21, d126, fd, edate)
        needed.update(d for d in (d21, d126, fd, edate) if d)

    prices = {}
    sources = [source]
    codes = sorted({r["ts_code"] for r in raw})
    for i, c in enumerate(codes):
        tables = {}
        for kind in ["daily", "adj_factor"]:
            table = {}
            for p in sorted((DEFAULT_DATA_ROOT / kind / c).glob("*.csv")):
                sources.append(p)
                for r in read_csv(p):
                    d = r["trade_date"]
                    if r["ts_code"] != c:
                        raise ValueError(f"Code mismatch {p}")
                    if d not in needed:
                        continue
                    if d in table and table[d] != r:
                        raise ValueError(f"Conflicting quote {c} {d}")
                    table[d] = r
            tables[kind] = table
        prices[c] = {}
        for d, r in tables["daily"].items():
            a = tables["adj_factor"].get(d)
            if not a:
                continue
            try:
                values = [float(r["open"]), float(r["close"]), float(r["vol"]), float(a["adj_factor"])]
            except (ValueError, TypeError, KeyError):
                continue
            if all(math.isfinite(v) and v > 0 for v in values):
                prices[c][d] = values[1] * values[3]
        if (i + 1) % 100 == 0:
            print("Momentum/IC price sources loaded", i + 1, "/", len(codes), flush=True)

    store = FullAccrualStore(calendar, DEFAULT_DATA_ROOT)
    sec_map = load_sector_map()
    sources.append(STOCK_BASIC_PATH)
    static_rows = []
    factors = []
    targets = []
    coverage = []
    weight_history = []
    past_ics: list[tuple[str, float, float, float]] = []

    for rm, members in sorted(groups.items()):
        fd = members[0]["formation_date"]
        exec_date = members[0]["planned_execution_date"]
        d21, d126, _, edate = endpoints[rm]
        enriched = []
        for r in members:
            if r["ep_valid"] != "True":
                continue
            c = r["ts_code"]
            acc = store.compute(c, fd)
            if not acc["accrual_valid"]:
                continue
            assert not acc["max_available_date"] or acc["max_available_date"] <= fd
            vd = float(r["vol_daily"]) if r["lowvol_valid"] == "True" else None
            p1, p0 = prices[c].get(d21), prices[c].get(d126)
            mom = (p1 / p0 - 1.0) if (p1 and p0 and p0 > 0) else None
            ramom = (mom / (vd * math.sqrt(252.0))) if (mom is not None and vd is not None and vd > 0) else None
            pf0, pf1 = prices[c].get(fd), prices[c].get(edate)
            fwd = (pf1 / pf0 - 1.0) if (pf0 and pf1 and pf0 > 0) else None
            enriched.append(
                dict(
                    ts_code=c,
                    ep_raw=float(r["ep_raw"]),
                    neg_accrual_raw=acc["neg_accrual_raw"],
                    comp_type=acc["comp_type"],
                    mom=mom,
                    ramom=ramom,
                    mom_start=d126,
                    mom_end=d21,
                    max_available_date=acc["max_available_date"],
                    vol_daily=vd,
                    fwd=fwd,
                )
            )

        # Fixed 40/40/20 comparator uses raw momentum and no sector cap.
        # It admits stocks with a valid price signal even if volatility is missing.
        pool = [r for r in enriched if r["mom"] is not None]
        cold = len(pool) < 20
        if cold:
            pool = enriched
        value = _rank(pool, "ep_raw")
        quality = rank_within_groups(pool, "neg_accrual_raw", "comp_type")
        trend = {} if cold else _rank(pool, "mom")
        for row in pool:
            code = row["ts_code"]
            static_rows.append(dict(return_month=rm, formation_date=fd, exec_date=exec_date,
                                    ts_code=code, vol_daily=row["vol_daily"], mom_fallback=cold,
                                    ep_score=value[code], acc_score=quality[code], mom_score=trend.get(code)))

        eligible = [r for r in enriched if r["ramom"] is not None]
        fallback = len(eligible) < 20
        selected_pool = enriched if fallback else eligible
        if len(selected_pool) < 20:
            raise ValueError(f"{rm}: fewer than 20 eligible stocks")

        ep = _rank(selected_pool, "ep_raw")
        ac = rank_within_groups(selected_pool, "neg_accrual_raw", "comp_type")
        mo = {} if fallback else _rank(selected_pool, "ramom")

        if fallback:
            w_ep, w_ac, w_mo = 0.50, 0.50, 0.00
            dyn_mode = "mom_fallback"
            mean_ics = (None, None, None)
        elif len(past_ics) >= 6:
            win = past_ics[-12:]
            m_ep = statistics.mean(x[1] for x in win)
            m_ac = statistics.mean(x[2] for x in win)
            m_mo = statistics.mean(x[3] for x in win)
            w_ep, w_ac, w_mo = normalize_dynamic_weights([m_ep, m_ac, m_mo], floor=0.05)
            dyn_mode = f"trailing_{len(win)}m_ic"
            mean_ics = (m_ep, m_ac, m_mo)
        else:
            w_ep, w_ac, w_mo = 0.40, 0.40, 0.20
            dyn_mode = f"warmup_{len(past_ics)}m"
            mean_ics = (None, None, None)

        for r in selected_pool:
            c = r["ts_code"]
            r.update(
                return_month=rm,
                formation_date=fd,
                exec_date=exec_date,
                l1_sector=sec_map.get(c, "MISSING"),
                ep_score=ep[c],
                acc_score=ac[c],
                ramom_score=mo.get(c),
                mom_fallback=fallback,
                w_ep=w_ep,
                w_acc=w_ac,
                w_ramom=w_mo,
                score=w_ep * ep[c] + w_ac * ac[c] + (0.0 if fallback else w_mo * mo[c]),
            )

        top = select_top_n_with_sector_cap(selected_pool, sec_map, top_n=20, max_per_sector=4)
        weights = capped_inverse_vol([(r["ts_code"], r["vol_daily"]) for r in top])
        sec_weights = defaultdict(float)
        for c, wt in weights.items():
            sec_weights[sec_map.get(c, "MISSING")] += wt
        for r in selected_pool:
            factors.append(dict({k: v for k, v in r.items() if k != "fwd"}, selected=r["ts_code"] in weights))
        for r in top:
            targets.append(
                dict(
                    return_month=rm,
                    formation_date=fd,
                    exec_date=r["exec_date"],
                    ts_code=r["ts_code"],
                    l1_sector=r["l1_sector"],
                    q=weights[r["ts_code"]],
                    q_equal=0.05,
                    vol_daily=r["vol_daily"],
                    score=r["score"],
                )
            )
        coverage.append(
            dict(
                return_month=rm,
                members=len(members),
                ep_acc_valid=len(enriched),
                vqm_valid=len(eligible),
                mom_fallback=fallback,
                invvol_fallback=any(r["vol_daily"] is None or r["vol_daily"] <= 0 for r in top),
                max_q=max(weights.values()),
                n_l1_sectors=len(sec_weights),
                max_l1_sector_weight=max(sec_weights.values()),
            )
        )

        realized_ep = realized_ac = realized_mo = None
        if not fallback:
            ic_sub = [r for r in selected_pool if r["fwd"] is not None]
            if len(ic_sub) >= 50:
                y = [r["fwd"] for r in ic_sub]
                ic_ep = float(spearmanr([ep[r["ts_code"]] for r in ic_sub], y).statistic)
                ic_ac = float(spearmanr([ac[r["ts_code"]] for r in ic_sub], y).statistic)
                ic_mo = float(spearmanr([mo[r["ts_code"]] for r in ic_sub], y).statistic)
                if all(math.isfinite(v) for v in (ic_ep, ic_ac, ic_mo)):
                    realized_ep, realized_ac, realized_mo = ic_ep, ic_ac, ic_mo
                    past_ics.append((rm, ic_ep, ic_ac, ic_mo))

        weight_history.append(
            dict(
                return_month=rm,
                formation_date=fd,
                exec_date=exec_date,
                end_date=edate,
                dyn_mode=dyn_mode,
                w_ep=w_ep,
                w_acc=w_ac,
                w_ramom=w_mo,
                trailing_mean_ic_ep=mean_ics[0],
                trailing_mean_ic_acc=mean_ics[1],
                trailing_mean_ic_ramom=mean_ics[2],
                realized_ic_ep=realized_ep,
                realized_ic_acc=realized_ac,
                realized_ic_ramom=realized_mo,
            )
        )
        if rm.endswith("12"):
            print("Factors prepared", rm, f"w=({w_ep:.2f},{w_ac:.2f},{w_mo:.2f})", flush=True)

    controls = ROOT / "data_audit/planD_unified_20261203"
    controls.mkdir(parents=True, exist_ok=True)
    write_csv(controls / "factors.csv", static_rows)
    save("factors.csv", factors)
    save("stock_targets.csv", targets)
    save("coverage.csv", coverage)
    save("monthly_factor_weights.csv", weight_history)

    for kind in ["income", "balancesheet", "cashflow"]:
        for c in codes:
            sources.extend(sorted((DEFAULT_DATA_ROOT / "financial" / kind / c).glob("*.csv")))
    print("Hashing source files", len(set(sources)), flush=True)
    evidence = dict(
        no_download=True,
        model="dyn3_factor_mom_ramom_sector_max4",
        dynamic_weighting="Trailing 12m realized cross-sectional Rank IC mean, floor=0.05, warmup<6m=40/40/20 (Ehsani & Linnainmaa 2022, JF)",
        momentum_definition="Risk-adjusted momentum (126-21) / (vol_60d * sqrt(252)) (Barroso & Santa-Clara 2015, JFE)",
        sector_cap="Uniform max 4 stocks per standard CSI/GICS Level-1 sector (all 11 sectors equal; static stock_basic.csv mapping boundary disclosed)",
        vol_window=60,
        cap=0.1,
        stock_source=str(DEFAULT_DATA_ROOT),
        enterprise_groups="PIT comp_type, not detailed industry neutral",
        ep_source="Previously validated all-period EP panel; current accruals computed PIT from local statements",
        source_hashes={str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(set(sources))},
    )
    (OUT / "inputs.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Preparation complete", flush=True)


def add_etfs(market: MarketDataAdapter, calendar: list[str]) -> list[dict]:
    audit = []
    required = [d for d in calendar if "20150504" <= d <= "20251231"]
    for c in ETFS:
        tables = {}
        for api in ["fund_daily", "fund_adj"]:
            p = ETF_ROOT / f"{c}_{api}.csv"
            table = {}
            for r in read_csv(p):
                if r["ts_code"] != c:
                    raise ValueError(f"ETF code mismatch {p}")
                d = r["trade_date"]
                if d in table and table[d] != r:
                    raise ValueError(f"ETF duplicate conflict {c} {d}")
                table[d] = r
            tables[api] = table
            audit.append(dict(path=str(p), rows=len(table), sha256=hashlib.sha256(p.read_bytes()).hexdigest()))
        bars = {}
        for d in required:
            raw = tables["fund_daily"].get(d)
            adj = tables["fund_adj"].get(d)
            if not raw or not adj:
                raise ValueError(f"ETF missing exact source date {c} {d}")
            op, cl, vol, fac = map(float, [raw["open"], raw["close"], raw["vol"], adj["adj_factor"]])
            if not all(math.isfinite(x) and x > 0 for x in [op, cl, vol, fac]):
                raise ValueError(f"Invalid ETF bar {c} {d}")
            bars[d] = QuoteBar(d, op, cl, fac, op * fac, cl * fac, vol)
        market._bars[c] = (sorted(bars), bars)
        market._file_coverage[c] = {int(d[:4]): {"daily", "adj_factor"} for d in required}
    return audit


def annotate_and_reconstruct(result: dict, market: MarketDataAdapter, schedule=None) -> dict:
    positions = {}
    cash = 1.0
    trades = defaultdict(list)
    max_error = 0.0
    etf_trades = 0
    for t in result["trades"]:
        trades[t["date"]].append(t)
    for r in result["daily_nav"]:
        d = r["date"]
        for t in trades[d]:
            code = t["ts_code"]
            cost = float(t["total_cost"])
            notional = float(t["notional"])
            cash += notional - cost if t["side"] == "SELL" else -notional - cost
            positions[code] = positions.get(code, 0.0) + float(t["adjusted_units_delta"])
            if abs(positions[code]) < 1e-12:
                positions.pop(code, None)
            if code in ETFS:
                etf_trades += 1
                assert t["stamp_duty"] == 0
                assert abs(cost / notional - 0.0006) < 1e-10
        values = {c: q * market.mark(c, d, "close")[0] for c, q in positions.items()}
        reconstructed = cash + sum(values.values())
        max_error = max(max_error, abs(reconstructed - r["nav"]), abs(cash - r["cash"]))
        assert abs(reconstructed - r["nav"]) < 1e-9 and cash >= -1e-9
        r["invested_value"] = r["stock_value"]
        r["invested_weight"] = r["stock_weight"]
        equity = sum(v for c, v in values.items() if c not in ETFS)
        r.update(
            stock_value=equity,
            stock_weight=equity / r["nav"],
            bond_value=values.get(BOND, 0.0),
            gold_value=values.get(GOLD, 0.0),
            bond_weight=values.get(BOND, 0.0) / r["nav"],
            gold_weight=values.get(GOLD, 0.0) / r["nav"],
        )
        assert abs(r["stock_weight"] + r["bond_weight"] + r["gold_weight"] + r["cash_weight"] - 1.0) < 1e-9
    ends = {r["return_month"]: r for r in result["daily_nav"]}
    steps = {r["return_month"]: r for r in (schedule or [])}
    for month in result["monthly"]:
        end = ends[month["return_month"]]
        month["invested_weight_end"] = month["stock_weight_end"]
        month["stock_weight_end"] = end["stock_weight"]
        for field in ["stock_value", "bond_value", "gold_value", "bond_weight", "gold_weight"]:
            month[field + "_end"] = end[field]
        if month["return_month"] in steps:
            step = steps[month["return_month"]]
            month["engine_exposure_multiplier"] = month["target_exposure"]
            month["target_invested_exposure"] = sum(step["targets"].values())
            month["target_equity_exposure"] = sum(w for c, w in step["targets"].items() if c not in ETFS)
            month["target_exposure"] = month["target_equity_exposure"]
    return dict(max_daily_reconstruction_error=max_error, etf_trades_checked=etf_trades, days=len(result["daily_nav"]))


def yearly_returns(daily_nav: list[dict]) -> dict[str, float]:
    by_year = defaultdict(list)
    for r in daily_nav:
        by_year[r["date"][:4]].append(r["nav"])
    out = {}
    prev_end = 1.0
    for y in sorted(by_year):
        end_nav = by_year[y][-1]
        out[y] = end_nav / prev_end - 1.0
        prev_end = end_nav
    return out


def run() -> None:
    calendar = load_market_calendar()
    by_month = defaultdict(list)
    for d in calendar:
        by_month[d[:6]].append(d)

    targets = read_csv(OUT / "stock_targets.csv")
    qmap = defaultdict(dict)
    meta = {}
    for r in targets:
        qmap[r["return_month"]][r["ts_code"]] = float(r["q"])
        meta[r["return_month"]] = (r["formation_date"], r["exec_date"])

    from rebuild_controls import DEST, rebuild
    rebuild(False)
    rebuild(True)
    epmap = defaultdict(dict)
    fixed = defaultdict(dict)
    for r in read_csv(DEST / "targets.csv"):
        epmap[r["return_month"]][r["ts_code"]] = float(r["target_weight"])
    for r in read_csv(DEST / "stock_targets.csv"):
        fixed[r["return_month"]][r["ts_code"]] = float(r["q"])
    codes = {c for x in [qmap, epmap, fixed] for wm in x.values() for c in wm} | {"600642.SH", "600027.SH", "600376.SH"}
    print("Loading trading inputs for", len(codes), "stocks", flush=True)
    market = MarketDataAdapter.from_csi300_root(codes, data_root=DEFAULT_DATA_ROOT, min_year=2015, max_year=2025)
    from local_exit_quotes import apply_local_exit_quotes

    overlay = apply_local_exit_quotes(market, OUT)
    etf_audit = add_etfs(market, calendar)

    def schedule(start: str, which: dict, cm=None, safe: bool = False) -> list[dict]:
        out = []
        for rm in sorted(meta):
            if rm < start:
                continue
            q = which[rm]
            c = cm[rm] if cm else 1.0
            weights = account_targets(q, c, safe_haven=safe)
            out.append(dict(return_month=rm, exec_date=meta[rm][1], end_date=by_month[rm][-1], exposure=1.0, targets=weights))
        return out

    def risk_schedule(weights, folder):
        shadow = run_backtest(schedule("201505", weights), market, calendar, CostConfig())
        write_csv(folder / "shadow_daily.csv", shadow["daily_nav"])
        write_csv(folder / "shadow_trades.csv", shadow["trades"])

        cmap = {}
        signals = []
        for rm, (fd, ed) in sorted(meta.items()):
            hist = [r for r in shadow["daily_nav"] if r["date"] <= fd]
            if len(hist) < 21:
                info = dict(C=1.0, sigma_ann=None, signal_date=fd, observations=max(0, len(hist) - 1), warmup=True)
            else:
                info = shadow_exposure(hist, fd)
                info["warmup"] = False
            cmap[rm] = info["C"]
            signals.append(dict(return_month=rm, exec_date=ed, **info))
        write_csv(folder / "exposure_schedule.csv", signals)
        return cmap

    cmap = risk_schedule(qmap, OUT)
    controls = ROOT / "data_audit/planD_unified_20261203"
    fixed_cmap = risk_schedule(fixed, controls)

    summary = []
    yearly_rows = []
    checks = {}
    account_rows = []

    start = "201505"
    for bp in [5, 10]:
        cfg = CostConfig(slippage_rate=bp / 10000)
        for name, q, cm, safe in [
            ("planD_bond50_gold50", fixed, fixed_cmap, True),
            ("ep_only", epmap, None, False),
            ("dyn3_cash", qmap, cmap, False),
            ("dyn3_bond50_gold50", qmap, cmap, True),
        ]:
            sched = schedule(start, q, cm, safe)
            result = run_backtest(sched, market, calendar, cfg)
            monthly_recon = independent_reconstruct_ledger(result["monthly"], result["trades"], result["holdings"])
            day_recon = annotate_and_reconstruct(result, market, sched)
            key = f"{start}_{name}_{bp}bp"
            checks[key] = dict(monthly=monthly_recon, daily=day_recon)
            metrics = compute_metrics(result["monthly"], result["daily_nav"])
            returns = [
                b / a - 1.0
                for a, b in zip([1.0] + [r["nav"] for r in result["daily_nav"][:-1]], [r["nav"] for r in result["daily_nav"]])
            ]
            assert abs(metrics["sharpe_daily"] - statistics.mean(returns) / statistics.stdev(returns) * math.sqrt(252)) < 1e-10
            metrics.update(
                calmar_daily=(metrics["annualized_return"] / abs(metrics["max_drawdown_daily"]))
                if metrics["max_drawdown_daily"] < 0
                else 0.0,
                cagr_trading_days=(1.0 + metrics["total_return"]) ** (252.0 / len(returns)) - 1.0,
                annual_arithmetic_mean=statistics.mean(returns) * 252.0,
                daily_sharpe=statistics.mean(returns) / statistics.stdev(returns),
                avg_equity_weight=statistics.mean(r["stock_weight"] for r in result["daily_nav"]),
                avg_bond_weight=statistics.mean(r["bond_weight"] for r in result["daily_nav"]),
                avg_gold_weight=statistics.mean(r["gold_weight"] for r in result["daily_nav"]),
            )
            summary.append(dict(horizon=start + "-202512", strategy=name, slippage_bp=bp, etf_cost_bp=6, **metrics))
            if bp == 5:
                yearly_rows.append(dict(horizon=start + "-202512", strategy=name, **yearly_returns(result["daily_nav"])))
            for kind in ["daily_nav", "monthly", "trades", "holdings", "blocked_events", "stale_marks"]:
                if name == "planD_bond50_gold50" and kind in ("daily_nav", "monthly"):
                    write_csv(controls / f"{key}_{kind}.csv", result[kind])
                else:
                    save(key + "_" + kind + ".csv", result[kind])
            for step in sched:
                for c, w in step["targets"].items():
                    account_rows.append(
                        dict(account=key, return_month=step["return_month"], exec_date=step["exec_date"], ts_code=c, target_weight=w)
                    )
            print(
                f"{key:32s} | total={metrics['total_return']:+7.2%}, CAGR={metrics['annualized_return']:+6.2%}, "
                f"vol={metrics['annualized_vol_daily']:5.2%}, Sh={metrics['sharpe_daily']:+.3f}, "
                f"MDD={metrics['max_drawdown_daily']:+6.2%}, Calmar={metrics['calmar_daily']:.3f}, "
                f"turn={metrics['avg_monthly_two_way_turnover']:5.1%}",
                flush=True,
            )

    save("summary.csv", summary)
    save("yearly_5bp.csv", yearly_rows)
    save("account_targets.csv", account_rows)
    max_day_err = max(v["daily"]["max_daily_reconstruction_error"] for v in checks.values())
    verification = dict(
        status="unified self-financing account, separate stock/ETF fees, actual holdings drift, monthly open trades",
        model="dyn3_factor_mom_ramom_sector_max4",
        sector_cap="Uniform max 4 stocks per standard CSI/GICS Level-1 sector (static stock_basic.csv mapping)",
        no_download=True,
        max_daily_reconstruction_error=max_day_err,
        independent_checks=checks,
        etf_data=etf_audit,
        etf_execution_boundary="Exact positive-volume adjusted open/close dates covered; no ETF historical limit/suspension/order-book records supplied. Opening execution is a stated proxy, not certified fill.",
        exit_overlay=overlay,
        early_horizons_conditional=True,
        late_horizon="2019 segment inherits year-end 2018 holdings",
        etf_fee_sensitivity="ETF one-way total fixed 6bp; stock slippage 5/10bp",
        metric_basis="rf=0; sample std ddof=1; Sharpe daily sqrt252; main CAGR complete calendar months; alternate trading-day CAGR separately",
        code_hashes={
            str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [Path(__file__), ROOT / "02_portfolio_and_backtest/planD_portfolio.py", ROOT / "02_portfolio_and_backtest/backtest_engine.py"]
        },
    )
    (OUT / "verification.json").write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nDONE. All {len(checks)} accounts verified. Max daily recon err = {max_day_err:.3e}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reuse-inputs", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    if not args.reuse_inputs:
        prepare()
    if not args.prepare_only:
        run()

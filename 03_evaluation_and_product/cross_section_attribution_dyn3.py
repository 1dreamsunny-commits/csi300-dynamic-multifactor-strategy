"""2015.05-2025.12 月度横截面 OLS 收益归因与累计净值闭合检验脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import bisect
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.stats import norm
from fundamental_factors import DEFAULT_DATA_ROOT
from run_t04c_net_backtest import read_csv, write_csv
from planD_portfolio import ETFS, BOND, GOLD

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data_audit/dyn3_unified_20261203"
OUT = ROOT / "data_audit/dyn3_cross_section_20261203"
FEATURES = ["ep_score", "acc_score", "ramom_score"]
COMPONENTS = [
    "intercept",
    "ep",
    "accrual",
    "ramom",
    "stock_residual",
    "unmodelled_stock",
    "overnight_stock",
    "overnight_bond",
    "overnight_gold",
    "bond_intramonth",
    "gold_intramonth",
    "cost",
]


def fit_cross_section(raw, y):
    raw = np.asarray(raw, dtype=float)
    y = np.asarray(y, dtype=float)
    if raw.ndim != 2 or len(y) != len(raw) or len(y) <= raw.shape[1] + 1:
        raise ValueError("Insufficient cross section")
    if not np.isfinite(raw).all() or not np.isfinite(y).all():
        raise ValueError("Nonfinite regression input")
    sd = raw.std(axis=0, ddof=1)
    if np.any(sd <= 1e-12):
        raise ValueError("Constant factor exposure")
    X = np.column_stack([np.ones(len(y)), (raw - raw.mean(axis=0)) / sd])
    beta, _, rank, _ = np.linalg.lstsq(X, y, rcond=None)
    if rank != X.shape[1]:
        raise ValueError("Rank-deficient cross section")
    residual = y - X @ beta
    bread = np.linalg.inv(X.T @ X)
    cov = (len(y) / (len(y) - len(beta))) * bread @ (X.T @ (X * residual[:, None] ** 2)) @ bread
    stderr = np.sqrt(np.maximum(np.diag(cov), 0.0))
    r2 = 1.0 - float(residual @ residual) / float((y - y.mean()) @ (y - y.mean())) if np.std(y) > 0 else 0.0
    return dict(
        X=X,
        beta=beta,
        residual=residual,
        stderr_hc1=stderr,
        r2=r2,
        adjusted_r2=1.0 - (1.0 - r2) * (len(y) - 1) / (len(y) - X.shape[1]),
        n=len(y),
        means=raw.mean(axis=0),
        stds=sd,
    )


def link_contributions(periods):
    wealth = 1.0
    out = defaultdict(float)
    for period in periods:
        for k, v in period.items():
            out[k] += wealth * v
        wealth *= 1.0 + sum(period.values())
    assert abs(sum(out.values()) - (wealth - 1.0)) < 1e-10
    return dict(out)


def load_prices(codes):
    result = {}
    sources = []
    for i, c in enumerate(sorted(codes)):
        tables = {}
        for kind in ["daily", "adj_factor"]:
            table = {}
            paths = (
                sorted((DEFAULT_DATA_ROOT / kind / c).glob("*.csv"))
                if c not in ETFS
                else [Path(__import__("run_dyn3_unified").ETF_ROOT) / f"{c}_{'fund_daily' if kind == 'daily' else 'fund_adj'}.csv"]
            )
            for p in paths:
                if c not in ETFS and p.name[:4].isdigit() and int(p.name[:4]) < 2015:
                    continue
                sources.append(p)
                for r in read_csv(p):
                    if r["ts_code"] != c:
                        raise ValueError(f"Wrong quote code {p}")
                    d = r["trade_date"]
                    if d < "20150401":
                        continue
                    if d in table and table[d] != r:
                        raise ValueError("Conflicting quote rows")
                    table[d] = r
            tables[kind] = table
        values = {}
        for d, r in tables["daily"].items():
            a = tables["adj_factor"].get(d)
            if not a:
                continue
            try:
                op, cl, v, fac = map(float, [r["open"], r["close"], r["vol"], a["adj_factor"]])
            except (ValueError, TypeError):
                continue
            if all(math.isfinite(x) and x > 0 for x in [op, cl, v, fac]):
                values[d] = (op * fac, cl * fac)
        result[c] = (sorted(values), values)
        if (i + 1) % 100 == 0:
            print("Attribution quote inputs", i + 1, "/", len(codes), flush=True)
    return result, sources


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    panel = [r for r in read_csv(SOURCE / "factors.csv") if r["return_month"] >= "201505"]
    groups = defaultdict(list)
    for r in panel:
        groups[r["return_month"]].append(r)

    prefix = "201505_dyn3_bond50_gold50_5bp"
    monthly = read_csv(SOURCE / f"{prefix}_monthly.csv")
    trades = read_csv(SOURCE / f"{prefix}_trades.csv")
    codes = {r["ts_code"] for r in panel} | {r["ts_code"] for r in trades}
    prices, sources = load_prices(codes)

    # Match the same conditional exit quotes used in the historical ledger.
    overlay = SOURCE / "local_exit_overlay.json"
    sources.append(overlay)
    for row in json.loads(overlay.read_text(encoding="utf-8"))["rows"]:
        if row["ts_code"] in prices:
            dates, marks = prices[row["ts_code"]]
            factor = float(row["overlay_factor"])
            marks[row["exit_date"]] = (float(row["raw_open"]) * factor,
                                       float(row["raw_close"]) * factor)
            dates[:] = sorted(marks)

    def mark(c, d, field):
        ds, vs = prices[c]
        if d in vs:
            return vs[d][0 if field == "open" else 1]
        j = bisect.bisect_right(ds, d) - 1
        if j < 0:
            raise ValueError(f"No mark {c} {d}")
        return vs[ds[j]][1]

    t_by_month = defaultdict(list)
    for t in trades:
        t_by_month[t["return_month"]].append(t)

    coefficients = []
    observations = []
    attributions = []
    positions = {}
    prev_nav = 1.0
    prev_end = None

    for month in monthly:
        rm, ed, end = month["return_month"], month["exec_date"], month["end_date"]
        rows = []
        y = []
        for r in groups[rm]:
            vs = prices[r["ts_code"]][1]
            if ed not in vs or end not in vs:
                continue
            rows.append(r)
            y.append(vs[end][1] / vs[ed][0] - 1.0)
        if len(rows) < 50:
            raise ValueError(f"Insufficient matched cross section {rm}")
        # No momentum estimate exists in the first three months.
        fallback = {r["mom_fallback"] for r in rows}
        if fallback not in ({"True"}, {"False"}):
            raise ValueError(f"Inconsistent fallback flags for {rm}")
        features = FEATURES[:2] if fallback == {"True"} else FEATURES
        terms = ["intercept", "ep", "accrual", "ramom"][:len(features) + 1]
        fit = fit_cross_section([[float(r[k]) for k in features] for r in rows], y)
        index = {r["ts_code"]: i for i, r in enumerate(rows)}
        for j, name in enumerate(terms):
            se = float(fit["stderr_hc1"][j])
            coef = float(fit["beta"][j])
            coefficients.append(
                dict(
                    return_month=rm,
                    factor=name,
                    coefficient=coef,
                    stderr_hc1=se,
                    t_hc1=coef / se if se > 0 else 0.0,
                    p_normal_hc1=float(2 * norm.sf(abs(coef / se))) if se > 0 else 1.0,
                    n=fit["n"],
                    r2=fit["r2"],
                    adjusted_r2=fit["adjusted_r2"],
                )
            )
        for i, r in enumerate(rows):
            observations.append(
                dict(
                    return_month=rm,
                    formation_date=r["formation_date"],
                    exec_date=ed,
                    end_date=end,
                    ts_code=r["ts_code"],
                    ep_z=fit["X"][i, 1],
                    accrual_z=fit["X"][i, 2],
                    ramom_z=fit["X"][i, 3] if "ramom" in terms else None,
                    realized_open_to_close=y[i],
                    fitted=float(fit["X"][i] @ fit["beta"]),
                    residual=float(fit["residual"][i]),
                )
            )

        contribution = {k: 0.0 for k in COMPONENTS}
        if prev_end:
            for c, q in positions.items():
                asset = "bond" if c == BOND else "gold" if c == GOLD else "stock"
                contribution["overnight_" + asset] += q * (mark(c, ed, "open") - mark(c, prev_end, "close")) / prev_nav
        for t in t_by_month[rm]:
            c = t["ts_code"]
            positions[c] = positions.get(c, 0.0) + float(t["adjusted_units_delta"])
            if abs(positions[c]) < 1e-12:
                positions.pop(c, None)
            contribution["cost"] -= float(t["total_cost"]) / prev_nav
        regression_stock_weight = 0.0
        for c, q in positions.items():
            op = mark(c, ed, "open")
            cl = mark(c, end, "close")
            w = q * op / prev_nav
            ret = cl / op - 1.0
            if c in ETFS:
                contribution["bond_intramonth" if c == BOND else "gold_intramonth"] += w * ret
            elif c in index:
                i = index[c]
                regression_stock_weight += w
                for j, name in enumerate(terms):
                    contribution[name] += w * fit["X"][i, j] * fit["beta"][j]
                contribution["stock_residual"] += w * fit["residual"][i]
            else:
                contribution["unmodelled_stock"] += w * ret

        reconstructed = sum(contribution.values())
        actual = float(month["monthly_return"])
        error = reconstructed - actual
        if abs(error) > 1e-9:
            raise ValueError(f"Attribution bridge fails {rm}: {error}")
        attributions.append(
            dict(
                return_month=rm,
                regression_n=fit["n"],
                r2=fit["r2"],
                modelled_stock_open_value_over_prior_nav=regression_stock_weight,
                **contribution,
                net_return=actual,
                reconstruction_error=error,
            )
        )
        prev_nav = float(month["month_end_nav"])
        prev_end = end

    if len(attributions) != 128:
        raise ValueError("Expected the full 128-month ledger")
    linked = link_contributions([{k: r[k] for k in COMPONENTS} for r in attributions])
    assert abs(sum(linked.values()) - (prev_nav - 1.0)) < 1e-9
    write_csv(OUT / "coefficients.csv", coefficients)
    write_csv(OUT / "regression_observations.csv", observations)
    write_csv(OUT / "monthly_attribution.csv", attributions)
    write_csv(OUT / "linked_contributions.csv", [dict(component=k, initial_wealth_contribution=v) for k, v in linked.items()])

    verification = dict(
        model="dyn3_factor_mom_ramom",
        months=len(attributions),
        cross_section_observations=len(observations),
        max_monthly_reconstruction_error=max(abs(r["reconstruction_error"]) for r in attributions),
        linked_net_return=sum(linked.values()),
        actual_net_return=prev_nav - 1.0,
        linked_components=linked,
        factor_exposure="z-scored contemporaneously known factor rank scores (EP, Low Accruals, Risk-Adjusted Momentum when available); sample std ddof=1",
        regression="Monthly OLS across eligible contemporaneous CSI300 stocks with exact execution-open/month-end-close quotes; HC1 descriptive errors",
        course_reference="lecture05 physical pages 12/30/83/86",
        source_hashes={
            str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in set(sources + [SOURCE / "factors.csv", SOURCE / f"{prefix}_trades.csv", SOURCE / f"{prefix}_monthly.csv"])
        },
    )
    (OUT / "verification.json").write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in verification.items() if k != "source_hashes"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

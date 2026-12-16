"""2015-2025 沪深300月度资格筛选与 EP 因子面板生成脚本。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import hashlib
import json
import math
import statistics
from bisect import bisect_right
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from fundamental_factors import (
    DEFAULT_DATA_ROOT,
    compute_ep_asof,
    get_default_store,
    load_csi300_weight_snapshots,
    load_market_calendar,
)
from low_volatility import RULES as LOWVOL_RULES, compute_lowvol_asof
from model_composition import VERSION as COMP_VERSION, compose_scores
from target_holdings import build_top_n_equal_targets, load_validated_adj_closes

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data_audit" / "t04b_targets_2015_2025"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fieldnames is None:
        if not rows:
            raise ValueError(f"Cannot infer fieldnames for empty CSV: {path}")
        fieldnames = list(rows[0].keys())
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def _verify_pit_row(row: dict[str, Any]) -> None:
    fdate = row["formation_date"]
    for prefix in ("income_q", "income_prev_annual", "income_prev_same"):
        disc = row.get(f"{prefix}_disclosure_date")
        avail = row.get(f"{prefix}_available_date")
        if avail:
            assert disc is not None and disc < avail, (
                f"PIT violation (disclosure >= available): {row['ts_code']} {fdate} {prefix} {disc} vs {avail}"
            )
            assert avail <= fdate, (
                f"PIT violation (available > formation): {row['ts_code']} {fdate} {prefix} {avail}"
            )
    if row["ep_valid"]:
        assert row["status"] == "ok", f"ep_valid True but status={row['status']}"
        assert row["profit_status"] == "ok", f"ep_valid True but profit_status={row['profit_status']}"
        assert row["income_q_available_date"] and row["income_q_available_date"] <= fdate
        assert row["market_cap_date"] == fdate
        assert row["market_cap_yuan"] is not None and row["market_cap_yuan"] > 0
        expected_ep = float(Decimal(str(row["profit_ttm_yuan"])) / Decimal(str(row["market_cap_yuan"])))
        assert abs(row["ep_raw"] - expected_ep) <= 1e-12, (
            f"EP formula mismatch on {fdate} {row['ts_code']}: {row['ep_raw']} vs {expected_ep}"
        )


def _independent_lowvol_from_raw_csv(
    data_root: Path,
    code: str,
    formation_date: str,
    market_dates: list[str],
    window: int = 60,
) -> tuple[float, str, str]:
    end_idx = bisect_right(market_dates, formation_date)
    selected = market_dates[end_idx - window - 1 : end_idx]
    assert len(selected) == window + 1 and selected[-1] == formation_date
    selected_set = set(selected)
    daily: dict[str, tuple[float, float, float]] = {}
    adj: dict[str, float] = {}
    for path in sorted((data_root / "daily" / code).glob("*.csv")):
        for r in read_csv(path):
            d = r["trade_date"]
            if d in selected_set:
                daily[d] = (float(r["open"]), float(r["close"]), float(r["vol"]))
    for path in sorted((data_root / "adj_factor" / code).glob("*.csv")):
        for r in read_csv(path):
            d = r["trade_date"]
            if d in selected_set:
                adj[d] = float(r["adj_factor"])
    closes = []
    for d in selected:
        op, cl, vol = daily[d]
        fac = adj[d]
        assert all(math.isfinite(v) and v > 0 for v in (op, cl, vol, fac))
        closes.append(cl * fac)
    rets = [b / a - 1.0 for a, b in zip(closes, closes[1:])]
    return statistics.stdev(rets), selected[0], selected[-1]


def main() -> None:
    data_cfg_path = ROOT / "项目管理" / "数据使用配置.json"
    comp_cfg_path = ROOT / "项目管理" / "T04-a_合成配置.json"
    data_cfg = json.loads(data_cfg_path.read_text(encoding="utf-8"))
    comp_cfg = json.loads(comp_cfg_path.read_text(encoding="utf-8"))

    assert data_cfg["no_new_downloads"] is True
    assert data_cfg["first_formation"] == "20150430"
    assert data_cfg["first_execution"] == "20150504"
    assert data_cfg["expected_return_months"] == 128
    assert comp_cfg["version"] == COMP_VERSION
    assert comp_cfg["research"]["ep_weight"] == 0.5
    assert comp_cfg["research"]["lowvol_weight"] == 0.5
    assert comp_cfg["factor"]["window"] == 60

    data_root = DEFAULT_DATA_ROOT
    assert data_root.resolve() == DEFAULT_DATA_ROOT.resolve()

    calendar = load_market_calendar()
    by_month: dict[str, list[str]] = defaultdict(list)
    for d in calendar:
        by_month[d[:6]].append(d)

    all_snapshots = load_csi300_weight_snapshots(data_root)
    snapshots = [
        (fname, fdate, codes)
        for fname, fdate, codes in all_snapshots
        if data_cfg["first_formation"] <= fdate <= "20251130"
    ]
    assert len(snapshots) == 128, f"Expected 128 snapshots, got {len(snapshots)}"
    assert snapshots[0][1] == "20150430"
    assert snapshots[-1][1] == "20251128"

    planned_exec_by_formation: dict[str, str] = {}
    for fname, fdate, codes in snapshots:
        assert fdate == by_month[fdate[:6]][-1], f"Snapshot {fname} date {fdate} is not month-end"
        assert len(codes) == 300, f"Snapshot {fname} has {len(codes)} codes, expected 300"
        pos = bisect_right(calendar, fdate)
        assert pos < len(calendar), f"No next market trading day after {fdate}"
        exec_date = calendar[pos]
        planned_exec_by_formation[fdate] = exec_date

    assert planned_exec_by_formation["20150430"] == "20150504"
    return_months = [planned_exec_by_formation[fdate][:6] for _, fdate, _ in snapshots]
    assert return_months[0] == "201505" and return_months[-1] == "202512" and len(set(return_months)) == 128

    all_codes = sorted({c for _, _, codes in snapshots for c in codes})
    prices_by_code, quote_files_loaded = load_validated_adj_closes(all_codes, data_root=data_root)
    store = get_default_store(data_root=data_root)

    all_raw_rows: list[dict[str, Any]] = []
    for fname, fdate, codes in snapshots:
        ep_rows = compute_ep_asof(fdate, codes, store=store)
        lv_rows = compute_lowvol_asof(fdate, codes, prices_by_code, calendar, window=60)
        lv_by_code = {r["ts_code"]: r for r in lv_rows}
        for ep in ep_rows:
            code = ep["ts_code"]
            merged = dict(ep)
            merged["snapshot_file"] = fname
            merged["planned_execution_date"] = planned_exec_by_formation[fdate]
            merged["return_month"] = planned_exec_by_formation[fdate][:6]
            merged["ep_valid"] = (
                merged["status"] == "ok"
                and type(merged.get("ep_raw")) in (int, float)
                and math.isfinite(merged["ep_raw"])
            )
            merged["ep_missing_reason"] = merged.get("missing_reason", "")
            merged.update(lv_by_code[code])
            _verify_pit_row(merged)
            if merged["lowvol_valid"]:
                assert merged["window_end"] == fdate
                assert merged["window_start"] is not None and merged["window_start"] < fdate
                assert merged["return_observations"] == 60
            all_raw_rows.append(merged)

    assert len(all_raw_rows) == 128 * 300

    scored_rows = compose_scores(all_raw_rows, ep_weight=comp_cfg["research"]["ep_weight"])
    assert len(scored_rows) == len(all_raw_rows)

    ep_targets, ep_summaries = build_top_n_equal_targets(
        scored_rows,
        model_id="ep_only",
        score_field="baseline_score",
        eligible_field="baseline_eligible",
        top_n=20,
        planned_exec_by_formation=planned_exec_by_formation,
    )
    res_targets, res_summaries = build_top_n_equal_targets(
        scored_rows,
        model_id="ep50_lv50",
        score_field="research_score",
        eligible_field="research_eligible",
        top_n=20,
        planned_exec_by_formation=planned_exec_by_formation,
    )

    by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in scored_rows:
        by_date[r["formation_date"]].append(r)

    for fdate, group in by_date.items():
        for flag, raw_field, score_field, sign in (
            ("baseline_eligible", "ep_raw", "baseline_score", 1.0),
            ("research_eligible", "ep_raw", "research_ep_score", 1.0),
            ("research_eligible", "vol_daily", "lowvol_score", -1.0),
        ):
            elig = [r for r in group if r[flag]]
            vals = [sign * r[raw_field] for r in elig]
            n = len(vals)
            for r in elig:
                v = sign * r[raw_field]
                indep = (sum(x < v for x in vals) + sum(x == v for x in vals) / 2.0) / n
                assert abs(indep - r[score_field]) < 1e-14, (
                    f"Rank mismatch {fdate} {r['ts_code']} {score_field}: {indep} vs {r[score_field]}"
                )
        for r in group:
            if r["research_eligible"]:
                expected_comp = 0.5 * r["research_ep_score"] + 0.5 * r["lowvol_score"]
                assert abs(expected_comp - r["research_score"]) < 1e-14
            else:
                assert r["research_score"] is None
            if not r["baseline_eligible"]:
                assert r["baseline_score"] is None

    no_lv_inputs = [dict(r, lowvol_valid=False, vol_daily=None, window_start=None, window_end=None) for r in all_raw_rows]
    no_lv_scored = compose_scores(no_lv_inputs, ep_weight=comp_cfg["research"]["ep_weight"])
    no_lv_ep_targets, no_lv_ep_summaries = build_top_n_equal_targets(
        no_lv_scored,
        model_id="ep_only",
        score_field="baseline_score",
        eligible_field="baseline_eligible",
        top_n=20,
        planned_exec_by_formation=planned_exec_by_formation,
    )
    assert [(r["formation_date"], r["ts_code"], r["baseline_eligible"], r["baseline_score"]) for r in no_lv_scored] == [
        (r["formation_date"], r["ts_code"], r["baseline_eligible"], r["baseline_score"]) for r in scored_rows
    ], "Independent EP scores changed when lowvol was removed!"
    assert [(t["formation_date"], t["rank"], t["ts_code"], t["score"], t["target_stock_weight"]) for t in no_lv_ep_targets] == [
        (t["formation_date"], t["rank"], t["ts_code"], t["score"], t["target_stock_weight"]) for t in ep_targets
    ], "Independent EP Top-20 targets changed when lowvol was removed!"
    assert no_lv_ep_summaries == ep_summaries

    rev_scored = compose_scores(list(reversed(all_raw_rows)), ep_weight=comp_cfg["research"]["ep_weight"])
    assert [(r["formation_date"], r["ts_code"], r["baseline_score"], r["research_score"]) for r in rev_scored] == [
        (r["formation_date"], r["ts_code"], r["baseline_score"], r["research_score"]) for r in scored_rows
    ]

    for model_id, targets, summaries, flag, score_field in (
        ("ep_only", ep_targets, ep_summaries, "baseline_eligible", "baseline_score"),
        ("ep50_lv50", res_targets, res_summaries, "research_eligible", "research_score"),
    ):
        t_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for t in targets:
            t_by_date[t["formation_date"]].append(t)
        assert len(summaries) == 128
        for s in summaries:
            fdate = s["formation_date"]
            elig = [r for r in by_date[fdate] if r[flag]]
            expected_picks = sorted(elig, key=lambda r: (-r[score_field], r["ts_code"]))[:20]
            actual_picks = t_by_date[fdate]
            assert len(actual_picks) == len(expected_picks) == s["selected_count"]
            assert s["shortfall_count"] == 20 - s["selected_count"]
            assert abs(s["target_stock_weight_sum"] - 0.05 * s["selected_count"]) < 1e-15
            assert abs(s["target_stock_weight_sum"] + s["target_cash_weight"] - 1.0) < 1e-15
            assert [p["ts_code"] for p in actual_picks] == [p["ts_code"] for p in expected_picks]
            for idx, p in enumerate(actual_picks, start=1):
                assert p["rank"] == idx
                assert abs(p["target_stock_weight"] - 0.05) < 1e-15

    first_prior_path = ROOT / "data_audit" / "delayed_start_2015" / "first_signal_scores.csv"
    archived_panel = OUT_DIR / "all_period_eligibility_scores.csv"
    # Historical snapshots are optional cross-checks, not inputs to scoring.
    archived_rows = read_csv(archived_panel) if archived_panel.exists() else []
    first_prior_rows = (read_csv(first_prior_path) if first_prior_path.exists() else
                        [r for r in archived_rows if r["formation_date"] == "20150430"])
    if first_prior_path.exists() or archived_panel.exists():
        assert len(first_prior_rows) == 300
    first_new_lookup = {r["ts_code"]: r for r in by_date["20150430"]}
    first_mismatches = []
    for old in first_prior_rows:
        code = old["ts_code"]
        new = first_new_lookup[code]
        if (old["baseline_eligible"] == "True") != new["baseline_eligible"]:
            first_mismatches.append((code, "baseline_eligible"))
        if (old["research_eligible"] == "True") != new["research_eligible"]:
            first_mismatches.append((code, "research_eligible"))
        for col in ("baseline_score", "research_score"):
            if old[col]:
                if new[col] is None or abs(float(old[col]) - new[col]) > 1e-13:
                    first_mismatches.append((code, col))
            else:
                if new[col] is not None:
                    first_mismatches.append((code, col))
    assert not first_mismatches, f"Mismatch vs first_signal_scores.csv: {first_mismatches[:5]}"

    prior72_path = ROOT / "data_audit" / "t04a_lowvol" / "stock_scores.csv"
    prior72_rows = (read_csv(prior72_path) if prior72_path.exists() else
                    [r for r in archived_rows if "202001" <= r["return_month"] <= "202512"])
    if prior72_path.exists() or archived_panel.exists():
        assert len(prior72_rows) == 72 * 300
    new_lookup = {(r["formation_date"], r["ts_code"]): r for r in scored_rows}
    prior72_diffs = []
    for old in prior72_rows:
        key = (old["formation_date"], old["ts_code"])
        new = new_lookup[key]
        diff_fields = []
        if (old["baseline_eligible"] == "True") != new["baseline_eligible"]:
            diff_fields.append(("baseline_eligible", old["baseline_eligible"], new["baseline_eligible"]))
        if (old["research_eligible"] == "True") != new["research_eligible"]:
            diff_fields.append(("research_eligible", old["research_eligible"], new["research_eligible"]))
        for col in ("ep_raw", "vol_daily", "baseline_score", "research_score"):
            old_val = float(old[col]) if old[col] else None
            new_val = new[col]
            if (old_val is None) != (new_val is None):
                diff_fields.append((col, old_val, new_val))
            elif old_val is not None and new_val is not None and abs(old_val - new_val) > 1e-12:
                diff_fields.append((col, old_val, new_val))
        if diff_fields:
            prior72_diffs.append({"formation_date": key[0], "ts_code": key[1], "diffs": diff_fields})

    sample_dates = ["20150430", "20160630", "20171229", "20190628", "20220630", "20251128"]
    raw_lowvol_checks = []
    for sdate in sample_dates:
        pick = next(t for t in res_targets if t["formation_date"] == sdate and t["rank"] == 1)
        code = pick["ts_code"]
        indep_vol, w_start, w_end = _independent_lowvol_from_raw_csv(data_root, code, sdate, calendar, window=60)
        row = new_lookup[(sdate, code)]
        assert abs(indep_vol - row["vol_daily"]) < 1e-13
        assert w_start == row["window_start"] and w_end == row["window_end"] == sdate
        raw_lowvol_checks.append(
            {
                "formation_date": sdate,
                "ts_code": code,
                "vol_daily": row["vol_daily"],
                "independent_vol_daily": indep_vol,
                "window_start": w_start,
                "window_end": w_end,
            }
        )

    ep_missing_counter: Counter[str] = Counter()
    lv_missing_counter: Counter[str] = Counter()
    research_inelig_counter: Counter[str] = Counter()

    for r in scored_rows:
        if not r["baseline_eligible"]:
            ep_missing_counter[r["ep_missing_reason"] or "unknown"] += 1
        if not r["lowvol_valid"]:
            lv_missing_counter[r["lowvol_missing_reason"] or "unknown"] += 1
        if not r["research_eligible"]:
            if not r["ep_valid"] and not r["lowvol_valid"]:
                research_inelig_counter["both_ep_and_lowvol_missing"] += 1
            elif not r["ep_valid"]:
                research_inelig_counter["ep_only_missing"] += 1
            else:
                research_inelig_counter["lowvol_only_missing"] += 1

    ep_sum_by_date = {s["formation_date"]: s for s in ep_summaries}
    res_sum_by_date = {s["formation_date"]: s for s in res_summaries}
    period_coverage_rows = []
    for _, fdate, _ in snapshots:
        group = by_date[fdate]
        es = ep_sum_by_date[fdate]
        rs = res_sum_by_date[fdate]
        period_coverage_rows.append(
            {
                "formation_date": fdate,
                "planned_execution_date": planned_exec_by_formation[fdate],
                "return_month": planned_exec_by_formation[fdate][:6],
                "universe_count": len(group),
                "ep_valid_count": sum(r["ep_valid"] for r in group),
                "lowvol_valid_count": sum(r["lowvol_valid"] for r in group),
                "research_eligible_count": sum(r["research_eligible"] for r in group),
                "ep_selected_count": es["selected_count"],
                "ep_shortfall_count": es["shortfall_count"],
                "ep_stock_weight_sum": es["target_stock_weight_sum"],
                "ep_cash_weight": es["target_cash_weight"],
                "ep_tie_at_cutoff": es["tie_at_cutoff"],
                "research_selected_count": rs["selected_count"],
                "research_shortfall_count": rs["shortfall_count"],
                "research_stock_weight_sum": rs["target_stock_weight_sum"],
                "research_cash_weight": rs["target_cash_weight"],
                "research_tie_at_cutoff": rs["tie_at_cutoff"],
            }
        )

    panel_fields = [
        "formation_date",
        "planned_execution_date",
        "return_month",
        "ts_code",
        "snapshot_file",
        "ep_valid",
        "ep_raw",
        "ep_missing_reason",
        "profit_ttm_yuan",
        "market_cap_yuan",
        "income_q_period",
        "income_q_disclosure_date",
        "income_q_available_date",
        "report_age_calendar_days",
        "lowvol_valid",
        "vol_daily",
        "window_start",
        "window_end",
        "lowvol_missing_reason",
        "baseline_eligible",
        "baseline_score",
        "research_eligible",
        "research_ep_score",
        "lowvol_score",
        "research_score",
        "composition_version",
    ]
    panel_export = [{k: r.get(k) for k in panel_fields} for r in scored_rows]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    panel_path = OUT_DIR / "all_period_eligibility_scores.csv"
    coverage_path = OUT_DIR / "period_coverage_summary.csv"
    ep_targets_path = OUT_DIR / "targets_ep_only.csv"
    res_targets_path = OUT_DIR / "targets_ep50_lv50.csv"
    ep_sum_path = OUT_DIR / "summary_ep_only.csv"
    res_sum_path = OUT_DIR / "summary_ep50_lv50.csv"

    write_csv(panel_path, panel_export, panel_fields)
    write_csv(coverage_path, period_coverage_rows)
    write_csv(ep_targets_path, ep_targets)
    write_csv(res_targets_path, res_targets)
    write_csv(ep_sum_path, ep_summaries)
    write_csv(res_sum_path, res_summaries)

    tracked_files = [
        data_cfg_path,
        comp_cfg_path,
        Path(__file__).resolve().parent / "fundamental_factors.py",
        Path(__file__).resolve().parent / "low_volatility.py",
        Path(__file__).resolve().parent / "model_composition.py",
        Path(__file__).resolve().parent / "target_holdings.py",
        Path(__file__),
        panel_path,
        coverage_path,
        ep_targets_path,
        res_targets_path,
        ep_sum_path,
        res_sum_path,
    ]

    verification = {
        "first_period_reference": str(first_prior_path if first_prior_path.exists() else archived_panel) if first_prior_rows else None,
        "last_72_reference": str(prior72_path if prior72_path.exists() else archived_panel) if prior72_rows else None,
        "task": "T04-b_full_128m_pit_and_targets",
        "composition_version": COMP_VERSION,
        "data_policy_version": data_cfg["version"],
        "no_new_downloads": True,
        "returns_or_fees_backtest_run": False,
        "formation_range": [snapshots[0][1], snapshots[-1][1]],
        "planned_execution_range": [
            planned_exec_by_formation[snapshots[0][1]],
            planned_exec_by_formation[snapshots[-1][1]],
        ],
        "return_month_range": [return_months[0], return_months[-1]],
        "periods": len(snapshots),
        "total_stock_periods": len(scored_rows),
        "unique_stocks_across_128_periods": len(all_codes),
        "quote_files_loaded": quote_files_loaded,
        "eligibility_totals": {
            "baseline_eligible": sum(r["baseline_eligible"] for r in scored_rows),
            "lowvol_valid": sum(r["lowvol_valid"] for r in scored_rows),
            "research_eligible": sum(r["research_eligible"] for r in scored_rows),
            "min_ep_valid_per_period": min(r["ep_valid_count"] for r in period_coverage_rows),
            "min_lowvol_valid_per_period": min(r["lowvol_valid_count"] for r in period_coverage_rows),
            "min_research_eligible_per_period": min(r["research_eligible_count"] for r in period_coverage_rows),
        },
        "missing_reason_breakdown": {
            "ep_missing_reasons": dict(ep_missing_counter.most_common()),
            "lowvol_missing_reasons": dict(lv_missing_counter.most_common()),
            "research_ineligible_breakdown": dict(research_inelig_counter.most_common()),
        },
        "targets_summary": {
            "ep_only_rows": len(ep_targets),
            "ep_only_shortfall_periods": sum(s["shortfall_count"] > 0 for s in ep_summaries),
            "ep_only_tie_at_cutoff_periods": sum(s["tie_at_cutoff"] for s in ep_summaries),
            "ep50_lv50_rows": len(res_targets),
            "ep50_lv50_shortfall_periods": sum(s["shortfall_count"] > 0 for s in res_summaries),
            "ep50_lv50_tie_at_cutoff_periods": sum(s["tie_at_cutoff"] for s in res_summaries),
        },
        "consistency_checks": {
            "prior_first_period_20150430_exact_match": len(first_mismatches) == 0 if first_prior_rows else None,
            "prior_72_periods_2020_2025_checked_rows": len(prior72_rows),
            "prior_72_periods_diff_count": len(prior72_diffs),
            "prior_72_periods_diff_sample": prior72_diffs[:10],
        },
        "checks": {
            "all_128_snapshots_month_end_and_300_members": True,
            "pit_available_date_le_formation_all_38400": True,
            "independent_count_rank_recalc_all_128_periods": True,
            "independent_raw_csv_lowvol_samples_pass": True,
            "ep_invariant_when_lowvol_removed_all_128_periods": True,
            "reverse_order_invariant_all_128_periods": True,
            "top20_tie_break_and_cash_accounting_verified": True,
        },
        "raw_lowvol_sample_checks": raw_lowvol_checks,
        "hashes": {str(p.relative_to(ROOT)): digest(p) for p in tracked_files},
    }

    ver_path = OUT_DIR / "verification.json"
    ver_path.write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")

    summary_print = {k: v for k, v in verification.items() if k not in ("hashes", "raw_lowvol_sample_checks")}
    print(json.dumps(summary_print, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

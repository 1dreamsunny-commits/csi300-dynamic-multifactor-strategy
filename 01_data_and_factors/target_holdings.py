"""月度有效股票池筛选与目标权重构建工具。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import math
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from fundamental_factors import DEFAULT_DATA_ROOT, require_valid_date


def load_validated_adj_closes(
    stock_codes: Iterable[str],
    *,
    data_root: Path | str = DEFAULT_DATA_ROOT,
) -> tuple[dict[str, dict[str, float]], int]:
    root = Path(data_root)
    prices_by_code: dict[str, dict[str, float]] = {}
    file_count = 0
    for code in sorted(set(stock_codes)):
        daily: dict[str, dict[str, str]] = {}
        adj: dict[str, dict[str, str]] = {}
        for kind, dest in (("daily", daily), ("adj_factor", adj)):
            folder = root / kind / code
            if not folder.exists():
                continue
            for path in sorted(folder.glob("*.csv")):
                file_count += 1
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    for raw in csv.DictReader(stream):
                        if raw.get("ts_code") != code:
                            raise ValueError(f"Stock code mismatch in {path}: expected {code}, got {raw.get('ts_code')}")
                        d = require_valid_date(raw.get("trade_date", ""), "trade_date")
                        if d in dest and dest[d] != raw:
                            raise ValueError(f"Conflicting {kind} row for {code} on {d} in {path}")
                        dest[d] = raw
        valid: dict[str, float] = {}
        for d, row in daily.items():
            adj_row = adj.get(d)
            if not adj_row:
                continue
            try:
                op = float(row["open"])
                cl = float(row["close"])
                vol = float(row["vol"])
                factor = float(adj_row["adj_factor"])
            except (KeyError, ValueError, TypeError):
                continue
            if all(math.isfinite(v) and v > 0.0 for v in (op, cl, vol, factor)):
                valid[d] = cl * factor
        prices_by_code[code] = valid
    return prices_by_code, file_count


def build_top_n_equal_targets(
    scored_rows: Sequence[Mapping[str, Any]],
    *,
    model_id: str,
    score_field: str,
    eligible_field: str,
    top_n: int = 20,
    planned_exec_by_formation: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if type(top_n) is not int or top_n < 1:
        raise ValueError("top_n must be a positive integer")
    unit_weight = 1.0 / top_n

    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()
    for row in scored_rows:
        fdate = require_valid_date(row["formation_date"], "formation_date")
        code = row["ts_code"]
        if (fdate, code) in seen:
            raise ValueError(f"Duplicate (formation_date, ts_code): {(fdate, code)}")
        seen.add((fdate, code))
        groups[fdate].append(row)

    target_rows: list[dict[str, Any]] = []
    period_summaries: list[dict[str, Any]] = []

    for fdate in sorted(groups):
        group = groups[fdate]
        planned_exec = planned_exec_by_formation[fdate] if planned_exec_by_formation is not None else ""
        return_month = planned_exec[:6] if planned_exec else ""

        eligible: list[Mapping[str, Any]] = []
        for r in group:
            flag = r.get(eligible_field, False)
            if type(flag) is not bool:
                raise ValueError(f"Non-boolean eligibility flag {eligible_field!r} on {fdate} {r['ts_code']}")
            if flag:
                score = r.get(score_field)
                if type(score) not in (int, float) or not math.isfinite(score):
                    raise ValueError(f"Invalid score {score!r} for eligible stock {r['ts_code']} on {fdate}")
                eligible.append(r)

        ordered = sorted(eligible, key=lambda r: (-float(r[score_field]), r["ts_code"]))
        selected = ordered[:top_n]

        tie_at_cutoff = False
        cutoff_tie_codes: list[str] = []
        if len(ordered) > top_n:
            cutoff_score = float(ordered[top_n - 1][score_field])
            next_score = float(ordered[top_n][score_field])
            if cutoff_score == next_score:
                tie_at_cutoff = True
                cutoff_tie_codes = [r["ts_code"] for r in ordered if float(r[score_field]) == cutoff_score]

        selected_count = len(selected)
        shortfall_count = top_n - selected_count
        stock_weight_sum = selected_count * unit_weight
        cash_weight = 1.0 - stock_weight_sum

        for rank, r in enumerate(selected, start=1):
            target_rows.append(
                {
                    "model_id": model_id,
                    "formation_date": fdate,
                    "planned_execution_date": planned_exec,
                    "return_month": return_month,
                    "rank": rank,
                    "ts_code": r["ts_code"],
                    "score": float(r[score_field]),
                    "target_stock_weight": unit_weight,
                    "ep_raw": r.get("ep_raw"),
                    "vol_daily": r.get("vol_daily"),
                    "baseline_score": r.get("baseline_score"),
                    "research_ep_score": r.get("research_ep_score"),
                    "lowvol_score": r.get("lowvol_score"),
                    "research_score": r.get("research_score"),
                    "tie_at_cutoff": tie_at_cutoff,
                    "composition_version": r.get("composition_version", ""),
                }
            )

        period_summaries.append(
            {
                "model_id": model_id,
                "formation_date": fdate,
                "planned_execution_date": planned_exec,
                "return_month": return_month,
                "universe_count": len(group),
                "eligible_count": len(eligible),
                "selected_count": selected_count,
                "shortfall_count": shortfall_count,
                "target_stock_weight_each": unit_weight if selected_count > 0 else 0.0,
                "target_stock_weight_sum": stock_weight_sum,
                "target_cash_weight": cash_weight,
                "tie_at_cutoff": tie_at_cutoff,
                "cutoff_tie_codes": ";".join(cutoff_tie_codes),
            }
        )

    return target_rows, period_summaries

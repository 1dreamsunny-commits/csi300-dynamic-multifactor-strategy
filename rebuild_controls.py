"""对照组合持仓离线重建脚本：根据归档因子面板复算 EP 基准与静态对照持仓。"""

import csv
from collections import defaultdict
from pathlib import Path
import project_paths
from planD_portfolio import capped_inverse_vol

ROOT = project_paths.ROOT
DATA = ROOT / "data_audit"
DEST = DATA / "rebuilt_controls"


def records(file):
    with file.open(encoding="utf-8-sig") as stream:
        yield from csv.DictReader(stream)


def rebuild(static):
    panel = (DATA / "planD_unified_20261203/factors.csv" if static else
             DATA / "t04b_targets_2015_2025/all_period_eligibility_scores.csv")
    months = defaultdict(list)
    for row in records(panel):
        if static:
            ep, ac = float(row["ep_score"]), float(row["acc_score"])
            score = ((ep + ac) / 2 if row["mom_fallback"] == "True" else
                     .4 * ep + .4 * ac + .2 * float(row["mom_score"]))
        elif row["baseline_score"]:
            score = float(row["baseline_score"])
        else:
            continue
        months[row["return_month"]].append((score, row))
    output = []
    for month, pool in sorted(months.items()):
        top = sorted(pool, key=lambda pair: (-pair[0], pair[1]["ts_code"]))[:20]
        if len(top) != 20:
            raise ValueError(month)
        if static:
            weights = capped_inverse_vol([(t["ts_code"], float(t["vol_daily"]) if t["vol_daily"] else None)
                                          for _, t in top])
        for score, t in top:
            code = t["ts_code"]
            if static:
                output.append(dict(return_month=month, formation_date=t["formation_date"], exec_date=t["exec_date"],
                                   ts_code=code, q=weights[code], q_equal=.05, vol_daily=t["vol_daily"], score=score))
            else:
                output.append(dict(model="ep_only", alpha="", return_month=month, formation_date=t["formation_date"],
                                   planned_execution_date=t["planned_execution_date"], ts_code=code, target_weight=.05))
    path = DEST / ("stock_targets.csv" if static else "targets.csv")
    DEST.mkdir(exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(output[0]))
        writer.writeheader()
        writer.writerows(output)
    source = DATA / "planD_unified_20261203/stock_targets.csv" if static else ROOT / "experiments/momentum_alpha_20261202/targets.csv"
    field = "q" if static else "target_weight"
    def values(rows):
        return {(t["return_month"], t["ts_code"]): float(t[field]) for t in rows if static or t["model"] == "ep_only"}
    if source.exists():
        old, new = values(records(source)), values(output)
        if old.keys() != new.keys() or any(abs(old[k]-new[k]) > 1e-10 for k in old):
            raise ValueError(f"Mismatch {path.name}: {len(old.keys() ^ new.keys())} changed keys")
    print(path.name, len(output), "positions")


if __name__ == "__main__":
    rebuild(False)
    rebuild(True)

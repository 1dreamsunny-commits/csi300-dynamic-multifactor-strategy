"""全链路一键复现入口：依次运行回测、归因、稳健性检验、产品测算、出图与可选建仓核验。"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def run_step(idx: int, title: str, cmd: list[str]) -> None:
    t0 = time.perf_counter()
    print(f"\n[{idx}] {title} -> {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=ROOT, check=False)
    if proc.returncode != 0:
        raise SystemExit(f"Step {idx} failed (exit {proc.returncode}): {' '.join(cmd)}")
    print(f"    OK ({time.perf_counter() - t0:.1f}s)")


def print_key_summary(include_live=False) -> None:
    print("\n" + "=" * 72)
    print("核心结果核验汇总 (dyn3 + sector_max4)")
    print("=" * 72)

    summary_csv = ROOT / "data_audit/dyn3_unified_20261203/lecture09_metrics.csv"
    if summary_csv.exists():
        with summary_csv.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            if r["strategy"] == "dyn3_bond50_gold50":
                print(
                    f"  {r['horizon']} (5bp): "
                    f"Cum={float(r['total_return']):+.2%}, "
                    f"CAGR={float(r['cagr_months']):.2%}, "
                    f"Sharpe={float(r['sharpe']):.3f}, "
                    f"MDD={float(r['max_drawdown']):.2%}"
                )

    attr_json = ROOT / "data_audit/dyn3_cross_section_20261203/verification.json"
    if attr_json.exists():
        a = json.loads(attr_json.read_text(encoding="utf-8"))
        print(
            f"  横截面归因 (201505-202512): 累计净收益={a.get('linked_net_return', 0):+.4%}, "
            f"最大月误差={a.get('max_monthly_reconstruction_error', 0):.2e}"
        )

    l9_json = ROOT / "data_audit/dyn3_unified_20261203/lecture09_evaluation.json"
    if l9_json.exists():
        l9 = json.loads(l9_json.read_text(encoding="utf-8"))
        p = l9["paired_summary"]["vs_csi300"]
        print(
            f"  40x504d 配对检验 vs 沪深300: 胜出 {p['n_win']}/{p['n_valid']} ({p['win_rate']:.1%}), "
            f"中位差={p['median_diff']:+.3f}"
        )

    products = ROOT / "data_audit/t07_product_economics/t07_summary.json"
    if products.exists():
        product = json.loads(products.read_text(encoding="utf-8"))
        standard = next(r for r in product["fee_erosion"] if r["fee_plan"] == "std_1p5_20")
        print(f"  后期模拟标准双费年化 {standard['cagr_months']:.2%}, "
              f"容量分析 {product['capacity']['trades_analyzed']} 笔交易")

    v26_json = ROOT / "data_audit/dyn3_asof_20261204/independent_verification.json"
    if include_live and v26_json.exists():
        v = json.loads(v26_json.read_text(encoding="utf-8"))
        print(
            f"  2026-12-04 首次模拟建仓核验: status={v['status']}, "
            f"持股={v['stock_count']}只/{len(v['sector_counts'])}行业, "
            f"20日影子波={v['sigma_ann']:.2%}, 12月误差={v['max_dec_daily_ledger_error']:.2e}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="一键复现 dyn3 + sector_max4 全链路")
    parser.add_argument("--skip-backtest", action="store_true", help="跳过历史面板构建与全量回测，直接运行下游步骤")
    parser.add_argument("--verify-live", action="store_true", help="另行核验已有的2026年目标清单")
    parser.add_argument("--with-live-refresh", action="store_true", help="重新执行 2026-12-04 续算脚本")
    args = parser.parse_args()

    py = sys.executable
    steps: list[tuple[str, list[str]]] = []
    if not args.skip_backtest:
        steps.append(("历史资格面板与EP基准", [py, "01_data_and_factors/run_t04b_targets.py"]))
        steps.append(("统一 22 资产三层回测与逐日独立对账", [py, "02_portfolio_and_backtest/run_dyn3_unified.py"]))
    steps.extend([
        ("Lecture 05 横截面多因子 OLS 收益归因", [py, "03_evaluation_and_product/cross_section_attribution_dyn3.py"]),
        ("Lecture 09 绩效指标与 40x504d 配对稳健性检验", [py, "03_evaluation_and_product/evaluate_dyn3_lecture09.py"]),
        ("T07 私募费率侵蚀与情景流动性容量测算", [py, "03_evaluation_and_product/run_t07_product_analysis.py"]),
    ])
    if args.with_live_refresh:
        steps.append(("2026 连续影子续算至 2026-12-04 收盘", [py, "04_live_2026_and_order/run_dyn3_asof_20261204.py"]))
    if args.verify_live or args.with_live_refresh:
        steps.append(("2026-12-04 首次模拟建仓清单独立核验", [py, "04_live_2026_and_order/verify_dyn3_asof_20261204.py"]))
    steps.extend([
        ("生成全套 300DPI 回测、归因与稳健性图表", [py, "03_evaluation_and_product/plot_dyn3_backtest.py"]),
    ])

    for i, (title, cmd) in enumerate(steps, 1):
        run_step(i, title, cmd)

    print_key_summary(args.verify_live or args.with_live_refresh)


if __name__ == "__main__":
    main()

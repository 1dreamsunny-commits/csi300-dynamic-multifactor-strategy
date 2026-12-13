"""回测净值、月度热力图、归因瀑布图、仓位配置与稳健性图表绘制脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import json
import math
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.ticker import PercentFormatter
from backtest_engine import compute_metrics
from run_t04c_net_backtest import load_csi300_index
from fundamental_factors import DEFAULT_DATA_ROOT

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data_audit/dyn3_unified_20261203"
ATTR = ROOT / "data_audit/dyn3_cross_section_20261203"
OUT = ROOT / "figures/dyn3_20261203"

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
COLORS = {"dyn3": "#BB4B45", "ep": "#3975A4", "index": "#7C838A"}
LABELS = {"dyn3": "dyn3 动态三因子股债金", "ep": "独立 EP", "index": "沪深300价格指数"}


def read(p: Path):
    with p.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def save(fig, name, axes=None, ids=None):
    fig.canvas.draw()
    fig.savefig(OUT / f"{name}.png", dpi=300)
    fig.savefig(OUT / f"{name}.pdf", dpi=300)
    fig.savefig(OUT / f"{name}.svg", dpi=300)
    plt.close(fig)


def lecture09_lookup():
    rows = read(SOURCE / "lecture09_metrics.csv")
    return {(r["horizon"], r["strategy"]): r for r in rows}


def dataset(start: str):
    result = {}
    for model, short in [("dyn3_bond50_gold50", "dyn3"), ("ep_only", "ep")]:
        key = f"{start}_{model}_5bp"
        ds = read(SOURCE / f"{key}_daily_nav.csv")
        ms = read(SOURCE / f"{key}_monthly.csv")
        result[short] = dict(daily=ds, monthly=ms, metrics=compute_metrics(ms, ds))
    first = result["dyn3"]["monthly"][0]["exec_date"]
    last = result["dyn3"]["monthly"][-1]["end_date"]
    bars = load_csi300_index(DEFAULT_DATA_ROOT, first, last)
    base = bars[first][0]
    ds = [dict(date=d, return_month=d[:6], nav=values[1] / base) for d, values in sorted(bars.items())]
    ms = []
    prev = 1.0
    for m in result["dyn3"]["monthly"]:
        nv = bars[m["end_date"]][1] / base
        ms.append(
            dict(
                return_month=m["return_month"],
                monthly_return=nv / prev - 1.0,
                two_way_turnover_ratio=0,
                commission=0,
                stamp_duty=0,
                slippage=0,
                total_cost=0,
                blocked_count=0,
            )
        )
        prev = nv
    result["index"] = dict(daily=ds, monthly=ms, metrics=compute_metrics(ms, ds))
    return result


def years(data):
    values = {}
    for short, r in data.items():
        grouped = {}
        for m in r["monthly"]:
            y = m["return_month"][:4]
            grouped[y] = grouped.get(y, 1.0) * (1.0 + float(m["monthly_return"]))
        values[short] = {y: v - 1.0 for y, v in grouped.items()}
    return values


def overview(start: str, name: str, l9: dict):
    data = dataset(start)
    yr = years(data)
    yearlist = sorted(yr["dyn3"])
    end = "2025-12"
    horizon = f"{start}-202512"

    fig = plt.figure(figsize=(16, 9))
    grid = fig.add_gridspec(2, 2, width_ratios=[2.4, 1.25], height_ratios=[2.3, 1], left=0.07, right=0.97, bottom=0.12, top=0.86, hspace=0.16, wspace=0.27)
    nav = fig.add_subplot(grid[0, 0])
    dd = fig.add_subplot(grid[1, 0], sharex=nav)
    stats = fig.add_subplot(grid[0, 1])
    annual = fig.add_subplot(grid[1, 1])
    stats.axis("off")

    for short, r in data.items():
        dates = [datetime.strptime(x["date"], "%Y%m%d") for x in r["daily"]]
        values = np.array([float(x["nav"]) for x in r["daily"]])
        drawdown = values / np.maximum.accumulate(np.r_[1.0, values])[1:] - 1.0
        nav.plot(dates, values, color=COLORS[short], lw=2.2 if short == "dyn3" else 1.4, linestyle="--" if short == "index" else "-", label=LABELS[short])
        dd.plot(dates, drawdown, color=COLORS[short], lw=1.2, linestyle="--" if short == "index" else "-")
        if short == "dyn3":
            dd.fill_between(dates, drawdown, 0, color=COLORS[short], alpha=0.14)

    nav.set_ylabel("累计净值（初始资金 = 1）")
    handles, labels = nav.get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper left", bbox_to_anchor=(0.36, 0.884), ncol=3, fontsize=9, frameon=False)
    nav.grid(axis="y", color="#E6E7E9", lw=0.6)
    nav.tick_params(labelbottom=False)
    nav.set_ylim(bottom=0)
    nav.set_title("a  扣费累计净值", loc="left", fontsize=12, pad=11)

    dd.set_ylabel("回撤")
    dd.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    dd.grid(axis="y", color="#E6E7E9", lw=0.6)
    dd.set_title("b  逐日回撤", loc="left", fontsize=11, pad=7)
    dd.xaxis.set_major_locator(mdates.YearLocator(1 if len(yearlist) <= 7 else 2))
    dd.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    strat_map = {"dyn3": "dyn3_bond50_gold50", "ep": "ep_only", "index": "csi300"}
    fields = [
        ("累计收益", "total_return", "pct"),
        ("复合年化", "cagr_months", "pct"),
        ("年化波动", "ann_vol", "pct"),
        ("年化夏普", "sharpe", "num"),
        ("Sortino", "sortino", "num"),
        ("最大回撤", "max_drawdown", "pct"),
        ("CVaR.95", "cvar_95", "pct"),
    ]
    table = []
    for label, field, fmt in fields:
        row_vals = []
        for s in ["dyn3", "ep", "index"]:
            v = float(l9[(horizon, strat_map[s])][field])
            row_vals.append(f"{v:.3f}" if fmt == "num" else f"{v:.2%}")
        table.append([label] + row_vals)
    tab = stats.table(cellText=table, colLabels=["指标", "dyn3股债金", "独立EP", "沪深300"], cellLoc="center", colWidths=[0.30, 0.24, 0.23, 0.23], bbox=[0, 0.20, 1, 0.78])
    tab.auto_set_font_size(False)
    tab.set_fontsize(8.8)
    for (row, col), cell in tab.get_celld().items():
        cell.set_edgecolor("white")
        cell.set_facecolor("#EAF0F5" if row == 0 else "#F5F7F9" if row % 2 else "white")
        if col == 1 and row > 0:
            cell.get_text().set_color(COLORS["dyn3"])
    stats.text(
        0,
        0.13,
        "口径对齐 Lecture 09 第6页：rf=0，日夏普/Sortino 乘 √252\nCVaR.95 为最差 5% 日收益平均损失；股票滑点 5bp、ETF 6bp",
        transform=stats.transAxes,
        fontsize=8.5,
        color="#555B63",
        va="top",
        linespacing=1.55,
    )

    x = np.arange(len(yearlist))
    width = 0.24
    for j, short in enumerate(["dyn3", "ep", "index"]):
        annual.bar(x + (j - 1) * width, [yr[short][y] for y in yearlist], width, color=COLORS[short], label=LABELS[short], zorder=3)
    annual.axhline(0, color="#92979D", lw=0.6)
    annual.set_xticks(x, yearlist, rotation=45, rotation_mode="anchor", ha="right", fontsize=8.5)
    annual.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    annual.grid(axis="y", color="#E6E7E9", lw=0.6, zorder=0)
    annual.set_title("c  逐年收益", loc="left", fontsize=11, pad=7)

    subtitle = f"{start[:4]}-{start[4:]} 至 {end} | 12M 因子动量 + 风险调整动量 + 单一级行业≤4只 | 统一 22 资产账户"
    fig.text(0.07, 0.95, "dyn3 动态三因子股债金策略 · 历史回测", fontsize=20, weight="bold", color="#243647")
    fig.text(0.07, 0.903, subtitle, fontsize=11, color="#606970")
    foot = "沪深300为不含股息价格指数；历史样本均已查看，非未见样本外检验。"
    if start == "201505":
        foot += " 2015年为5—12月；长区间含3笔退出行情条件桥接。"
    fig.text(0.07, 0.025, foot, fontsize=9, color="#6A7077")

    save(fig, name, axes=[nav, dd], ids=["nav", "drawdown"])
    rows = [dict(horizon=horizon, series=short, return_month=m["return_month"], monthly_return=m["monthly_return"]) for short, r in data.items() for m in r["monthly"]]
    with (OUT / f"{name}_source.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def monthly_table():
    data = dataset("201901")
    yr = years(data)
    yearslist = sorted(yr["dyn3"])
    cells = []
    labels = []
    lookup = {s: {m["return_month"]: float(m["monthly_return"]) for m in r["monthly"]} for s, r in data.items()}
    for year in yearslist:
        for short in ["index", "ep", "dyn3"]:
            values = [lookup[short].get(year + f"{m:02d}") for m in range(1, 13)] + [yr[short][year]]
            cells.append(["—" if v is None else f"{v:.2%}" for v in values])
            labels.append(f"{year}  " + ("dyn3 股债金" if short == "dyn3" else LABELS[short]))

    fig, ax = plt.subplots(figsize=(17, 10))
    ax.axis("off")
    table = ax.table(cellText=cells, rowLabels=labels, colLabels=[f"{m}月" for m in range(1, 13)] + ["全年"], cellLoc="center", rowLoc="left", bbox=[0.16, 0.03, 0.84, 0.89])
    table.auto_set_font_size(False)
    table.set_fontsize(9.1)
    for (row, col), cell in table.get_celld().items():
        cell.set_edgecolor("#DDE1E5")
        cell.set_linewidth(0.4)
        if row == 0:
            cell.set_facecolor("#E5EDF4")
            cell.get_text().set_weight("bold")
        elif col == -1:
            cell.set_facecolor("#F0F3F6")
            cell.get_text().set_color(COLORS[["index", "ep", "dyn3"][(row - 1) % 3]])
        else:
            v = float(cells[row - 1][col].replace("%", "")) / 100.0
            intensity = min(abs(v) / 0.18, 1.0) * 0.40
            base = np.array([0.90, 0.46, 0.36]) if v >= 0 else np.array([0.30, 0.52, 0.73])
            cell.set_facecolor(tuple((1 - intensity) * np.ones(3) + intensity * base))
            if col == 12:
                cell.get_text().set_weight("bold")
    ax.text(0.0, 1.01, "dyn3 逐月与逐年扣费收益｜2019—2025", transform=ax.transAxes, fontsize=18, weight="bold", color="#243647")
    fig.text(0.04, 0.025, "全年收益由当年各月复利得到，不是月收益之和。颜色仅辅助阅读；所有单元格保留实际数值。", fontsize=9, color="#606970")
    fig.subplots_adjust(left=0.025, right=0.99, top=0.92, bottom=0.06)
    save(fig, "03_月度收益表_2019_2025", axes=[ax])


def attribution_figures():
    coefficients = read(ATTR / "coefficients.csv")
    months = sorted({r["return_month"] for r in coefficients})
    dates = [datetime.strptime(m, "%Y%m") for m in months]
    fig, (ax, quality) = plt.subplots(2, 1, figsize=(14, 8), sharex=True, gridspec_kw={"height_ratios": [2, 1]})
    for name, label, color in [("ep", "价值 EP", "#3975A4"), ("accrual", "低应计质量", "#C58436"), ("ramom", "风险调整动量 M/σ", "#7762A4")]:
        values = {r["return_month"]: float(r["coefficient"]) for r in coefficients if r["factor"] == name}
        ax.plot(dates, [values[m] for m in months], color=color, lw=1.4, label=label)
    ax.axhline(0, color="#969CA2", lw=0.7)
    ax.legend(ncol=3, loc="upper left")
    ax.set_ylabel("当月截面因子系数")
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    ax.set_title("a  每期已知暴露 → 随后个股收益的横截面回归", loc="left", fontsize=12)

    rs = {r["return_month"]: float(r["r2"]) for r in coefficients}
    quality.bar(dates, [rs[m] for m in months], width=20, color="#7894AA")
    quality.set_ylabel("截面 R²")
    quality.set_ylim(0, max(0.25, max(rs.values()) * 1.12))
    quality.set_title("b  三项秩分暴露的当期解释度", loc="left", fontsize=11)
    quality.xaxis.set_major_locator(mdates.YearLocator())
    quality.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    for a in [ax, quality]:
        a.grid(axis="y", color="#E5E8EB", lw=0.6)
    fig.suptitle("dyn3 横截面因子收益与解释度｜84个月", fontsize=17, weight="bold", x=0.07, ha="left")
    fig.text(0.07, 0.025, "暴露为当期因子排名分数的截面标准化值；系数用于事后解释，不是交易时已知收益，也不代表因果关系。", fontsize=9, color="#606970")
    fig.subplots_adjust(left=0.08, right=0.97, top=0.88, bottom=0.11, hspace=0.28)
    save(fig, "04_横截面因子收益_2019_2025", axes=[ax, quality], ids=["factor_returns", "r_squared"])

    rows = read(ATTR / "linked_contributions.csv")
    names = {
        "intercept": "共同截距",
        "ep": "价值因子 (EP)",
        "accrual": "低应计质量",
        "ramom": "风险调整动量",
        "stock_residual": "股票残差",
        "unmodelled_stock": "模型外股票",
        "overnight_stock": "股票隔夜",
        "overnight_bond": "国债隔夜",
        "overnight_gold": "黄金隔夜",
        "bond_intramonth": "国债月内",
        "gold_intramonth": "黄金月内",
        "cost": "交易费用",
    }
    values = [float(r["initial_wealth_contribution"]) for r in rows]
    fig, ax = plt.subplots(figsize=(12, 8))
    y = np.arange(len(rows))
    ax.barh(y, values, color=[COLORS["dyn3"] if v >= 0 else COLORS["ep"] for v in values], height=0.67)
    ax.set_yticks(y, [names[r["component"]] for r in rows])
    ax.invert_yaxis()
    ax.axvline(0, color="#777E86", lw=0.8)
    extent = max(abs(v) for v in values)
    ax.set_xlim(min(values) - extent * 0.14, max(values) + extent * 0.22)
    for yi, v in zip(y, values):
        ax.text(v + extent * 0.018 if v >= 0 else v - extent * 0.018, yi, f"{v:+.3f}", ha="left" if v >= 0 else "right", va="center", fontsize=10)
    total_gain = sum(values)
    ax.set_xlabel("累计净值增量贡献（初始资金 = 1）")
    ax.set_title(f"dyn3 累计收益的可加总归因｜2019—2025（合计 {total_gain:+.3f}）", loc="left", fontsize=16, weight="bold", pad=18)
    fig.text(0.14, 0.025, f"按每月期初累计净值衔接贡献；所有分项之和精确等于账户累计净收益（{total_gain:+.2%}）。截距按实际股票暴露缩放，ETF 与费用单列。", fontsize=9, color="#606970")
    fig.subplots_adjust(left=0.15, right=0.96, top=0.90, bottom=0.11)
    save(fig, "05_累计收益归因_2019_2025", axes=[ax])


def allocation():
    ds = read(SOURCE / "201901_dyn3_bond50_gold50_5bp_daily_nav.csv")
    dates = [datetime.strptime(r["date"], "%Y%m%d") for r in ds]
    fig, ax = plt.subplots(figsize=(14, 5.4))
    values = [[float(r[k]) for r in ds] for k in ["stock_weight", "bond_weight", "gold_weight", "cash_weight"]]
    ax.stackplot(dates, *values, colors=["#7899B3", "#8DAA9D", "#D8B366", "#D8DDE2"], labels=["股票实际仓位", "国债ETF", "黄金ETF", "真实现金"])
    ax.set_ylim(0, 1)
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    ax.xaxis.set_major_locator(mdates.YearLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    fig.text(0.07, 0.94, "dyn3 股债金实际仓位｜月末调仓、月内自然漂移", fontsize=17, weight="bold")
    ax.legend(loc="lower left", ncol=4, bbox_to_anchor=(0, 1.02), fontsize=10)
    fig.subplots_adjust(left=0.07, right=0.98, top=0.76, bottom=0.13)
    save(fig, "06_股债金实际配置_2019_2025", axes=[ax])


def lecture09_robustness_and_weights():
    paired = read(SOURCE / "lecture09_paired_40x504d.csv")
    eval_j = json.loads((SOURCE / "lecture09_evaluation.json").read_text(encoding="utf-8"))["paired_summary"]
    wh = read(SOURCE / "monthly_factor_weights.csv")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(16, 6.2), gridspec_kw={"width_ratios": [1.0, 1.35]})

    d_pland = [float(r["diff_sh_vs_planD"]) for r in paired]
    d_ep = [float(r["diff_sh_vs_ep"]) for r in paired]
    d_idx = [float(r["diff_sh_vs_csi300"]) for r in paired]
    w_p = eval_j["vs_planD_bond50_gold50"]["win_rate"]
    w_e = eval_j["vs_ep_only"]["win_rate"]
    w_i = eval_j["vs_csi300"]["win_rate"]
    bp = ax1.boxplot(
        [d_pland, d_ep, d_idx],
        tick_labels=[f"vs 静态planD\n(胜率 {w_p:.1%})", f"vs 独立EP\n(胜率 {w_e:.1%})", f"vs 沪深300\n(胜率 {w_i:.1%})"],
        patch_artist=True,
        widths=0.5,
    )
    for patch, c in zip(bp["boxes"], ["#D98880", "#7FB3D5", "#AEB6BF"]):
        patch.set_facecolor(c)
        patch.set_alpha(0.75)
    for med in bp["medians"]:
        med.set_color("#1F2D3D")
        med.set_linewidth(1.8)
    ax1.axhline(0, color="#6A7077", lw=0.9, ls="--")
    ax1.grid(axis="y", color="#E6E7E9", lw=0.6)
    ax1.set_ylabel("夏普比率配对差值（dyn3 − 对照）")
    ax1.set_title("a  40组随机504日连续子区间配对 Sharpe 差值（Lecture 09）", loc="left", fontsize=11.5, pad=10)

    dates = [datetime.strptime(r["return_month"], "%Y%m") for r in wh]
    w_ep = [float(r["w_ep"]) for r in wh]
    w_ac = [float(r["w_acc"]) for r in wh]
    w_mo = [float(r["w_ramom"]) for r in wh]
    ax2.stackplot(dates, w_ep, w_ac, w_mo, colors=["#3975A4", "#C58436", "#7762A4"], alpha=0.82, labels=["价值 EP", "低应计质量", "风险调整动量 M/σ"])
    ax2.set_ylim(0, 1)
    ax2.yaxis.set_major_formatter(PercentFormatter(1))
    ax2.xaxis.set_major_locator(mdates.YearLocator(2))
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax2.legend(loc="lower left", ncol=3, bbox_to_anchor=(0, 1.01), fontsize=9.5)
    ax2.set_ylabel("第一层动态因子权重")
    ax2.set_title("b  12个月因子动量动态权重演进（严格 PIT，IC 0.05 截断）", loc="left", fontsize=11.0, pad=34)

    fig.suptitle("dyn3 稳健性配对检验与动态权重演进｜2015—2025", fontsize=16.5, weight="bold", x=0.06, ha="left")
    fig.text(0.06, 0.025, "左图按 Lecture 09 抽取固定种子(20261203)的40组504交易日连续区间；右图每期仅用已完成历史12个月Rank IC均值。", fontsize=9.5, color="#606970")
    fig.subplots_adjust(left=0.06, right=0.97, top=0.79, bottom=0.14, wspace=0.22)
    save(fig, "07_课件稳健性与动态权重_2015_2025", axes=[ax1, ax2], ids=["paired_sharpe", "dynamic_weights"])


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    l9 = lecture09_lookup()
    contract = dict(
        backend="python",
        model="dyn3_factor_mom_ramom",
        source="data_audit/dyn3_unified_20261203 and dyn3_cross_section_20261203",
        course_alignment="Lecture 02/05/09 (Sortino, CVaR.95, 40x504d paired subperiods, exact cross-sectional attribution)",
        export=["PNG", "PDF", "SVG"],
    )
    (OUT / "figure_contract.json").write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
    overview("201901", "01_主回测_2019_2025", l9)
    overview("201505", "02_长区间回测_2015_2025", l9)
    monthly_table()
    attribution_figures()
    allocation()
    lecture09_robustness_and_weights()
    print("Rendered seven dyn3 figure sets:", OUT, flush=True)


if __name__ == "__main__":
    main()

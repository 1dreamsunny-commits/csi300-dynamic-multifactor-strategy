"""22资产目标权重整数百分比换算与模拟组合下单表生成模块。"""

from __future__ import annotations


import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import argparse
import csv
import json
import math
import os
import statistics
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from getpass import getpass
from pathlib import Path
from typing import Any

from download_t02_data import SPECS, request_rows
from extend_csi300_history import WindowRateLimiter, safe_write
from fundamental_factors import (
    compute_disclosure_and_available_date,
    find_latest_available_period,
    index_statement_rows,
    previous_annual_period,
    previous_year_period,
    select_period_field,
)
from model_composition import _rank
from planD_portfolio import capped_inverse_vol, account_targets, shadow_exposure

LIVE_ROOT = Path("D:/spyder/data/csi300_live")
DEFAULT_SHADOW_NAV = Path(__file__).resolve().parents[1] / "data_audit/planD_live_2026/shadow_daily.csv"
OUT_DIR = Path(__file__).resolve().parents[1] / "experiments/xueqiu_live_order"


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv_atomic(path: Path, fields: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def fetch_or_load(
    path: Path,
    api: str,
    params: dict[str, Any],
    fields: list[str],
    token: str,
    limiter: WindowRateLimiter,
    *,
    refresh: bool = False,
    offline: bool = False,
) -> list[dict[str, str]]:
    if path.exists() and (offline or not refresh):
        return read_csv_rows(path)
    if offline:
        raise RuntimeError(f"离线模式缺少缓存：{path}；未发起网络请求")
    rows = request_rows(api, token, params, fields, limiter)
    write_csv_atomic(path, fields, rows)
    return read_csv_rows(path)


def inv_vol_weights(items: list[tuple[str, float | None]], cap: float = 0.10) -> dict[str, float]:
    return capped_inverse_vol(items, cap=cap)


def realized_vol_60(prices: dict[str, float], days: list[str]) -> float | None:
    closes = [prices.get(d) for d in days]
    if len(days) != 61 or any(v is None or not math.isfinite(v) or v <= 0 for v in closes):
        return None
    sigma = statistics.stdev(b / a - 1 for a, b in zip(closes, closes[1:]))
    return sigma if math.isfinite(sigma) and sigma > 0 else None


def load_shadow_exposure(path: Path, formation_date: str, calendar: list[str] | None = None) -> dict:
    if not path.exists():
        raise RuntimeError(f"缺少连续满仓影子净值：{path}。请提供覆盖形成日 {formation_date} 的 date,nav CSV；禁止以当前名单重构过去或使用旧年末代理。")
    rows = read_csv_rows(path)
    if calendar is not None:
        expected = sorted(d for d in calendar if d <= formation_date)[-21:]
        actual = sorted(r["date"] for r in rows if r["date"] <= formation_date)[-21:]
        if len(expected) != 21 or actual != expected:
            raise ValueError(f"连续影子净值必须完整覆盖形成日 {formation_date} 截止的最后21个市场交易日，缺日不能缩窗或代理")
    try:
        return shadow_exposure(rows, formation_date, target_vol=.15)
    except ValueError as exc:
        raise ValueError(f"连续影子净值未覆盖或无法计算形成日 {formation_date}：{exc}") from exc


def hamilton_int_weights(raw_pct: dict[str, float], target_total_int: int) -> dict[str, int]:
    if any(not math.isfinite(v) or v < 0 for v in raw_pct.values()):
        raise ValueError("目标比例必须为有限非负数")
    if not math.isclose(sum(raw_pct.values()), target_total_int, abs_tol=1e-8):
        raise ValueError("目标比例合计与整数分配总额不符")
    floors = {k: int(math.floor(v)) for k, v in raw_pct.items()}
    diff = target_total_int - sum(floors.values())
    remainders = sorted(raw_pct, key=lambda k: (-(raw_pct[k] - floors[k]), k))
    for k in remainders[:diff]:
        floors[k] += 1
    return floors


def account_order_weights(q_map: dict[str, float], c_target: float) -> tuple[dict, dict]:
    targets = account_targets(q_map, c_target, safe_haven=True)
    return targets, hamilton_int_weights({c: 100 * w for c, w in targets.items()}, 100)


def export_prepared_order(directory: Path, output: Path) -> Path:
    evidence = json.loads((directory / "verification.json").read_text(encoding="utf-8"))
    formation = evidence["formation_date"]
    signal = load_shadow_exposure(directory / "shadow_daily.csv", formation)
    selected = [r for r in read_csv_rows(directory / "selected_factors.csv") if r["formation_date"] == formation]
    q = capped_inverse_vol([(r["ts_code"], float(r["vol_daily"]) if r["vol_daily"] else None) for r in selected])
    targets, rounded = account_order_weights(q, signal["C"])
    rows = read_csv_rows(directory / f"order_planD_{formation}.csv")
    if len(selected) != 20 or len(rows) != 22 or len({r["ts_code"] for r in rows}) != 22:
        raise ValueError("完整数据清单必须包含20只股票与2只ETF")
    for r in rows:
        c = r["ts_code"]
        if not math.isclose(float(r["exact_target_pct"]), targets.get(c, 0) * 100, abs_tol=1e-9) or int(r["xueqiu_int_pct"]) != rounded.get(c, 0):
            raise ValueError("续算清单与完整数据权重不一致，请重新运行 extend_planD_shadow_2026.py")
    destination = output / f"order_planD_{formation}.csv"
    write_csv_atomic(destination, list(rows[0]), rows)
    text = [f"# planD 模拟清单：{formation}", "", f"信号形成日 {formation}；计划执行日 {rows[0]['planned_execution_date']}。",
            "来源为定向补齐数据和真实持仓/现金续算的连续影子账户，未使用旧稀疏行情缓存。",
            f"近20日年化影子波动率 {signal['sigma_ann']:.6%}；目标股票比例 {signal['C']:.6%}；剩余目标等分国债ETF和黄金ETF。",
            "", "|代码|名称|资产|理论比例|模拟整数比例|", "|---|---|---|---:|---:|"]
    text += [f"|{r['ts_code']}|{r['name']}|{r['asset_class']}|{float(r['exact_target_pct']):.6f}%|{r['xueqiu_int_pct']}%|" for r in rows]
    text += ["", "理论目标合计100%；成交费用和成交限制可能使实际现金及持仓偏离目标。此处仅生成本地清单。"]
    (output / f"雪球建仓说明_planD_{formation}.md").write_text("\n".join(text), encoding="utf-8")
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-root", type=Path, default=LIVE_ROOT)
    parser.add_argument("--asof", type=str, default="", help="手动指定信号形成日 YYYYMMDD；留空则自动取最新已收盘月末交易日")
    parser.add_argument("--use-latest-day", action="store_true", help="使用最新已收盘交易日而非最近已收盘月末")
    parser.add_argument("--shadow-nav", type=Path, default=DEFAULT_SHADOW_NAV, help="连续满仓前两层影子日净值CSV（date,nav），必须覆盖形成日")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--rpm", type=float, default=200)
    parser.add_argument("--refresh", action="store_true", help="强制重新拉取元数据与行情")
    parser.add_argument("--offline", action="store_true", help="仅使用 D:/spyder/data/csi300_live 已缓存数据计算（不发网络请求）")
    args = parser.parse_args()

    if args.offline and args.shadow_nav.resolve() == DEFAULT_SHADOW_NAV.resolve() and not args.refresh and not args.use_latest_day:
        prepared = args.shadow_nav.parent
        if (prepared / "verification.json").exists():
            formation = json.loads((prepared / "verification.json").read_text(encoding="utf-8"))["formation_date"]
            if not args.asof or args.asof == formation:
                print("完整数据连续账户清单已核验并导出：", export_prepared_order(prepared, OUT_DIR))
                return

    live_root = args.live_root.resolve()
    live_root.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    token = ""
    if not args.offline:
        token = os.environ.get("TUSHARE_TOKEN", "").strip() or getpass("Tushare Token（隐藏输入）：").strip()
        if not token:
            raise ValueError("Token 为空")
    limiter = WindowRateLimiter(args.rpm)

    today_cap = (date.today() + timedelta(days=5)).strftime("%Y%m%d")
    print("[1/5] 探测真实最新已收盘交易日与交易日历...", flush=True)
    if args.offline:
        idx_rows = read_csv_rows(live_root / "meta/csi300_recent.csv")
        latest_closed = max(r["trade_date"] for r in idx_rows)
        cal_rows = read_csv_rows(live_root / "meta/trade_cal.csv")
        calendar = sorted(r["cal_date"] for r in cal_rows if r.get("is_open") == "1" and r["cal_date"] <= latest_closed)
        cal_idx = {d: i for i, d in enumerate(calendar)}
        if args.asof:
            formation_date = args.asof
        elif args.use_latest_day:
            formation_date = latest_closed
        else:
            full_open = sorted(r["cal_date"] for r in cal_rows if r.get("is_open") == "1")
            month_ends = [d for d, nxt in zip(full_open, full_open[1:]) if d <= latest_closed and d[:6] != nxt[:6]]
            if not month_ends:
                raise RuntimeError("离线日历不足以确认月末形成日，请提供完整交易日历或明确使用 --asof 首次模拟特别日")
            formation_date = month_ends[-1]
    else:
        idx_rows = fetch_or_load(
            live_root / "meta/csi300_recent.csv",
            "index_daily",
            {"ts_code": "000300.SH", "start_date": (date.today() - timedelta(days=60)).strftime("%Y%m%d"), "end_date": today_cap},
            ["ts_code", "trade_date", "open", "close"],
            token,
            limiter,
            refresh=True,
        )
        if not idx_rows:
            idx_rows = fetch_or_load(
                live_root / "meta/csi300_recent.csv",
                "index_daily",
                {"ts_code": "000300.SH", "start_date": "20240101", "end_date": "20271231"},
                ["ts_code", "trade_date", "open", "close"],
                token,
                limiter,
                refresh=True,
            )
        latest_closed = max(r["trade_date"] for r in idx_rows)
        cal_rows = fetch_or_load(
            live_root / "meta/trade_cal.csv",
            "trade_cal",
            {"exchange": "SSE", "start_date": "20220101", "end_date": latest_closed, "is_open": "1"},
            ["exchange", "cal_date", "is_open"],
            token,
            limiter,
            refresh=True,
        )
        calendar = sorted(r["cal_date"] for r in cal_rows if r.get("is_open") == "1" and r["cal_date"] <= latest_closed)
        cal_idx = {d: i for i, d in enumerate(calendar)}

        if args.asof:
            if args.asof not in cal_idx:
                raise ValueError(f"指定的 --asof {args.asof} 不是有效已收盘交易日（最新已收盘日 {latest_closed}）")
            formation_date = args.asof
        elif args.use_latest_day:
            formation_date = latest_closed
        else:
            next_cal = request_rows(
                "trade_cal",
                token,
                {"exchange": "SSE", "start_date": latest_closed, "end_date": f"{int(latest_closed[:4])+1}0131", "is_open": "1"},
                ["cal_date", "is_open"],
                limiter,
            )
            future_open = sorted(r["cal_date"] for r in next_cal if r.get("is_open") == "1" and r["cal_date"] > latest_closed)
            is_month_end = bool(future_open and future_open[0][:6] != latest_closed[:6])
            if is_month_end:
                formation_date = latest_closed
            else:
                prev_month_days = [d for d in calendar if d[:6] < latest_closed[:6]]
                formation_date = prev_month_days[-1]

    if formation_date not in cal_idx:
        raise ValueError(f"形成日 {formation_date} 不是缓存中有效已收盘交易日")
    if cal_idx[formation_date] < 126:
        raise ValueError("交易日历不足127日，无法计算126-21动量")
    full_open = sorted(r["cal_date"] for r in cal_rows if r.get("is_open") == "1")
    following = [d for d in full_open if d > formation_date]
    confirmed_month_end = bool(following and following[0][:6] != formation_date[:6]) or (
        not args.offline and not args.asof and not args.use_latest_day and formation_date == latest_closed
    )
    signal_label = "月末正式重算" if confirmed_month_end else "首次模拟建仓特别日（非月末正式重算）"
    vol_info = load_shadow_exposure(args.shadow_nav, formation_date, calendar=calendar)
    print(f"    信号性质：{signal_label}；影子净值：{args.shadow_nav}", flush=True)

    print(f"    Tushare 真实最新已收盘日：{latest_closed}；本次建仓信号形成日：{formation_date}", flush=True)

    print("[2/5] 获取最新沪深300成分股名单与股票简称...", flush=True)
    w_start = calendar[max(0, cal_idx[formation_date] - 40)]
    weight_rows = fetch_or_load(
        live_root / f"meta/csi300_weights_{formation_date}.csv",
        "index_weight",
        {"index_code": "399300.SZ", "start_date": w_start, "end_date": formation_date},
        ["index_code", "con_code", "trade_date", "weight"],
        token,
        limiter,
        refresh=args.refresh,
        offline=args.offline,
    )
    if not weight_rows:
        raise RuntimeError(f"未能获取到 {w_start}~{formation_date} 的沪深300成分股名单")
    latest_w_date = max(r["trade_date"] for r in weight_rows)
    codes = sorted({r["con_code"] for r in weight_rows if r["trade_date"] == latest_w_date})
    print(f"    成分股快照日：{latest_w_date}，成分股数：{len(codes)}", flush=True)

    basic_rows = fetch_or_load(
        live_root / "meta/stock_basic.csv",
        "stock_basic",
        {"list_status": "L"},
        ["ts_code", "name", "industry"],
        token,
        limiter,
        refresh=args.refresh,
        offline=args.offline,
    )
    name_map = {r["ts_code"]: r["name"] for r in basic_rows}
    ind_map = {r["ts_code"]: r.get("industry", "") for r in basic_rows}

    f_idx = cal_idx[formation_date]
    d21 = calendar[f_idx - 21]
    d126 = calendar[f_idx - 126]
    vol60_days = calendar[f_idx - 60 : f_idx + 1]
    needed_price_days = sorted(set(vol60_days + [d126]))
    print(f"[3/5] 批量拉取 {len(needed_price_days)} 个关键交易日的行情、复权因子与市值...", flush=True)

    db_rows = fetch_or_load(
        live_root / f"daily_basic/{formation_date}.csv",
        "daily_basic",
        {"trade_date": formation_date},
        ["ts_code", "trade_date", "total_mv", "close"],
        token,
        limiter,
        refresh=args.refresh,
        offline=args.offline,
    )
    mktcap_yuan: dict[str, float] = {}
    raw_close_asof: dict[str, float] = {}
    for r in db_rows:
        if r["ts_code"] in set(codes) and r.get("total_mv"):
            mktcap_yuan[r["ts_code"]] = float(r["total_mv"]) * 10000.0
            if r.get("close"):
                raw_close_asof[r["ts_code"]] = float(r["close"])

    adj_close_by_code: dict[str, dict[str, float]] = defaultdict(dict)
    code_set = set(codes)
    for d in needed_price_days:
        dp = live_root / f"daily_by_date/{d}.csv"
        ap = live_root / f"adj_by_date/{d}.csv"
        if args.offline and (not dp.exists() or not ap.exists()):
            continue
        d_rows = fetch_or_load(
            dp,
            "daily",
            {"trade_date": d},
            ["ts_code", "trade_date", "close", "vol"],
            token,
            limiter,
            refresh=args.refresh,
            offline=args.offline,
        )
        a_rows = fetch_or_load(
            ap,
            "adj_factor",
            {"trade_date": d},
            ["ts_code", "trade_date", "adj_factor"],
            token,
            limiter,
            refresh=args.refresh,
            offline=args.offline,
        )
        af = {r["ts_code"]: float(r["adj_factor"]) for r in a_rows if r["ts_code"] in code_set and r.get("adj_factor")}
        for r in d_rows:
            c = r["ts_code"]
            if c in code_set and c in af and r.get("close") and r.get("vol") and float(r["vol"]) > 0:
                adj_close_by_code[c][d] = float(r["close"]) * af[c]

    fin_start = f"{int(formation_date[:4]) - 2}0101"
    fin_end = formation_date
    fin_file_map: dict[tuple[str, str], Path] = {}
    fin_jobs = []
    for c in codes:
        for api in ("income", "balancesheet", "cashflow"):
            p = live_root / f"financial/{api}/{c}/{fin_start}_{fin_end}.csv"
            existing = sorted((live_root / f"financial/{api}/{c}").glob(f"{fin_start}_*.csv")) if (live_root / f"financial/{api}/{c}").exists() else []
            if p.exists() and not args.refresh:
                fin_file_map[(api, c)] = p
            elif existing and not args.refresh:
                fin_file_map[(api, c)] = existing[-1]
            else:
                if args.offline:
                    raise RuntimeError(f"离线模式缺少财报缓存：{p}；未发起网络请求")
                fin_file_map[(api, c)] = p
                fin_jobs.append((p, api, c))
    print(f"[4/5] 并发拉取成分股近 2 年财报（待请求 {len(fin_jobs)} 项，200rpm 限速，约 {len(fin_jobs)/200:.1f} 分钟）...", flush=True)

    def run_fin_job(item):
        p, api, c = item
        rows = request_rows(
            api,
            token,
            {"ts_code": c, "start_date": fin_start, "end_date": fin_end},
            SPECS[api]["fields"],
            limiter,
        )
        write_csv_atomic(p, SPECS[api]["fields"], rows)

    if fin_jobs:
        done = 0
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = [ex.submit(run_fin_job, j) for j in fin_jobs]
            for fut in as_completed(futs):
                fut.result()
                done += 1
                if done % 50 == 0 or done == len(fin_jobs):
                    print(f"    财报进度：{done}/{len(fin_jobs)}", flush=True)

    print("[5/5] 严格按 PIT 口径计算三层信号并生成雪球建仓表...", flush=True)
    enriched: list[dict[str, Any]] = []
    for c in codes:
        mc = mktcap_yuan.get(c)
        if not mc or mc <= 0:
            continue
        tables = {}
        for api in ("income", "balancesheet", "cashflow"):
            p = fin_file_map[(api, c)]
            tables[api] = read_csv_rows(p) if p.exists() else []

        idx_inc_attr = index_statement_rows(tables["income"], "n_income_attr_p", calendar, source_file=f"inc/{c}")
        idx_inc_all = index_statement_rows(tables["income"], "n_income", calendar, source_file=f"inc/{c}")
        idx_cfo = index_statement_rows(tables["cashflow"], "n_cashflow_act", calendar, source_file=f"cf/{c}")
        idx_ta = index_statement_rows(tables["balancesheet"], "total_assets", calendar, source_file=f"bs/{c}")

        def sel(idx_map, period):
            s = select_period_field(idx_map, period, formation_date)
            if s.status != "ok" or s.value_yuan is None:
                raise ValueError()
            assert s.available_date <= formation_date
            return float(s.value_yuan)

        def ttm(idx_map, period):
            v = sel(idx_map, period)
            return v if period.endswith("1231") else v + sel(idx_map, previous_annual_period(period)) - sel(idx_map, previous_year_period(period))

        try:
            q_inc = find_latest_available_period(idx_inc_attr, formation_date)
            q_cf = find_latest_available_period(idx_cfo, formation_date)
            if not q_inc or not q_cf:
                continue
            ep_raw = ttm(idx_inc_attr, q_inc) / mc
            cfo_ttm = ttm(idx_cfo, q_cf)
            ni_ttm = ttm(idx_inc_all, q_cf)
            qp = previous_year_period(q_cf)
            a0 = sel(idx_ta, q_cf)
            a1 = sel(idx_ta, qp)
            if a0 <= 0 or a1 <= 0:
                continue
            neg_acc = -(ni_ttm - cfo_ttm) / (0.5 * (a0 + a1))

            ct_cand = []
            for r in tables["cashflow"]:
                if r.get("end_date") != q_cf or r.get("report_type") != "1":
                    continue
                disc, avail = compute_disclosure_and_available_date(r, calendar)
                if avail and avail <= formation_date:
                    ct_cand.append((disc, r.get("comp_type", "").strip()))
            if not ct_cand:
                continue
            ld = max(d for d, _ in ct_cand)
            cts = {ct for d, ct in ct_cand if d == ld and ct}
            if len(cts) != 1:
                continue
            ct = next(iter(cts))

            pm1 = adj_close_by_code[c].get(d21)
            pm0 = adj_close_by_code[c].get(d126)
            mom = (pm1 / pm0 - 1.0) if (pm1 and pm0 and pm0 > 0) else None
            c_vol60 = realized_vol_60(adj_close_by_code[c], vol60_days)
            if math.isfinite(ep_raw) and math.isfinite(neg_acc) and mom is not None:
                enriched.append(
                    {
                        "ts_code": c,
                        "name": name_map.get(c, ""),
                        "industry": ind_map.get(c, ""),
                        "ep_raw": ep_raw,
                        "neg_accrual_raw": neg_acc,
                        "comp_type": ct,
                        "mom": mom,
                        "vol_daily_60": c_vol60,
                        "q_period": q_cf,
                        "close_asof": raw_close_asof.get(c),
                    }
                )
        except ValueError:
            continue

    if len(enriched) < 20:
        raise RuntimeError(f"有效股票不足 20 只（仅 {len(enriched)} 只）")

    ep_sc = _rank(enriched, "ep_raw")
    acc_sc: dict[str, float] = {}
    by_ct: dict[str, list[dict]] = defaultdict(list)
    for r in enriched:
        by_ct[r["comp_type"]].append(r)
    for grp in by_ct.values():
        acc_sc.update(_rank(grp, "neg_accrual_raw"))
    mom_sc_all = _rank(enriched, "mom")

    for r in enriched:
        c = r["ts_code"]
        r["ep_score"] = ep_sc[c]
        r["acc_score"] = acc_sc[c]
        r["mom_score"] = mom_sc_all[c]
        r["l1_score"] = 0.40 * ep_sc[c] + 0.40 * acc_sc[c] + 0.20 * mom_sc_all[c]

    enriched.sort(key=lambda r: (-r["l1_score"], r["ts_code"]))
    top20 = enriched[:20]

    q_map = inv_vol_weights([(r["ts_code"], r["vol_daily_60"]) for r in top20], cap=0.10)
    l2_mode = "inv_vol_60d_cap10" if all(r["vol_daily_60"] is not None for r in top20) else "equal_weight_fallback"

    c_target = vol_info["C"]
    sigma_ann = vol_info["sigma_ann"]
    targets, int_pct = account_order_weights(q_map, c_target)
    raw_pct = {c: w * 100 for c, w in targets.items()}
    c_int = sum(int_pct[r["ts_code"]] for r in top20)
    cash_int = 100 - sum(int_pct.values())
    cash_exact = max(0., 100 - sum(raw_pct.values()))

    order_rows = []
    for idx_rank, r in enumerate(top20, 1):
        c = r["ts_code"]
        order_rows.append(
            {
                "rank": idx_rank,
                "ts_code": c,
                "name": r["name"],
                "industry": r["industry"],
                "close_asof": r["close_asof"],
                "ep_raw": round(r["ep_raw"], 6),
                "implied_pe": round(1.0 / r["ep_raw"], 2) if r["ep_raw"] > 0 else None,
                "neg_accrual": round(r["neg_accrual_raw"], 6),
                "l1_score": round(r["l1_score"], 4),
                "mom_126_21": round(r["mom"], 4) if r["mom"] is not None else None,
                "layer2_q_pct": round(q_map[c] * 100.0, 2),
                "exact_target_pct": round(raw_pct[c], 2),
                "xueqiu_int_pct": int_pct[c],
            }
        )

    for code, name in (("511010.SH", "国债ETF"), ("518880.SH", "黄金ETF")):
        order_rows.append({
            "rank": len(order_rows) + 1, "ts_code": code, "name": name, "industry": "避险ETF",
            "close_asof": None, "ep_raw": None, "implied_pe": None, "neg_accrual": None,
            "l1_score": None, "mom_126_21": None, "layer2_q_pct": None,
            "exact_target_pct": round(raw_pct.get(code, 0.), 4), "xueqiu_int_pct": int_pct.get(code, 0),
        })

    csv_out = OUT_DIR / f"order_planD_{formation_date}.csv"
    with csv_out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(order_rows[0].keys()))
        w.writeheader()
        w.writerows(order_rows)

    md_lines = [
        f"# 雪球「沪深组合」建仓清单（信号形成日：{formation_date}）",
        "",
        f"- **数据范围**：沪深 300 成分股（快照日 `{latest_w_date}`，有效 `{len(enriched)}/{len(codes)}` 只）",
        f"- **第一层**：`40% EP + 40% 低应计利润质量（Accruals） + 20% 中期动量（126-21）` 选前 20 只",
        f"- **第二层**：60 日逆波动率配权（模式：`{l2_mode}`，单股内部上限 `10%`）",
        f"- **信号性质**：{signal_label}；后续纯月频调仓\n- **第三层**：连续满仓影子近 20 日年化实现波动率 `{sigma_ann:.2%}` → 目标股票总仓位 **`{c_target:.2%}`**（雪球股票整数合计 **`{c_int}%`**）；余量等分国债ETF与黄金ETF，真实现金 **`{cash_int}%`**",
        "",
        "| 序号 | 股票代码 | 股票简称 | 行业 | 理论权重 | **雪球填写份额** | EP (隐含PE) | 126-21动量 |",
        "|---:|---|---|---|---:|---:|---:|---:|",
    ]
    for r in order_rows:
        pe_txt = f"{r['implied_pe']:.1f}x" if r["implied_pe"] else "-"
        mom_txt = f"{r['mom_126_21']:+.1%}" if r["mom_126_21"] is not None else "N/A"
        md_lines.append(
            f"| {r['rank']} | `{r['ts_code']}` | {r['name']} | {r['industry']} | {r['exact_target_pct']:.2f}% | **{r['xueqiu_int_pct']}%** | {(format(r['ep_raw'], '.3f') if r['ep_raw'] is not None else '—')} ({pe_txt}) | {mom_txt} |"
        )
    md_lines += [
        f"| — | **现金留存** | — | — | {cash_exact:.2f}% | **{cash_int}%** | — | — |",
        "",
        "## 可直接复制进雪球「调仓思路」的说明",
        "",
        f"> 本期建仓基于 {formation_date} 收盘后公开可得数据（无未来函数）：在沪深300成分股内，第一层按「40% EP盈利收益率 + 40% 低应计利润质量 + 20% 126-21日中期动量」筛选前20只标的；第二层按60日实现波动率倒数配权（单股内部上限10%）控制个股风险；第三层监测连续满仓影子近20日年化实现波动率（当前{sigma_ann:.1%}），按15%目标波动率缩放设定理论总股票仓位{c_target:.2%}（整数{c_int}%），余量等分国债ETF与黄金ETF，真实现金{cash_int}%。本期信号性质为{signal_label}。后续严格按月频同步调仓。",
    ]
    md_out = OUT_DIR / f"雪球建仓说明_planD_{formation_date}.md"
    md_out.write_text("\n".join(md_lines), encoding="utf-8")

    print("\n" + "=" * 78)
    print(f"雪球沪深组合建仓清单（信号日 {formation_date} | 20日年化波动 {sigma_ann:.2%} | 总仓位 {c_int}% | 现金 {cash_int}%）")
    print("=" * 78)
    print(f"{'序号':>2}  {'代码':<10} {'名称':<8} {'理论权重':>8} {'雪球填写':>8} {'隐含PE':>7} {'126-21动量':>9}")
    for r in order_rows:
        pe_txt = f"{r['implied_pe']:.1f}x" if r["implied_pe"] else "-"
        mom_txt = f"{r['mom_126_21']:+.1%}" if r["mom_126_21"] is not None else "N/A"
        print(f"{r['rank']:>2}  {r['ts_code']:<10} {r['name']:<8} {r['exact_target_pct']:>7.2f}% {r['xueqiu_int_pct']:>7d}% {pe_txt:>7} {mom_txt:>9}")
    print(f"    {'现金留存':<19} {cash_exact:>7.2f}% {cash_int:>7d}%")
    print("=" * 78)
    print("已保存：", csv_out)
    print("已保存：", md_out)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        raise SystemExit(f"执行停止：{exc}")

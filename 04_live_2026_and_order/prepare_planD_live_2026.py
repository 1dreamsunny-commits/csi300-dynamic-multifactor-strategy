"""2026 年增量行情、估值与财报定向下载及本地缓存校验脚本。"""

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
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from getpass import getpass
from pathlib import Path

from download_t02_data import SPECS, request_rows
from extend_csi300_history import WindowRateLimiter, safe_write

PROJECT = Path(__file__).resolve().parents[1]
OUTPUT = PROJECT / "data_live/planD_2026"
BASE = Path("D:/spyder/data/csi300")
LIVE = Path("D:/spyder/data/csi300_live")
END = "20261130"
FIELDS = {
    "trade_cal": ["exchange", "cal_date", "is_open"],
    "index_weight": ["index_code", "con_code", "trade_date", "weight"],
    "daily": ["ts_code", "trade_date", "open", "high", "low", "close", "pre_close", "vol", "amount"],
    "adj_factor": ["ts_code", "trade_date", "adj_factor"],
    "daily_basic": ["ts_code", "trade_date", "total_mv", "close"],
    **{k: v["fields"] for k, v in SPECS.items()},
}


def read_rows(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def checked_output(path):
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(OUTPUT.resolve()):
        raise ValueError("输出必须位于工作区 data_live/planD_2026 内")
    return resolved


def make_job(api, code, start, end):
    financial = api in ("income", "balancesheet", "cashflow")
    trading = api in ("stk_limit", "suspend_d")
    params = dict(start_date=start, end_date=end)
    if api == "trade_cal":
        params.update(exchange="SSE")
        relative = "meta/trade_cal.csv"
    elif api == "index_weight":
        params.update(index_code="399300.SZ")
        relative = f"weights/{end[:6]}.csv"
    elif api == "daily_basic":
        params = {"trade_date": end}
        relative = f"daily_basic/{end}.csv"
    else:
        params.update(ts_code=code)
        relative = f"{'financial/' if financial else ('trading/' if trading else '')}{api}/{code}/{start}_{end}.csv"
    return dict(api=api, code=code, start=start, end=end, params=params,
                fields=FIELDS[api], date_field="ann_date" if financial else ("cal_date" if api == "trade_cal" else "trade_date"),
                relative=relative)


def valid_date(value):
    if not re.fullmatch(r"\d{8}", value):
        raise ValueError("Dates must use YYYYMMDD")
    datetime.strptime(value, "%Y%m%d")
    return value


def validate_rows(job, rows):
    if not rows and job["api"] == "suspend_d":
        return rows
    if not rows:
        raise ValueError("Empty response: cannot certify required data")
    if len(rows) >= SPECS.get(job["api"], {}).get("limit", 5000 if job["api"] == "index_weight" else 6000):
        raise ValueError("Response may be truncated; split range before retry")
    seen = set()
    for row in rows:
        if any(k not in row for k in job["fields"]):
            raise ValueError("Missing required columns")
        day = valid_date(str(row[job["date_field"]]))
        if not job["start"] <= day <= job["end"]:
            raise ValueError("Returned date outside requested range")
        code = str(row.get("ts_code") or row.get("con_code") or "")
        if job["code"] and code != job["code"]:
            raise ValueError("Code mismatch")
        if job["api"] != "trade_cal" and not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code):
            raise ValueError("Invalid exchange-qualified code")
        if job["api"] == "index_weight" and row["index_code"] != "399300.SZ":
            raise ValueError("Index code mismatch")
        if job["api"] == "trade_cal" and row["exchange"] != "SSE":
            raise ValueError("Calendar exchange mismatch")
        if job["api"] in ("daily", "adj_factor", "daily_basic", "trade_cal", "stk_limit"):
            key = (code, day)
            if key in seen:
                raise ValueError("Duplicate code/date")
            seen.add(key)
    return rows


def candidates(job, root, sources):
    yield root / job["relative"]
    for source in sources:
        source = Path(source)
        if job["api"] == "trade_cal":
            yield source / "meta/trade_cal.csv"
        elif job["api"] == "index_weight":
            yield source / job["relative"]
            yield source / f"meta/csi300_weights_{job['end']}.csv"
        elif job["api"] == "daily_basic":
            yield source / job["relative"]
        else:
            prefix = "financial" if job["api"] in ("income", "balancesheet", "cashflow") else ("trading" if job["api"] in ("stk_limit", "suspend_d") else "")
            folder = source / prefix / job["api"] / job["code"]
            for path in sorted(folder.glob("*.csv")):
                match = re.fullmatch(r"(\d{8})_(\d{8})", path.stem)
                if match and match[1] <= job["start"] and match[2] >= job["end"]:
                    yield path


def resolve(job, root, sources):
    for path in candidates(job, root, sources):
        if not path.exists():
            continue
        try:
            with path.open(encoding="utf-8-sig", newline="") as handle:
                header = csv.DictReader(handle).fieldnames or []
            if any(field not in header for field in job["fields"]):
                continue
            rows = read_rows(path)
            rows = [r for r in rows if job["start"] <= str(r.get(job["date_field"], "")) <= job["end"]]
            validate_rows(job, rows)
            if job["api"] == "trade_cal" and not any(r["is_open"] == "1" and r["cal_date"] > END for r in rows):
                continue
            return path, rows
        except (ValueError, KeyError, OSError, TypeError):
            continue
    return None, []


def carry_codes(trades):
    deltas = {}
    for row in trades:
        if row["date"] <= "20251231":
            code = row["ts_code"]
            if not re.fullmatch(r"\d{6}\.(SH|SZ)", code):
                raise ValueError("Invalid checkpoint stock code")
            delta = float(row["adjusted_units_delta"])
            if not math.isfinite(delta):
                raise ValueError("Invalid checkpoint units")
            deltas.setdefault(code, []).append(delta)
    return sorted(c for c, values in deltas.items() if abs(math.fsum(values)) > 1e-12)


def build_plan(root, sources):
    audit = dict(status="blocked_metadata", end=END, shadow_written=False, credentials_present=False,
                 missing=[], requests=[], reused=[], formation_dates=[], universe_codes=[],
                 continuation="Restore the actual 20251231 shadow NAV, adjusted units, cash and marking state from historical shadow_trades/daily ledger; then replay 2026 monthly open transitions. Do not restart at NAV=1 or backfill current-stock weights.",
                 validation="schema, code, requested date range, duplicates and response-limit guards; PIT selection and missing/suspended quotes require continuation-stage validation")
    def add(job):
        path, rows = resolve(job, root, sources)
        if path:
            audit["reused"].append(dict(relative=job["relative"], source=str(path), rows=len(rows), params=job["params"]))
        else:
            audit["missing"].append(job)
        return rows
    cal = add(make_job("trade_cal", "", "20250101", "20261231"))
    if not cal:
        audit["requests"] = audit["missing"][:]
        return audit
    days = sorted(r["cal_date"] for r in cal if r["is_open"] == "1")
    formations = [d for d, nxt in zip(days, days[1:]) if "20251201" <= d <= END and d[:6] != nxt[:6]]
    if len(formations) != 12 or formations[0] != "20251231" or formations[-1] != END:
        raise ValueError("Calendar does not certify all 12 required month-end formation dates")
    audit["formation_dates"] = formations
    checkpoint = PROJECT / "data_audit/planD_unified_20261203"
    carried = carry_codes(read_rows(checkpoint / "shadow_trades.csv")) if (checkpoint / "shadow_trades.csv").exists() else []
    audit["carried_codes_20251231"] = carried
    audit["checkpoint_present"] = all((checkpoint / name).exists() for name in ("shadow_trades.csv", "shadow_daily.csv"))
    audit["deferred"] = ["Full price/adjustment/financial/trading requests require all monthly membership snapshots first", "Downloaded stk_limit/suspend_d coverage, mark continuity and PIT sufficiency must be audited by the continuation runner before shadow acceptance"]
    audit["trading_inputs"] = dict(
        status="pending_membership" if len(formations) else "pending_calendar",
        start="20260101", end=END, required_apis=["stk_limit", "suspend_d"],
        fields={api: FIELDS[api] for api in ("stk_limit", "suspend_d")},
        suspend_empty_policy="Header-only file after a successful query means no suspension events returned; missing file is unknown coverage. Neither proves tradability; execution also requires valid quote and price-limit checks.")
    codes = set(carried)
    complete = True
    for fd in formations:
        rows = add(make_job("index_weight", "", fd[:6] + "01", fd))
        if not rows:
            complete = False
            continue
        snap = max(r["trade_date"] for r in rows)
        members = {r["con_code"] for r in rows if r["trade_date"] == snap}
        if len(members) != 300:
            raise ValueError(f"{fd}: latest CSI300 snapshot has {len(members)} codes, expected 300")
        codes.update(members)
        add(make_job("daily_basic", "", fd, fd))
    audit["universe_codes"] = sorted(codes)
    if complete:
        for code in sorted(codes):
            for api in ("daily", "adj_factor"):
                for start, end in (("20250601", "20251231"), ("20260101", END)):
                    add(make_job(api, code, start, end))
            for api in ("income", "balancesheet", "cashflow"):
                for start, end in (("20240101", "20251231"), ("20260101", END)):
                    add(make_job(api, code, start, end))
            for api in ("stk_limit", "suspend_d"):
                add(make_job(api, code, "20260101", END))
        trading_missing = [j for j in audit["missing"] if j["api"] in ("stk_limit", "suspend_d")]
        audit["trading_inputs"].update(status="download_required" if trading_missing else "downloaded_or_reused_execution_audit_required",
                                        missing_requests=len(trading_missing), codes=len(codes))
        audit["status"] = "download_required" if audit["missing"] else "inputs_ready_shadow_continuation_required"
    audit["requests"] = audit["missing"][:]
    audit["historical_shadow"] = {
        name: str(PROJECT / "data_audit/planD_unified_20261203" / name)
        for name in ("shadow_daily.csv", "shadow_trades.csv", "stock_targets.csv")
    }
    return audit


def environment_token():
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if token:
        return token
    if os.name == "nt":
        import winreg
        for hive, key in ((winreg.HKEY_CURRENT_USER, r"Environment"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    token = str(winreg.QueryValueEx(handle, "TUSHARE_TOKEN")[0]).strip()
                    if token:
                        return token
            except OSError:
                pass
    return ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan-only", action="store_true", help="默认：只读缓存并写JSON审计，不请求")
    mode.add_argument("--download", action="store_true", help="执行缺失请求，已有校验通过文件不重下")
    parser.add_argument("--prompt-token", action="store_true", help="仅download模式缺环境变量时在本机隐藏输入")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--rpm", type=float, default=200)
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 6 or not 1 <= args.rpm <= 200:
        parser.error("workers须为1..6，rpm须为1..200")
    root = checked_output(OUTPUT)
    root.mkdir(parents=True, exist_ok=True)
    token = environment_token()
    if args.download and not token and args.prompt_token:
        token = getpass("Tushare Token（本机隐藏输入，不保存）：").strip()
    limiter = WindowRateLimiter(args.rpm)
    errors = []
    for _ in range(4):
        audit = build_plan(root, [LIVE, BASE])
        audit["credentials_present"] = bool(token)
        audit["mode"] = "download" if args.download else "plan-only"
        audit["errors"] = errors
        audit["shared_rpm"] = args.rpm
        audit["workers"] = args.workers
        if not args.download or not token or not audit["missing"] or errors:
            break
        def fetch(job):
            path = checked_output(root / job["relative"])
            if path.exists():
                raise ValueError("Existing invalid cache retained; inspect and remove this workspace file before retry")
            rows = request_rows(job["api"], token, job["params"], job["fields"], limiter)
            validate_rows(job, rows)
            safe_write(path, job["fields"], rows)
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(fetch, job): job for job in audit["missing"]}
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as exc:
                    errors.append(dict(relative=futures[future]["relative"], error_type=type(exc).__name__,
                                       message="Request/validation failed; raw text withheld, resume after checking API permissions and cache"))
        if errors:
            continue
    if args.download and not token:
        audit["status"] = "blocked_missing_credentials"
    elif errors:
        audit["status"] = "blocked_download_errors"
    audit["errors"] = errors
    path = root / "download_audit.json"
    path.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"模式={audit['mode']}；凭据存在={bool(token)}；状态={audit['status']}；缺失请求={len(audit['missing'])}；缓存引用={len(audit['reused'])}；失败={len(errors)}")
    print(f"审计：{path}")
    print("本入口不输出shadow；须恢复20251231实际持仓、现金与净值，验证后逐日续算。")
    return 2 if args.download and (not token or errors or audit["missing"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())

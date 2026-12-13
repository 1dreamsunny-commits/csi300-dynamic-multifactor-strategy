"""沪深300补充行情、停牌、涨跌停与财报版本下载脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import argparse
import csv
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from getpass import getpass
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path('D:/spyder/data/csi300')
FIN_COMMON = ['ts_code', 'ann_date', 'f_ann_date', 'end_date', 'report_type',
              'comp_type', 'update_flag']
SPECS = {
    'income': {'folder': 'financial/income', 'limit': 5000, 'date': 'ann_date',
               'fields': FIN_COMMON + ['n_income_attr_p', 'n_income', 'total_revenue', 'revenue']},
    'balancesheet': {'folder': 'financial/balancesheet', 'limit': 5000, 'date': 'ann_date',
                     'fields': FIN_COMMON + ['total_assets', 'total_liab',
                                            'total_hldr_eqy_exc_min_int']},
    'cashflow': {'folder': 'financial/cashflow', 'limit': 5000, 'date': 'ann_date',
                 'fields': FIN_COMMON + ['n_cashflow_act', 'net_profit']},
    'stk_limit': {'folder': 'trading/stk_limit', 'limit': 5800, 'date': 'trade_date',
                  'fields': ['ts_code', 'trade_date', 'pre_close', 'up_limit', 'down_limit']},
    'suspend_d': {'folder': 'trading/suspend_d', 'limit': 5000, 'date': 'trade_date',
                  'fields': ['ts_code', 'trade_date', 'suspend_timing', 'suspend_type']},
}


@dataclass(frozen=True)
class Job:
    api: str
    code: str
    start: str
    end: str


class RateLimiter:
    def __init__(self, rpm, clock=time.monotonic, sleeper=time.sleep):
        if rpm <= 0:
            raise ValueError('rpm must be positive')
        self.interval = 60.0 / rpm
        self.clock, self.sleeper = clock, sleeper
        self.lock = threading.Lock()
        self.next_start = 0.0

    def wait(self):
        with self.lock:
            delay = max(0.0, self.next_start - self.clock())
            if delay:
                self.sleeper(delay)
            self.next_start = self.clock() + self.interval


class AccessError(RuntimeError):
    pass


def request_rows(api, token, params, fields, limiter):
    payload = json.dumps(dict(api_name=api, token=token, params=params,
                              fields=','.join(fields))).encode()
    for attempt in range(4):
        limiter.wait()
        request = Request('https://api.tushare.pro', data=payload,
                          headers={'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=45) as response:
                result = json.load(response)
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504):
                raise RuntimeError(f'{api}: HTTP {exc.code}') from None
            if attempt == 3:
                raise RuntimeError(f'{api}: HTTP {exc.code}, retries exhausted') from None
            time.sleep(min(30, 2 ** (attempt + 1)))
            continue
        except (URLError, TimeoutError, OSError, HTTPException, json.JSONDecodeError):
            if attempt == 3:
                raise RuntimeError(f'{api}: network/response error, retries exhausted') from None
            time.sleep(2 ** (attempt + 1))
            continue
        if result.get('code') != 0:
            message = str(result.get('msg', ''))
            if any(word in message for word in ['每分钟', '频次', '频率', 'rate limit']):
                if attempt < 3:
                    time.sleep(60)
                    continue
                raise RuntimeError(f'{api}: rate limited after retries')
            raise AccessError(f'{api}: access/parameter error (code {result.get("code")}); '
                              'raw message withheld to protect credentials')
        data = result.get('data') or {}
        names = data.get('fields') or []
        if any(field not in names for field in fields):
            raise ValueError(f'{api}: response missing requested fields')
        positions = [names.index(field) for field in fields]
        return [dict(zip(fields, [values[i] for i in positions]))
                for values in data.get('items', [])]
    raise RuntimeError(f'{api}: no response')


def fetch_complete(api, token, code, start, end, fields, limiter, limit=None):
    limit = limit or SPECS[api]['limit']
    params = dict(ts_code=code, start_date=start, end_date=end)
    rows = request_rows(api, token, params, fields, limiter)
    if len(rows) < limit:
        return rows
    left, right = date.fromisoformat(start), date.fromisoformat(end)
    if left == right:
        raise ValueError(f'{api} {code}: response limit reached on one date; not cached')
    middle = left + (right - left) // 2
    return (fetch_complete(api, token, code, start, middle.strftime('%Y%m%d'),
                           fields, limiter, limit)
            + fetch_complete(api, token, code, (middle + timedelta(days=1)).strftime('%Y%m%d'),
                             end, fields, limiter, limit))


def download_job(job, root, token, limiter):
    spec = SPECS[job.api]
    fields = spec['fields']
    path = root / spec['folder'] / job.code / f'{job.start}_{job.end}.csv'
    metadata = path.with_suffix('.json')
    identity = dict(api=job.api, code=job.code, start=job.start, end=job.end, fields=fields)
    if path.exists() or metadata.exists():
        try:
            saved = json.loads(metadata.read_text(encoding='utf-8'))
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        except (OSError, ValueError):
            raise ValueError(f'{job.api} {job.code}: incomplete cache; original retained') from None
        if saved.get('request') != identity or saved.get('sha256') != checksum:
            raise ValueError(f'{job.api} {job.code}: cache mismatch; original retained')
        return dict(api=job.api, code=job.code, status='cached', rows=saved['rows'],
                    path=path.relative_to(root).as_posix())
    rows = fetch_complete(job.api, token, job.code, job.start, job.end, fields, limiter)
    if not rows and job.api in ('income', 'balancesheet', 'cashflow'):
        raise ValueError(f'{job.api} {job.code}: empty financial response; not certified/cached')
    for row in rows:
        day = row.get(spec['date'])
        if row.get('ts_code') != job.code or not day or not job.start <= day <= job.end:
            raise ValueError(f'{job.api} {job.code}: wrong stock/date; not cached')
        date.fromisoformat(day)
    rows.sort(key=lambda r: (str(r.get(spec['date']) or ''), str(r.get('end_date') or ''),
                             str(r.get('report_type') or ''), str(r.get('f_ann_date') or '')))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)
    saved = dict(request=identity, rows=len(rows), sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                 fetched_utc=datetime.now(timezone.utc).isoformat(),
                 empty_response=(not rows),
                 note='Raw returned versions retained. PIT and report coverage require separate audit.')
    meta_tmp = metadata.with_suffix('.json.tmp')
    meta_tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding='utf-8')
    meta_tmp.replace(metadata)
    return dict(api=job.api, code=job.code, status='downloaded', rows=len(rows),
                path=path.relative_to(root).as_posix())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--rpm', type=float, default=180, help='shared starts/minute, not per thread; max 200')
    parser.add_argument('--financial-start', default='20170101', help='announcement-date lower bound')
    parser.add_argument('--start', default='20190101', help='trading-state lower bound')
    parser.add_argument('--end', default='20251231', help='announcement/trade-date upper bound')
    parser.add_argument('--apis', nargs='+', choices=list(SPECS), default=list(SPECS))
    parser.add_argument('--codes', nargs='+', help='optional explicit subset from existing universe')
    parser.add_argument('--probe', action='store_true', help='download only 3 sample stocks; same cache')
    parser.add_argument('--plan', action='store_true', help='read-only plan; no token/network/writes')
    parser.add_argument('--prompt-token', action='store_true', help='hidden local input if env missing')
    args = parser.parse_args()
    if not 1 <= args.workers <= 16 or not 0 < args.rpm <= 200:
        parser.error('workers must be 1..16 and rpm must be > 0 and <= 200')
    for value in [args.financial_start, args.start, args.end]:
        if not re.fullmatch(r'\d{8}', value):
            parser.error('dates must use YYYYMMDD')
        date.fromisoformat(value)
    if args.start > args.end or args.financial_start > args.end:
        parser.error('start must not be after end')
    with (args.root / 'download_universe.csv').open(encoding='utf-8-sig', newline='') as stream:
        universe = {row['ts_code'] for row in csv.DictReader(stream)}
    codes = sorted(set(args.codes or universe))
    if not codes or any(not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code) or code not in universe for code in codes):
        parser.error('codes must be valid members of download_universe.csv')
    if args.probe:
        codes = [code for code in ['000001.SZ', '000002.SZ', '600519.SH'] if code in codes] or codes[:3]
    apis = list(dict.fromkeys(args.apis))
    jobs = [Job(api, code, args.financial_start if api in ('income', 'balancesheet', 'cashflow')
                else args.start, args.end) for api in apis for code in codes]
    print(json.dumps(dict(stocks=len(codes), jobs=len(jobs), workers=args.workers, shared_rpm=args.rpm,
                          root=str(args.root), financial_announcement_range=[args.financial_start, args.end],
                          trading_range=[args.start, args.end], apis=apis, plan_only=args.plan),
                     ensure_ascii=False), flush=True)
    if args.plan:
        return 0
    token = os.environ.get('TUSHARE_TOKEN', '').strip()
    if not token and args.prompt_token:
        token = getpass('Tushare Token (hidden, not saved): ').strip()
    if not token:
        print('NOT STARTED: TUSHARE_TOKEN unavailable. Use local --prompt-token; no data written.', flush=True)
        return 2
    limiter = RateLimiter(args.rpm)
    outcomes = []
    blocked = set()
    started = time.monotonic()
    for api in apis:
        first = next(job for job in jobs if job.api == api)
        try:
            result = download_job(first, args.root, token, limiter)
        except (RuntimeError, ValueError, OSError) as exc:
            blocked.add(api)
            result = dict(api=api, code=first.code, status='probe_failed', error=str(exc).replace(token, '[redacted]'))
        outcomes.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    remaining = [job for job in jobs if job.api not in blocked and job.code != codes[0]]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(download_job, job, args.root, token, limiter): job for job in remaining}
        for future in as_completed(futures):
            job = futures[future]
            try:
                result = future.result()
            except (RuntimeError, ValueError, OSError) as exc:
                result = dict(api=job.api, code=job.code, status='failed', error=str(exc).replace(token, '[redacted]'))
            outcomes.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
    elapsed = time.monotonic() - started
    failed = [r for r in outcomes if r['status'] in ('failed', 'probe_failed')]
    skipped = sum(1 for job in jobs if job.api in blocked and job.code != codes[0])
    report = dict(timestamp_utc=datetime.now(timezone.utc).isoformat(), elapsed_seconds=round(elapsed, 3),
                  planned_jobs=len(jobs), outcomes=outcomes, skipped_after_probe_failure=skipped,
                  blocked_apis=sorted(blocked),
                  status='incomplete' if failed or skipped else 'downloaded_pending_data_audit',
                  notes=['Financial coverage must be audited by report period, not announcement range.',
                         '2017 announcement start provides extra TTM/initial-equity history; research dates unchanged.',
                         'No industry, total-return index, interest rate, or membership supplement included.'])
    report_dir = args.root / 't02_download_logs'
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.json')
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Run report: {path}; status={report["status"]}; elapsed={elapsed:.1f}s', flush=True)
    return 1 if failed or skipped else 0


if __name__ == '__main__':
    raise SystemExit(main())

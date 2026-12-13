"""沪深300历史成分权重、行情与财报 Tushare 下载脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import argparse
import calendar
import csv
import json
import os
import time
from datetime import date
from getpass import getpass
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


ROOT = Path(r'D:\spyder\data\csi300')


def request_data(api, token, params, fields):
    payload = dict(api_name=api, token=token, params=params, fields=','.join(fields))
    request = Request('https://api.tushare.pro', data=json.dumps(payload).encode(),
                      headers={'Content-Type': 'application/json'})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=60) as response:
                result = json.load(response)
            break
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))
    if result.get('code') != 0:
        raise RuntimeError(f"{api}：{result.get('msg')}。已保存的文件可在重跑时复用。")
    data = result['data']
    positions = [data['fields'].index(field) for field in fields]
    return [dict(zip(fields, [row[i] for i in positions])) for row in data['items']]


def save_rows(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def get_cached(api, token, params, fields, path, delay):
    if path.exists():
        with path.open(encoding='utf-8-sig', newline='') as stream:
            return list(csv.DictReader(stream))
    rows = request_data(api, token, params, fields)
    if api in ('index_weight', 'index_daily') and not rows:
        raise RuntimeError(f'{api} 未返回数据，请核查权限、代码和区间。')
    if len(rows) >= 5000:
        raise RuntimeError(f'{api} 返回至少5000行，需要缩小查询区间后再下载。')
    save_rows(path, fields, rows)
    print(f'{api} -> {path.relative_to(ROOT)}，{len(rows)}行', flush=True)
    time.sleep(delay)
    return rows


def month_ranges(start, end):
    current = start.replace(day=1)
    while current <= end:
        last = current.replace(day=calendar.monthrange(current.year, current.month)[1])
        yield current, last
        current = date(current.year + current.month // 12, current.month % 12 + 1, 1)


def get_stock_years(api, token, code, fields, start, end, delay):
    groups = []
    pending = []
    for year in range(start.year, end.year + 1):
        left, right = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
        path = ROOT / api / code / f'{left:%Y%m%d}_{right:%Y%m%d}.csv'
        if path.exists():
            if pending:
                groups.append(pending)
                pending = []
        else:
            pending.append((left, right, path))
    if pending:
        groups.append(pending)

    def fetch(periods):
        left, right = periods[0][0], periods[-1][1]
        params = dict(ts_code=code, start_date=f'{left:%Y%m%d}', end_date=f'{right:%Y%m%d}')
        print(f'请求 {api} {code} {left:%Y%m%d}—{right:%Y%m%d}', flush=True)
        rows = request_data(api, token, params, fields)
        time.sleep(delay)
        if len(rows) >= 5000:
            if len(periods) == 1:
                raise RuntimeError(f'{api} {code} 单年返回至少5000行，未保存，需核查。')
            middle = len(periods) // 2
            print('返回行数触及保护阈值，拆分区间重试。', flush=True)
            fetch(periods[:middle])
            fetch(periods[middle:])
            return
        buckets = {period[0].year: [] for period in periods}
        seen = set()
        for row in rows:
            day = date.fromisoformat(row['trade_date'])
            if row['ts_code'] != code or not left <= day <= right or day in seen:
                raise ValueError(f'{api} {code} 返回股票、日期或重复记录异常，未保存本批次。')
            seen.add(day)
            buckets[day.year].append(row)
        for first, last, path in periods:
            if not path.exists():
                annual_rows = buckets[first.year]
                save_rows(path, fields, annual_rows)
                print(f'{api} -> {path.relative_to(ROOT)}，{len(annual_rows)}行', flush=True)

    for group in groups:
        fetch(group)


def validate_weights(rows):
    snapshots = {}
    for row in rows:
        snapshots.setdefault(row['trade_date'], []).append(row)
    for day, members in snapshots.items():
        count = len({r['con_code'] for r in members})
        total = sum(float(r['weight']) for r in members)
        if len(members) != count or count != 300 or abs(total - 100) > 0.2:
            raise RuntimeError(f'{day} 权重需核查：{count}只，{len(members)}行，合计{total:.6f}%。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', default='2019-01-01', help='下载起日，含因子预热期')
    parser.add_argument('--end', default='2025-12-31', help='下载止日')
    parser.add_argument('--sample', action='store_true', help='只验证首月权重及前3只股票首年数据')
    parser.add_argument('--delay', type=float, default=0.4, help='每次新请求后的等待秒数，默认0.4')
    args = parser.parse_args()
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    if start > end or end >= date.today() or args.delay < 0:
        parser.error('要求起日不晚于止日，止日早于今天，delay非负。')
    token = os.environ.get('TUSHARE_TOKEN', '').strip() or getpass('Tushare Token（输入隐藏）：').strip()
    if not token:
        parser.error('Token为空。')
    weight_fields = ['index_code', 'trade_date', 'con_code', 'weight']
    previous = start.replace(day=1)
    previous = date(previous.year - (previous.month == 1), (previous.month - 2) % 12 + 1, 1)
    weights = []
    periods = list(month_ranges(previous, end))
    if args.sample:
        periods = periods[:1]
    for first, last in periods:
        params = dict(index_code='399300.SZ', start_date=first.strftime('%Y%m%d'),
                      end_date=last.strftime('%Y%m%d'))
        rows = get_cached('index_weight', token, params, weight_fields,
                          ROOT / 'weights' / f'{first:%Y%m}.csv', args.delay)
        if not rows:
            raise RuntimeError(f'{first:%Y%m}无权重。核查来源后补齐该月再继续。')
        validate_weights(rows)
        weights.extend(rows)
    codes = sorted({row['con_code'] for row in weights})
    if args.sample:
        codes = codes[:3]
    datasets = {
        'daily': ['ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'pre_close', 'vol', 'amount'],
        'daily_basic': ['ts_code', 'trade_date', 'turnover_rate', 'turnover_rate_f', 'pe_ttm', 'pb',
                        'total_mv', 'circ_mv'],
        'adj_factor': ['ts_code', 'trade_date', 'adj_factor'],
    }
    years = [start.year] if args.sample else range(start.year, end.year + 1)
    for year in years:
        left, right = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
        params = dict(start_date=left.strftime('%Y%m%d'), end_date=right.strftime('%Y%m%d'))
        get_cached('index_daily', token, dict(params, ts_code='000300.SH'),
                   ['ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'pre_close', 'pct_chg'],
                   ROOT / 'index' / f'{left:%Y%m%d}_{right:%Y%m%d}.csv', args.delay)
    stock_end = min(end, date(start.year, 12, 31)) if args.sample else end
    print(f'合并年度下载：{len(codes)}只股票；已有年度文件跳过；请求后等待{args.delay}秒。', flush=True)
    for position, code in enumerate(codes, 1):
        print(f'股票进度 {position}/{len(codes)}：{code}', flush=True)
        for api, fields in datasets.items():
            get_stock_years(api, token, code, fields, start, stock_end, args.delay)
    label = 'sample' if args.sample else 'download'
    save_rows(ROOT / f'{label}_universe.csv', ['ts_code'], [{'ts_code': code} for code in codes])
    print(f'本次请求已完成，股票数{len(codes)}。目录：{ROOT}')
    print('下载完成不代表成分覆盖、公告可得时间和财务数据已完成验证。')


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, URLError, TimeoutError, OSError, ValueError, KeyError) as error:
        raise SystemExit(f'下载停止：{error}')

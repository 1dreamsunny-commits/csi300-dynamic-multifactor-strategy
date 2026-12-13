"""截至 2026-12-04 收盘的连续影子续算与首次模拟建仓清单导出脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from getpass import getpass
from pathlib import Path

from download_t02_data import SPECS, request_rows
from extend_csi300_history import WindowRateLimiter
from prepare_planD_live_2026 import FIELDS
from run_t04c_net_backtest import read_csv, write_csv

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data_live/dyn3_asof_20261204'
OUT = ROOT / 'data_audit/dyn3_asof_20261204'
LAST = '20261204'
DAYS = ['20261201', '20261202', '20261203', LAST]


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    token = None
    limiter = WindowRateLimiter(180)
    used = set()

    def fetch(name, api, params, fields, allow_empty=False):
        nonlocal token
        path = DATA / (name + '.csv')
        if not path.exists():
            if token is None:
                token = getpass('Tushare token (not saved): ')
            rows = request_rows(api, token, params, fields, limiter)
            if len(rows) >= SPECS.get(api, {}).get('limit', 5000 if api=='index_weight' else 6000):
                raise ValueError('Possible truncated response: ' + name)
            if not rows and not allow_empty:
                raise ValueError('Required response empty: ' + name)
            if 'ann_date' in params and any(r['ann_date'] != params['ann_date'] for r in rows):
                raise ValueError('Announcement date query mismatch: ' + name)
            if 'trade_date' in params and any(r['trade_date'] != params['trade_date'] for r in rows):
                raise ValueError('Trade date query mismatch: ' + name)
            write_csv(path, rows, fieldnames=fields)
        used.add(path)
        return read_csv(path)

    index = fetch('index_daily', 'index_daily', dict(ts_code='000300.SH', start_date=DAYS[0], end_date=LAST), ['ts_code','trade_date','close'])
    if sorted(r['trade_date'] for r in index) != DAYS:
        raise ValueError('Expected four exact market dates not returned')
    weights = fetch('weights_dec', 'index_weight', dict(index_code='399300.SZ', start_date=DAYS[0], end_date=LAST), FIELDS['index_weight'], True)
    valuation = fetch('daily_basic_dec4', 'daily_basic', dict(trade_date=LAST), FIELDS['daily_basic'])
    fresh_calendar = fetch('trade_cal', 'trade_cal', dict(exchange='SSE',start_date='20250101',end_date='20261231'), FIELDS['trade_cal'])
    import extend_dyn3_shadow_2026 as original
    previous = original.Inputs()
    original_dates = previous.audit['formation_dates'][:]
    new_weights = weights or previous.read('weights/202611.csv')
    snapshot = max(r['trade_date'] for r in new_weights if r['trade_date']<=LAST)
    members = {r['con_code'] for r in new_weights if r['trade_date']==snapshot}
    if len(members) != 300:
        raise ValueError('Expected 300 as-of constituents')
    batches = {}
    jobs = []
    for day in DAYS:
        for api in ['daily','adj_factor','stk_limit','suspend_d']:
            jobs.append((f'{api}_{day}', api, dict(trade_date=day), FIELDS[api], api=='suspend_d'))
    for code in sorted(members):
        for api in ['income','balancesheet','cashflow']:
            jobs.append((f'{api}_{code}', api, dict(ts_code=code,start_date=DAYS[0],end_date=LAST), FIELDS[api], True))
    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = {pool.submit(fetch,*job):job for job in jobs}
        for future in as_completed(pending):
            job = pending[future]
            batches[job[0]] = future.result()
            if len(batches)%50==0 or len(batches)==len(jobs):
                print('Downloaded',len(batches),'/',len(jobs),flush=True)
    token = None

    merged_calendar = {r['cal_date']:r for r in previous.read('meta/trade_cal.csv')}
    merged_calendar.update({r['cal_date']:r for r in fresh_calendar})
    old_calendar = list(merged_calendar.values())
    calendar = sorted({r['cal_date'] for r in old_calendar if r['is_open']=='1'})
    assert LAST in calendar
    new_weights = weights or previous.read('weights/202611.csv')
    snapshot = max(r['trade_date'] for r in new_weights if r['trade_date']<=LAST)
    members = {r['con_code'] for r in new_weights if r['trade_date']==snapshot}
    if len(members) != 300:
        raise ValueError('Expected 300 as-of constituents')
    for c in members:
        previous.read(f'daily/{c}/20260101_20261130.csv')
    for api in ['daily','adj_factor','stk_limit','suspend_d']:
        batches[api] = [r for day in DAYS for r in batches[f'{api}_{day}']]
    for api in ['income','balancesheet','cashflow']:
        batches[api] = [r for code in sorted(members) for r in batches[f'{api}_{code}']]
        if any(r['ts_code'] not in members or not DAYS[0]<=r['ann_date']<=LAST for r in batches[api]):
            raise ValueError('Financial response code/date mismatch: '+api)

    class AsOfInputs:
        def __init__(self):
            self.audit = dict(previous.audit, formation_dates=original_dates+[LAST])
            self.used = used

        def read(self, relative):
            if relative=='meta/trade_cal.csv':
                return old_calendar
            if relative=='weights/202612.csv':
                return new_weights
            if relative==f'daily_basic/{LAST}.csv':
                return valuation
            if relative.endswith(f'20260101_{LAST}.csv'):
                base = previous.read(relative.replace(LAST,'20261130'))
                parts=relative.split('/')
                api=parts[-3]
                code=parts[-2]
                extra=[r for r in batches[api] if r['ts_code']==code]
                return base+extra
            return previous.read(relative)

    source = (ROOT/'04_live_2026_and_order/extend_dyn3_shadow_2026.py').read_text(encoding='utf-8')
    old_assert = 'assert dates[0] == "20251231" and last == "20261130"'
    assert source.count(old_assert)==1
    source=source.replace(old_assert,'assert dates[0] == "20251231" and last == "20261204"')
    needle='if next_d is not None:'
    assert source.count(needle)==1
    source=source.replace(needle,'if next_d is not None and next_d != "20261204":')
    env={'__name__':'dyn3_asof_runtime','__file__':str(ROOT/'04_live_2026_and_order/extend_dyn3_shadow_2026.py')}
    exec(compile(source,str(ROOT/'04_live_2026_and_order/extend_dyn3_shadow_2026.py'),'exec'),env)
    env['Inputs']=AsOfInputs
    env['OUT']=OUT
    env['XUEQIU_OUT']=ROOT/'experiments/xueqiu_live_order'
    sys.argv=[str(__file__)]
    env['main']()
    evidence=json.loads((OUT/'verification.json').read_text(encoding='utf-8'))
    evidence.update(signal_purpose='Initial simulation signal using Dec-4 close; ongoing model remains monthly',
                    completed_month_ic_only=True, membership_snapshot=snapshot,
                    runner_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    incremental_sources={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(used|previous.used)})
    (OUT/'verification.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf-8')
    print('OUTPUT',OUT,flush=True)


if __name__=='__main__':
    main()

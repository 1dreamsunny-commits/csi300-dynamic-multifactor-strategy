"""2015-2018 历史行情与财务数据扩展及格式转换脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import argparse
import csv
import hashlib
import json
import math
import os
import re
import shutil
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import date
from getpass import getpass
from pathlib import Path
from download_t02_data import RateLimiter, request_rows, fetch_complete, SPECS
from download_csi300_data import month_ranges, validate_weights

PROJECT=Path(__file__).resolve().parents[1]
DEFAULT_OUT=PROJECT/'data_extended/csi300'
DEFAULT_BASE=Path('D:/spyder/data/csi300')
FIELDS={
    'daily':['ts_code','trade_date','open','high','low','close','pre_close','vol','amount'],
    'daily_basic':['ts_code','trade_date','turnover_rate','turnover_rate_f','pe_ttm','pb','total_mv','circ_mv'],
    'adj_factor':['ts_code','trade_date','adj_factor'],
}
WIDE={f:f'{f}_sh.csv' for f in ['open','high','low','close','vol','amount','adj_factor',
                                'turnover_rate','pe_ttm','pb','total_mv','circ_mv']}


def validate_download_settings(workers,rpm):
    if not 1<=workers<=16 or not math.isfinite(rpm) or not 1<=rpm<=200:
        raise ValueError('workers must be 1..16; shared rpm must be 1..200')


class WindowRateLimiter(RateLimiter):
    def __init__(self,rpm,**kwargs):
        validate_download_settings(1,rpm)
        super().__init__(rpm,**kwargs)
        self.capacity=int(rpm)
        self.starts=deque()

    def wait(self):
        with self.lock:
            while True:
                now=self.clock()
                while self.starts and now-self.starts[0]>60:
                    self.starts.popleft()
                delay=max(0.,self.next_start-now)
                if len(self.starts)>=self.capacity:
                    delay=max(delay,self.starts[0]+60.000001-now)
                if delay>0:
                    self.sleeper(delay)
                    continue
                self.starts.append(now)
                self.next_start=now+self.interval
                return


def parallel_jobs(jobs,token,limiter,out,*,workers=6,fail_fast=False):
    validate_download_settings(workers,200)
    if len({j['relative'] for j in jobs})!=len(jobs):
        raise ValueError('Duplicate output paths in parallel job batch')
    errors=[]; iterator=iter(jobs); completed=0
    executor=ThreadPoolExecutor(max_workers=workers)
    pending={}
    def submit():
        job=next(iterator,None)
        if job is not None:
            pending[executor.submit(execute_job,job,token,limiter,out)]=job
    try:
        for _ in range(workers): submit()
        while pending:
            done,_=wait(pending,return_when=FIRST_COMPLETED)
            for future in done:
                job=pending.pop(future)
                try: future.result()
                except Exception as exc:
                    errors.append(dict(job=job,error=type(exc).__name__))
                    save_json(out/'audit/download_failures.json',errors)
                    if fail_fast or type(exc).__name__=='AccessError': raise
                completed+=1
                if fail_fast: print('Downloaded '+job['relative'],flush=True)
                elif completed%25==0 or completed==len(jobs):
                    print(f'Jobs {completed}/{len(jobs)}; failures {len(errors)}',flush=True)
            for _ in done: submit()
    finally:
        for future in pending: future.cancel()
        executor.shutdown(wait=True,cancel_futures=True)
    return errors


def normalize_code(value):
    if re.fullmatch(r'(sh|sz)\.\d{6}',value):
        value=value[3:]+'.'+value[:2].upper()
    if not re.fullmatch(r'\d{6}\.(SH|SZ)',value): raise ValueError('Invalid stock code')
    return value


def digest(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def acceptable_overlap(local, reference, rounding_quantum=None):
    return bool(local) and len(local)==len(reference) and all(
        math.isfinite(a) and math.isfinite(b) and math.isclose(a,b,rel_tol=1e-8,
            abs_tol=rounding_quantum/2+1e-10 if rounding_quantum else 1e-6)
        for a,b in zip(local,reference))


def resolve_file(relative, extension=DEFAULT_OUT, base=DEFAULT_BASE):
    for root in (Path(extension)/'downloaded',extension,base):
        path=Path(root)/relative
        if path.exists(): return path
    return None


def safe_write(path, fields, rows):
    path=Path(path)
    if path.exists(): raise FileExistsError(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp')
    with temp.open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields)
        writer.writeheader(); writer.writerows(rows)
    temp.replace(path)


def read_rows(path):
    with Path(path).open(encoding='utf-8-sig',newline='') as f:
        return list(csv.DictReader(f))


def save_json(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    temp.replace(path)


def convert(wide_root, base, out):
    import numpy as np
    import pandas as pd
    audit=out/'audit'; audit.mkdir(parents=True,exist_ok=True)
    stage=out/'_conversion_arrays'; stage.mkdir(exist_ok=True)
    prior_summary=audit/'conversion_summary.json'
    if prior_summary.exists():
        prior=json.loads(prior_summary.read_text(encoding='utf-8'))
        if any(digest(p)!=h for p,h in prior['source_sha256'].items()):
            raise ValueError('Original wide sources changed since conversion; use a new extension directory')
    conversion_codes=set(build_plan(base,out)['codes'])
    stockdirs=sorted(p.name for p in (base/'daily').iterdir() if p.is_dir() and p.name.endswith('.SH'))
    probe_codes=stockdirs[::max(1,len(stockdirs)//16)][:16]
    references={api:{} for api in FIELDS}
    for api in references:
        for code in probe_codes:
            for path in sorted((base/api/code).glob('*.csv')):
                for r in read_rows(path): references[api][code,r['trade_date']]=r
    overlap, source_hashes, all_columns, dates_by_year={}, {},None,{}
    for field,filename in WIDE.items():
        path=wide_root/filename
        if not path.exists(): raise FileNotFoundError(path)
        frame=pd.read_csv(path,index_col=0)
        frame.index=pd.to_datetime(frame.index,errors='raise').strftime('%Y%m%d')
        frame.columns=[normalize_code(str(c)) for c in frame.columns]
        if frame.index.duplicated().any() or frame.columns.duplicated().any():
            raise ValueError(f'Duplicate wide keys: {filename}')
        if not frame.index.is_monotonic_increasing: raise ValueError('Wide dates not sorted')
        if all_columns is None: all_columns=list(frame.columns)
        if list(frame.columns)!=all_columns: raise ValueError('Wide column mismatch')
        api='daily' if field in FIELDS['daily'] else ('adj_factor' if field=='adj_factor' else 'daily_basic')
        local,remote=[],[]
        for (code,day),r in references[api].items():
            if code not in frame.columns or day not in frame.index: continue
            a,b=frame.at[day,code],r.get(field)
            if pd.isna(a) or b in ('',None): continue
            local.append(float(a)); remote.append(float(b))
        quantum=.001 if field=='adj_factor' else None
        passed=acceptable_overlap(local,remote,rounding_quantum=quantum)
        mismatches=sum(not math.isclose(a,b,rel_tol=1e-8,abs_tol=1e-6) for a,b in zip(local,remote))
        overlap[field]=dict(pairs=len(local),mismatches=mismatches,passed=passed,unit_multiplier=1,
                            rounding_quantum=quantum,max_absolute_difference=max((abs(a-b) for a,b in zip(local,remote)),default=None))
        source_hashes[str(path)]=digest(path)
        save_json(audit/'overlap_verification.json',dict(probe_codes=probe_codes,fields=overlap,
                                                       source_sha256=source_hashes))
        if not passed and field!='adj_factor':
            raise ValueError(f'Field {field} is not compatible; conversion stopped, see audit')
        for year in range(2015,2019):
            part=frame.loc[frame.index.str.startswith(str(year))]
            days=list(part.index)
            if year in dates_by_year and dates_by_year[year]!=days:
                raise ValueError('Wide dates differ across fields')
            dates_by_year[year]=days
            np.save(stage/f'{field}_{year}.npy',part.to_numpy(dtype=float))
        print(f'{"Compatible" if passed else "Quarantined"} {field}: {len(local)} overlapping values',flush=True)
    produced=[]
    for year in range(2015,2019):
        arrays={field:np.load(stage/f'{field}_{year}.npy',mmap_mode='r') for field in WIDE}
        days=dates_by_year[year]
        for col,code in enumerate(all_columns):
            if code not in conversion_codes: continue
            for api,fields in FIELDS.items():
                target_root=out/'quarantine' if api=='adj_factor' else out
                path=target_root/api/code/f'{year}0101_{year}1231.csv'
                if path.exists():
                    meta=path.with_suffix('.json')
                    if not meta.exists() or json.loads(meta.read_text(encoding='utf-8')).get('sha256')!=digest(path):
                        raise ValueError(f'Unverified existing conversion: {path}')
                    continue
                rows=[]
                for i,day in enumerate(days):
                    if api=='daily':
                        usable=all(math.isfinite(arrays[k][i,col]) and arrays[k][i,col]>0
                                   for k in ('open','high','low','close'))
                        usable=usable and math.isfinite(arrays['vol'][i,col]) and arrays['vol'][i,col]>=0
                    else:
                        k='adj_factor' if api=='adj_factor' else 'total_mv'
                        usable=math.isfinite(arrays[k][i,col]) and arrays[k][i,col]>0
                    if not usable: continue
                    r=dict(ts_code=code,trade_date=day)
                    for field in fields[2:]:
                        value=arrays[field][i,col] if field in arrays else float('nan')
                        r[field]=float(value) if math.isfinite(value) else ''
                    rows.append(r)
                if not rows: continue
                target_root=out/'quarantine' if api=='adj_factor' else out
                path=target_root/api/code/f'{year}0101_{year}1231.csv'
                if path.exists():
                    meta=path.with_suffix('.json')
                    if not meta.exists() or json.loads(meta.read_text(encoding='utf-8')).get('sha256')!=digest(path):
                        raise ValueError(f'Unverified existing conversion: {path}')
                else:
                    safe_write(path,fields,rows)
                    save_json(path.with_suffix('.json'),dict(origin='validated_local_wide_conversion',rows=len(rows),
                        sha256=digest(path),missing_fields=['pre_close'] if api=='daily' else
                        (['turnover_rate_f'] if api=='daily_basic' else []),
                        precision_refresh_required=api=='adj_factor',
                        accepted_for_research=api!='adj_factor',
                        source_manifest=str(audit/'overlap_verification.json')))
                produced.append(dict(api=api,code=code,year=year,rows=len(rows),path=str(path)))
        print(f'Converted {year}',flush=True)
    produced=[]
    for api in FIELDS:
        parent=out/'quarantine' if api=='adj_factor' else out
        for path in sorted((parent/api).glob('*/*.csv')):
            meta=path.with_suffix('.json')
            if not meta.exists(): raise ValueError(f'Missing conversion metadata: {path}')
            m=json.loads(meta.read_text(encoding='utf-8'))
            if m.get('origin')!='validated_local_wide_conversion': continue
            produced.append(dict(api=api,code=path.parent.name,year=int(path.stem[:4]),rows=m['rows'],path=str(path)))
    safe_manifest=audit/'converted_files.csv'
    if safe_manifest.exists():
        safe_manifest.unlink()
    safe_write(safe_manifest,['api','code','year','rows','path'],produced)
    save_json(audit/'conversion_summary.json',dict(files=len(produced),rows=sum(r['rows'] for r in produced),
               by_api=dict(Counter(r['api'] for r in produced)),years=[2015,2018],
               sh_only=True,source_columns=len(all_columns),no_pe_substitution_for_ep=True,
               quarantined_api='adj_factor; discrepancies include more than rounding; download exact before returns',
               missing_fields_note='pre_close and turnover_rate_f unavailable, preserved blank; not full raw API replicas',
               source_sha256=source_hashes,overlap=overlap))
    print(f'Conversion finished: {len(produced)} files',flush=True)


def build_plan(base,out,include_trading_state=False):
    weight_jobs=[]; codes=set(); used=[]; member_months={}
    for first,last in month_ranges(date(2014,12,1),date(2025,12,31)):
        rel=f'weights/{first:%Y%m}.csv'
        p=resolve_file(rel,out,base)
        if p:
            rows=read_rows(p); validate_weights(rows)
            codes.update(r['con_code'] for r in rows); used.append(str(p))
            for r in rows:
                member_months.setdefault(r['con_code'],set()).add(r['trade_date'][:6])
        else: weight_jobs.append(dict(api='index_weight',relative=rel,start=f'{first:%Y%m%d}',end=f'{last:%Y%m%d}'))
    if weight_jobs:
        reused={}
        for api,folder in [('daily','daily'),('daily_basic','daily_basic'),('adj_factor','adj_factor'),
                           ('income','financial/income'),('balancesheet','financial/balancesheet')]:
            reused[api]=len({p.relative_to(root/folder).as_posix() for root in (base,out)
                            for p in (root/folder).glob('*/*.csv')})
        return dict(version='extend_2015_2025_v2',extension_root=str(out),base_root=str(base),
                    membership_complete=False,pending_weight_months=len(weight_jobs),weights_jobs=weight_jobs,
                    known_union_stocks=len(codes),codes=sorted(codes),jobs=[],job_count=0,jobs_by_api={},
                    reused_files=reused,resolved_files=[],weight_sources=used,
                    stock_jobs_deferred_until_membership_complete=True,deferred_trading_jobs=[],
                    status='download_membership_only_then_replan',
                    warning='Only missing membership snapshots are actionable; no speculative stock download count.')
    jobs=[]; reused=Counter(); resolved=[]; deferred_trading=[]
    def shifted(month,n):
        index=int(month[:4])*12+int(month[4:])-1+n
        return f'{index//12}{index%12+1:02d}'
    for code in sorted(codes):
        signal_months=sorted(m for m in member_months[code] if m<='202511')
        if not signal_months: continue
        returns={shifted(m,n) for m in signal_months for n in (1,2) if shifted(m,n)<='202512'}
        years_by_api={'daily':{int(m[:4]) for m in returns},
                      'adj_factor':{int(m[:4]) for m in returns},
                      'daily_basic':{int(m[:4]) for m in signal_months}}
        for api in FIELDS:
            for year in sorted(years_by_api[api]):
                rel=f'{api}/{code}/{year}0101_{year}1231.csv'
                p=resolve_file(rel,out,base)
                refresh=False
                if p and api=='adj_factor' and p.is_relative_to(out) and not p.is_relative_to(out/'downloaded'):
                    meta=p.with_suffix('.json')
                    refresh=meta.exists() and json.loads(meta.read_text(encoding='utf-8')).get('precision_refresh_required',False)
                if refresh:
                    jobs.append(dict(api=api,code=code,relative='downloaded/'+rel,start=f'{year}0101',end=f'{year}1231',
                                     reason='local factor rounded to .001; exact refresh for continuous returns'))
                elif p:
                    reused[api]+=1; resolved.append(dict(relative=rel,path=str(p)))
                else: jobs.append(dict(api=api,code=code,relative=rel,start=f'{year}0101',end=f'{year}1231'))
        for api in ['income','balancesheet','stk_limit','suspend_d']:
            folder=SPECS[api]['folder']
            financial=api in ('income','balancesheet','cashflow')
            start=f'{max(2013,int(signal_months[0][:4])-2)}0101' if financial else min(returns)+'01'
            last_signal=signal_months[-1]
            end=next(last for first,last in month_ranges(date(int(last_signal[:4]),int(last_signal[4:]),1),date(int(last_signal[:4]),int(last_signal[4:]),1))).strftime('%Y%m%d')
            if not financial:
                last_month=max(returns)
                end=next(last for first,last in month_ranges(date(int(last_month[:4]),int(last_month[4:]),1),date(int(last_month[:4]),int(last_month[4:]),1))).strftime('%Y%m%d')
            prior=sorted((base/folder/code).glob('*.csv'))
            if prior:
                oldest=min(p.stem.split('_')[0] for p in prior)
                stop=date.fromisoformat(oldest).toordinal()-1
                end=min(end,date.fromordinal(stop).strftime('%Y%m%d'))
                for p in prior:
                    resolved.append(dict(relative=p.relative_to(base).as_posix(),path=str(p)))
                    reused[api]+=1
            if end<start: continue
            rel=f'{folder}/{code}/{start}_{end}.csv'
            p=resolve_file(rel,out,base)
            if p:
                reused[api]+=1; resolved.append(dict(relative=rel,path=str(p)))
            else:
                job=dict(api=api,code=code,relative=rel,start=start,end=end)
                if not financial and not include_trading_state: deferred_trading.append(job)
                else: jobs.append(job)
    for year in range(2014,2026):
        rel=f'index/{year}0101_{year}1231.csv'
        p=resolve_file(rel,out,base)
        if p: resolved.append(dict(relative=rel,path=str(p)))
        else: jobs.append(dict(api='index_daily',code='000300.SH',relative=rel,start=f'{year}0101',end=f'{year}1231'))
    calendar_rel='reference/trade_calendar_20130101_20251231.csv'
    if not (out/calendar_rel).exists() or not (out/'reference/market_open_dates.csv').exists():
        jobs.append(dict(api='trade_cal',relative=calendar_rel,start='20130101',end='20251231'))
    return dict(version='extend_2015_2025_v2',extension_root=str(out),base_root=str(base),
                membership_complete=not weight_jobs,pending_weight_months=len(weight_jobs),
                weights_jobs=weight_jobs,known_union_stocks=len(codes),codes=sorted(codes),
                jobs=jobs,job_count=len(jobs),jobs_by_api=dict(Counter(j['api'] for j in jobs)),
                reused_files=dict(reused),resolved_files=resolved,weight_sources=used,
                stock_jobs_deferred_until_membership_complete=False,deferred_trading_jobs=deferred_trading,
                status='provisional_until_all_membership_months_available' if weight_jobs else 'ready_to_download_missing',
                warning='Historical union is download scope only; each formation uses its own snapshot. Converted optional fields remain blank.')


def execute_job(job,token,limiter,out):
    api=job['api']; path=out/job['relative']
    if path.exists():
        if api=='trade_cal' and not (out/'reference/market_open_dates.csv').exists():
            opened=[dict(date=r['cal_date']) for r in read_rows(path) if str(r['is_open'])=='1']
            opened.sort(key=lambda r:r['date'])
            if not opened: raise ValueError('No market open dates')
            safe_write(out/'reference/market_open_dates.csv',['date'],opened)
        return
    if api in FIELDS or api in SPECS:
        fields=FIELDS[api] if api in FIELDS else SPECS[api]['fields']
        rows=fetch_complete(api,token,job['code'],job['start'],job['end'],fields,limiter,limit=5000)
        datefield=SPECS[api]['date'] if api in SPECS else 'trade_date'
        for r in rows:
            if r['ts_code']!=job['code'] or not job['start']<=r[datefield]<=job['end']:
                raise ValueError(f'{api}: invalid returned identity/date')
        if api in FIELDS and len({r['trade_date'] for r in rows})!=len(rows):
            raise ValueError('Duplicate quote dates')
        if api in ('income','balancesheet','cashflow') and not rows:
            raise ValueError(f'{api}: empty financial response not accepted')
    else:
        if api=='index_weight':
            fields=['index_code','trade_date','con_code','weight']
            params=dict(index_code='399300.SZ',start_date=job['start'],end_date=job['end'])
        elif api=='index_daily':
            fields=['ts_code','trade_date','open','high','low','close','pre_close','pct_chg']
            params=dict(ts_code='000300.SH',start_date=job['start'],end_date=job['end'])
        else:
            fields=['exchange','cal_date','is_open','pretrade_date']
            params=dict(exchange='SSE',start_date=job['start'],end_date=job['end'])
        rows=request_rows(api,token,params,fields,limiter)
        if not rows or len(rows)>=5000: raise ValueError(f'{api}: empty or possibly truncated')
        if api=='index_weight': validate_weights(rows)
    safe_write(path,fields,rows)
    save_json(path.with_suffix('.json'),dict(api=api,request=job,rows=len(rows),sha256=digest(path),
                                           empty_response=not rows,coverage_certified=False))
    if api=='trade_cal':
        opened=[dict(date=r['cal_date']) for r in rows if str(r['is_open'])=='1']
        opened.sort(key=lambda r:r['date'])
        if not opened: raise ValueError('No market open dates')
        normalized=out/'reference/market_open_dates.csv'
        if not normalized.exists(): safe_write(normalized,['date'],opened)


def materialize(plan,base,out):
    if not plan['membership_complete'] or plan['jobs']:
        raise ValueError('Cannot assemble before membership and planned files are present')
    sources=[(r['relative'],Path(r['path'])) for r in plan['resolved_files']]
    sources += [('weights/'+Path(p).name,Path(p)) for p in plan['weight_sources']]
    copied=0
    for relative,source in sources:
        target=out/relative
        if source.resolve()==target.resolve(): continue
        if target.exists():
            if source.is_relative_to(out/'downloaded'):
                archive=out/'quarantine'/relative
                if not archive.exists():
                    archive.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(target,archive)
                shutil.copy2(source,target)
            elif digest(target)!=digest(source):
                raise ValueError(f'Conflicting assembly target: {relative}')
        else:
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(source,target)
            copied+=1
    save_json(out/'audit/assembly.json',dict(files_copied=copied,base_unchanged=True,
                data_root=str(out),calendar_path=str(out/'reference/market_open_dates.csv'),
                coverage_certified=False))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--wide-root',type=Path,default=Path('D:/spyder/data'))
    p.add_argument('--base',type=Path,default=DEFAULT_BASE)
    p.add_argument('--out',type=Path,default=DEFAULT_OUT)
    p.add_argument('--convert',action='store_true')
    p.add_argument('--download',action='store_true')
    p.add_argument('--prompt-token',action='store_true')
    p.add_argument('--materialize',action='store_true',help='after download, copy reused base files into standard output tree')
    p.add_argument('--include-trading-state',action='store_true',help='also supplement limit/suspension inputs for formal execution research')
    p.add_argument('--workers',type=int,default=6,help='parallel downloads, all sharing one rate limit')
    p.add_argument('--rpm',type=float,default=200,help='shared requests/minute including retries; maximum 200')
    args=p.parse_args()
    try: validate_download_settings(args.workers,args.rpm)
    except ValueError as exc: p.error(str(exc))
    if args.out.resolve()==args.base.resolve(): p.error('Extension must not overwrite base directory')
    if args.convert: convert(args.wide_root,args.base,args.out)
    plan=build_plan(args.base,args.out,args.include_trading_state)
    save_json(args.out/'audit/download_plan.json',plan)
    print(json.dumps({k:v for k,v in plan.items() if k not in ('jobs','codes','resolved_files','weight_sources','weights_jobs','deferred_trading_jobs')},ensure_ascii=False),flush=True)
    if not args.download:
        if args.materialize: materialize(plan,args.base,args.out)
        return
    token=os.environ.get('TUSHARE_TOKEN','').strip()
    if not token and args.prompt_token: token=getpass('Tushare Token (hidden, not saved): ').strip()
    if not token:
        print('NOT DOWNLOADED: no TUSHARE_TOKEN; plan written. Run locally with --download --prompt-token.',flush=True)
        return
    limiter=WindowRateLimiter(args.rpm)
    print(f'Download workers={args.workers}; GLOBAL rate <= {args.rpm:g}/minute, including retries',flush=True)
    try:
        parallel_jobs(plan['weights_jobs'],token,limiter,args.out,workers=args.workers,fail_fast=True)
        if plan['weights_jobs']:
            convert(args.wide_root,args.base,args.out)
        plan=build_plan(args.base,args.out,args.include_trading_state)
        save_json(args.out/'audit/download_plan.json',plan)
        if not plan['membership_complete']: raise ValueError('Historical membership incomplete')
        safe_universe=args.out/'download_universe.csv'
        temp=safe_universe.with_suffix('.new.csv')
        if temp.exists(): raise FileExistsError(temp)
        safe_write(temp,['ts_code'],[dict(ts_code=c) for c in plan['codes']])
        temp.replace(safe_universe)
        failures=parallel_jobs(plan['jobs'],token,limiter,args.out,workers=args.workers)
        save_json(args.out/'audit/download_run.json',dict(attempted=len(plan['jobs']),failures=failures,
                  complete=not failures,coverage_certified=False,workers=args.workers,shared_rpm=args.rpm))
        save_json(args.out/'audit/download_plan.json',build_plan(args.base,args.out,args.include_trading_state))
        if args.materialize and not failures:
            materialize(build_plan(args.base,args.out,args.include_trading_state),args.base,args.out)
    except Exception as exc:
        print('Download stopped: '+type(exc).__name__+'; completed files retained, rerun resumes.',flush=True)
        raise SystemExit(1)


if __name__=='__main__': main()

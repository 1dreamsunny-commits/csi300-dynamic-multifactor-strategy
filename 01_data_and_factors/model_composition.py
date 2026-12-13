"""横截面平均名次百分位标准化与多因子打分合成模块。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import math
from collections import defaultdict
from fundamental_factors import require_valid_date

VERSION='t04a_ep50_lowvol50_v3'


def _rank(rows,field,sign=1):
    ordered=sorted(rows,key=lambda r:sign*r[field])
    result={}; n=len(ordered); i=0
    while i<n:
        j=i+1
        while j<n and ordered[j][field]==ordered[i][field]: j+=1
        score=(i+j)/(2*n)
        for r in ordered[i:j]: result[r['ts_code']]=score
        i=j
    return result


def compose_scores(records,*,ep_weight=.5):
    if type(ep_weight) not in (int,float) or not math.isfinite(ep_weight) or not 0<=ep_weight<=1:
        raise ValueError('Invalid EP weight')
    rows,seen,groups=[],set(),defaultdict(list)
    for source in records:
        r=dict(source); date=require_valid_date(r['formation_date']); code=r['ts_code']
        if not isinstance(code,str) or not code.strip() or code!=code.strip(): raise ValueError('Invalid code')
        if (date,code) in seen: raise ValueError('Duplicate formation/stock key')
        seen.add((date,code))
        for flag,field in [('ep_valid','ep_raw'),('lowvol_valid','vol_daily')]:
            valid=r.get(flag,False)
            if type(valid) is not bool: raise ValueError('Eligibility must be boolean')
            if valid:
                value=r.get(field)
                if type(value) not in (int,float) or not math.isfinite(value): raise ValueError('Invalid raw value')
                if field=='vol_daily' and value<0: raise ValueError('Negative volatility')
        if r.get('lowvol_valid') and r.get('window_end') and r['window_end']>date:
            raise ValueError('Future volatility input')
        ep=bool(r.get('ep_valid',False)); lv=bool(r.get('lowvol_valid',False))
        r.update(baseline_eligible=ep,research_eligible=ep and lv,baseline_score=None,
                 research_ep_score=None,lowvol_score=None,research_score=None,composition_version=VERSION)
        rows.append(r); groups[date].append(r)
    for group in groups.values():
        ep=[r for r in group if r['baseline_eligible']]
        common=[r for r in group if r['research_eligible']]
        baseline=_rank(ep,'ep_raw'); es=_rank(common,'ep_raw'); vs=_rank(common,'vol_daily',-1)
        for r in ep: r['baseline_score']=baseline[r['ts_code']]
        for r in common:
            code=r['ts_code']; r['research_ep_score']=es[code]; r['lowvol_score']=vs[code]
            r['research_score']=ep_weight*es[code]+(1-ep_weight)*vs[code]
    return sorted(rows,key=lambda r:(r['formation_date'],r['ts_code']))


def compute_model_asof(formation_date,stock_codes,prices_by_code,market_dates,*,store=None,ep_weight=.5):
    from fundamental_factors import compute_ep_asof
    from low_volatility import compute_lowvol_asof
    codes=list(stock_codes)
    ep=compute_ep_asof(formation_date,codes,store=store)
    vol=compute_lowvol_asof(formation_date,codes,prices_by_code,market_dates)
    keyed={r['ts_code']:r for r in vol}
    rows=[]
    for raw in ep:
        r=dict(raw); r['ep_valid']=r['status']=='ok' and type(r.get('ep_raw')) in (int,float) and math.isfinite(r['ep_raw'])
        r.update(keyed[r['ts_code']]); rows.append(r)
    return compose_scores(rows,ep_weight=ep_weight)

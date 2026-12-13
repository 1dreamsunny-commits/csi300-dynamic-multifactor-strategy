"""个股 60 日已实现波动率计算模块。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import math
import statistics
from bisect import bisect_right
from fundamental_factors import require_valid_date

RULES=dict(version='lowvol60_v1',window=60,ddof=1,annualization=252,
           direction='lower volatility preferred',missing='61 consecutive valid market-date adjusted closes; no filling',
           quote_filter='positive-volume finite positive open/close and same-date adjustment')


def compute_lowvol_asof(formation_date,stock_codes,prices_by_code,market_dates,*,window=60):
    formation_date=require_valid_date(formation_date)
    if type(window) is not int or window<2: raise ValueError('Window must be integer >=2')
    codes=list(stock_codes)
    if len(set(codes))!=len(codes): raise ValueError('Duplicate stock codes')
    dates=sorted(set(market_dates)); end=bisect_right(dates,formation_date)
    selected=dates[max(0,end-window-1):end]
    complete=len(selected)==window+1 and selected[-1]==formation_date
    result=[]
    for code in codes:
        values=[prices_by_code.get(code,{}).get(d) for d in selected]
        valid=complete and all(type(v) in (int,float) and math.isfinite(v) and v>0 for v in values)
        sigma=statistics.stdev([b/a-1 for a,b in zip(values,values[1:])]) if valid else None
        result.append(dict(formation_date=formation_date,ts_code=code,lowvol_valid=bool(valid),
            vol_daily=sigma,vol_annualized=sigma*math.sqrt(252) if sigma is not None else None,
            window_start=selected[0] if valid else None,window_end=formation_date if valid else None,
            return_observations=window if valid else 0,
            lowvol_missing_reason='' if valid else 'incomplete_or_invalid_market_window',lowvol_version=RULES['version']))
    return result

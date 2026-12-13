"""第二层 60 日逆波动率 10% 封顶配权与第三层 20 日影子波控股债金仓位计算模块。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import math
import statistics

BOND='511010.SH'
GOLD='518880.SH'
ETFS=(BOND,GOLD)


def capped_inverse_vol(items,cap=.10):
    if not items or len({c for c,v in items})!=len(items):
        raise ValueError('Empty or duplicate weight inputs')
    n=len(items)
    if not 0<cap<=1 or n*cap<1-1e-12:
        raise ValueError('Infeasible cap for selected count')
    if any(v is None or not math.isfinite(v) or v<=0 for c,v in items):
        return {c:1/n for c,v in items}
    raw={c:1/v for c,v in items};free=set(raw);fixed={}
    while free:
        remaining=1-sum(fixed.values());denom=sum(raw[c] for c in sorted(free))
        proposed={c:remaining*raw[c]/denom for c in sorted(free)}
        over={c for c,w in proposed.items() if w>cap+1e-12}
        if not over:
            fixed.update(proposed);break
        fixed.update({c:cap for c in over});free-=over
    assert abs(sum(fixed.values())-1)<1e-12 and max(fixed.values())<=cap+1e-12
    return fixed


def account_targets(q_map,C,safe_haven=True):
    if not math.isfinite(C) or not 0<=C<=1:raise ValueError('Invalid total stock target')
    if set(q_map)&set(ETFS):raise ValueError('ETF cannot be in equity sleeve')
    if any(not math.isfinite(q) or q<0 for q in q_map.values()) or abs(sum(q_map.values())-1)>1e-10:
        raise ValueError('Internal equity weights must sum to 1')
    result={c:C*q for c,q in q_map.items() if C*q>0}
    if safe_haven and C<1:
        result.update({BOND:(1-C)/2,GOLD:(1-C)/2})
    return result


def shadow_exposure(daily_rows,formation_date,target_vol=.15):
    rows=sorted((r for r in daily_rows if str(r['date'])<=formation_date),key=lambda r:r['date'])
    if len({r['date'] for r in rows})!=len(rows):raise ValueError('Duplicate shadow dates')
    if len(rows)<21 or str(rows[-1]['date'])!=formation_date:
        raise ValueError(f'Continuous shadow NAV lacks 21 closes ending on {formation_date}; do not replace it with current-stock history')
    values=[float(r['nav']) for r in rows[-21:]]
    if any(not math.isfinite(v) or v<=0 for v in values):raise ValueError('Invalid shadow NAV')
    returns=[b/a-1 for a,b in zip(values,values[1:])]
    sigma=statistics.stdev(returns)*math.sqrt(252)
    C=1. if sigma<=1e-15 else min(1.,max(.25,target_vol/sigma))
    return dict(C=C,sigma_ann=sigma,signal_date=formation_date,observations=20)

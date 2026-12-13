"""2026-12-04 首次模拟建仓权重与 12 月逐日净值独立复算核验脚本。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import json
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from scipy.stats import rankdata
from run_t04c_net_backtest import read_csv

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'data_audit/dyn3_asof_20261204'
DATA=ROOT/'data_live/dyn3_asof_20261204'
FD='20261204'


def main():
    evidence=json.loads((OUT/'verification.json').read_text(encoding='utf-8'))
    rows=[r for r in read_csv(OUT/'factor_panel.csv') if r['formation_date']==FD]
    selected=[r for r in read_csv(OUT/'selected_factors.csv') if r['formation_date']==FD]
    assert len(selected)==20
    codes=[r['ts_code'] for r in rows]
    ep=dict(zip(codes,(rankdata([float(r['ep_raw']) for r in rows])-.5)/len(rows)))
    mo=dict(zip(codes,(rankdata([float(r['ramom']) for r in rows])-.5)/len(rows)))
    ac={}
    groups=defaultdict(list)
    for r in rows:groups[r['comp_type']].append(r)
    for group in groups.values():
        ranks=(rankdata([float(r['neg_accrual_raw']) for r in group])-.5)/len(group)
        ac.update(zip([r['ts_code'] for r in group],ranks))
    means=[float(evidence['latest_dynamic_weights'][f'trailing_mean_ic_{k}']) for k in ['ep','acc','ramom']]
    clipped=[max(.05,v) for v in means]
    weights=[v/sum(clipped) for v in clipped]
    score_error=0.
    for r in rows:
        c=r['ts_code']
        score=weights[0]*ep[c]+weights[1]*ac[c]+weights[2]*mo[c]
        score_error=max(score_error,abs(score-float(r['score'])))
        assert r['max_available_date']<=FD
        assert math.isclose(float(r['ramom']),float(r['mom'])/(float(r['vol_daily'])*math.sqrt(252)),abs_tol=1e-12)
    assert score_error<1e-12
    chosen=[]
    counts=Counter()
    for r in sorted(rows,key=lambda r:(-float(r['score']),r['ts_code'])):
        if counts[r['l1_sector']]<4:
            chosen.append(r['ts_code']);counts[r['l1_sector']]+=1
            if len(chosen)==20:break
    assert set(chosen)=={r['ts_code'] for r in selected}
    lo,hi=0.,max(float(r['vol_daily']) for r in selected)
    for _ in range(100):
        mid=(lo+hi)/2
        if sum(min(.1,mid/float(r['vol_daily'])) for r in selected)<1:lo=mid
        else:hi=mid
    q={r['ts_code']:min(.1,hi/float(r['vol_daily'])) for r in selected}
    assert max(abs(q[r['ts_code']]-float(r['q'])) for r in selected)<1e-12
    old=read_csv(ROOT/'data_audit/dyn3_live_2026/shadow_daily.csv')
    shadow=read_csv(OUT/'shadow_daily.csv')
    assert shadow[:len(old)]==old
    tail=shadow[-21:]
    rets=[float(b['nav'])/float(a['nav'])-1 for a,b in zip(tail,tail[1:])]
    sigma=statistics.stdev(rets)*math.sqrt(252)
    C=min(1,max(.25,.15/sigma))
    assert math.isclose(C,evidence['signal']['C'],abs_tol=1e-12)
    trades=read_csv(ROOT/'data_audit/dyn3_unified_20261203/shadow_trades.csv')+read_csv(OUT/'shadow_continuation_trades.csv')
    positions=defaultdict(float)
    for t in trades:
        if t['date']<='20261130':positions[t['ts_code']]+=float(t['adjusted_units_delta'])
    cash=float(old[-1]['cash'])
    max_error=0.
    for row in shadow[len(old):]:
        d=row['date']
        for t in trades:
            if t['date']==d:
                positions[t['ts_code']]+=float(t['adjusted_units_delta'])
                n=float(t['notional']);cost=float(t['total_cost'])
                cash+=n-cost if t['side']=='SELL' else -n-cost
        bars={r['ts_code']:r for r in read_csv(DATA/f'daily_{d}.csv')}
        adj={r['ts_code']:float(r['adj_factor']) for r in read_csv(DATA/f'adj_factor_{d}.csv')}
        value=cash
        for c,units in positions.items():
            if abs(units)>1e-12:value+=units*float(bars[c]['close'])*adj[c]
        max_error=max(max_error,abs(value-float(row['nav'])))
    assert max_error<1e-10
    orders=read_csv(OUT/f'order_dyn3_{FD}.csv')
    assert len(orders)==22 and len({r['ts_code'] for r in orders})==22
    expected={c:C*w*100 for c,w in q.items()}
    expected.update({'511010.SH':(1-C)*50,'518880.SH':(1-C)*50})
    integers={c:math.floor(w) for c,w in expected.items()}
    for c in sorted(expected,key=lambda c:(-(expected[c]-integers[c]),c))[:100-sum(integers.values())]:integers[c]+=1
    for r in orders:
        assert math.isclose(expected[r['ts_code']],float(r['exact_target_pct']),abs_tol=1e-9)
        assert integers[r['ts_code']]==int(r['xueqiu_int_pct'])
    assert sum(integers.values())==100
    assert all(r['planned_execution_date']=='20261207' for r in orders)
    result=dict(status='passed',formation_date=FD,stock_count=20,eligible_count=len(rows),
        sector_counts=dict(Counter(r['l1_sector'] for r in selected)),sigma_ann=sigma,C=C,
        max_score_error=score_error,max_dec_daily_ledger_error=max_error,
        historical_shadow_prefix_unchanged=True,integer_total=sum(integers.values()),
        partial_december_excluded_from_ic=evidence['completed_month_ic_only'])
    (OUT/'independent_verification.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=True))


if __name__=='__main__':main()

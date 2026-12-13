"""2015-2018 早期退出沪市成分股条件桥接行情读取模块。"""

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
import project_paths as _project_paths

import csv
import hashlib
import json
import math
from pathlib import Path
from backtest_engine import QuoteBar
from fundamental_factors import load_market_calendar

EXITS = [('600642.SH','20170103'), ('600027.SH','20170103'), ('600376.SH','20190102')]


def bridge_factor(exact, rounded_previous, rounded_current):
    if abs(exact-rounded_previous)>.00050001 or rounded_current!=rounded_previous:
        raise ValueError('factor bridge rejected: rounded factors changed or anchor mismatched')
    return exact


def apply_local_exit_quotes(market, output_dir):
    from fundamental_factors import DEFAULT_DATA_ROOT
    root=DEFAULT_DATA_ROOT.parent
    days=sorted(load_market_calendar())
    needed_dates=set()
    anchors={}
    for c,d in EXITS:
        i=days.index(d); previous=days[i-1]
        dates,bars=market._bars[c]
        assert d not in bars and dates[-1]>=previous and previous in bars
        anchors[c,d]=previous
        needed_dates.update(days[max(0,i-5):i+1])
    tables={}; hashes={}
    for kind in ['open','close','vol','adj_factor','is_st']:
        path=root/f'{kind}_sh.csv'
        hashes[str(path)]=hashlib.sha256(path.read_bytes()).hexdigest()
        with path.open(encoding='utf-8-sig',newline='') as f:
            tables[kind]={r['date'].replace('-',''):r for r in csv.DictReader(f)
                          if r['date'].replace('-','') in needed_dates}
    audit=[]
    for c,d in EXITS:
        prev=anchors[c,d]; bars=market._bars[c][1]; anchor=bars[prev]
        overlap=0
        for date in days[max(0,days.index(d)-5):days.index(d)]:
            if date not in bars: continue
            for kind,value in [('open',bars[date].raw_open),('close',bars[date].raw_close),('vol',bars[date].vol)]:
                assert abs(float(tables[kind][date][c])-value)<1e-7,(c,date,kind)
            overlap+=1
        assert overlap==5
        oldfac=float(tables['adj_factor'][prev][c]); newfac=float(tables['adj_factor'][d][c])
        fac=bridge_factor(anchor.adj_factor,oldfac,newfac)
        op,cl,vol=[float(tables[k][d][c]) for k in ['open','close','vol']]
        assert all(math.isfinite(v) and v>0 for v in [op,cl,vol,fac])
        assert float(tables['is_st'][d][c])==0
        assert .95<op/anchor.raw_close<1.05
        assert d not in market._suspended.get(c,set())
        bar=QuoteBar(d,op,cl,fac,op*fac,cl*fac,vol)
        bars[d]=bar; market._bars[c]=(sorted(bars),bars)
        inferred_limits=(round(anchor.raw_close*1.1+1e-9,2),round(anchor.raw_close*.9+1e-9,2))
        market._limits.setdefault(c,{}).setdefault(d,inferred_limits)
        audit.append(dict(ts_code=c,exit_date=d,previous_market_date=prev,raw_open=op,raw_close=cl,
                          volume=vol,exact_anchor_factor=anchor.adj_factor,legacy_factor_previous=oldfac,
                          legacy_factor_exit=newfac,overlay_factor=fac,overlap_days_verified=overlap,
                          factor_status='conditional: no corporate-action factor change over adjacent dates',
                          limit_status='inferred non-ST 10pct bounds; opening well inside bounds',
                          source='existing local wide CSV only; no network; not official exact exit factor'))
    output_dir=Path(output_dir); output_dir.mkdir(parents=True,exist_ok=True)
    payload=dict(status='conditional local reconstruction, exact exit-day factors unverified',
                 assumptions=['No factor-changing corporate event across adjacent market days when rounded factor unchanged',
                              'ordinary mature non-ST 10pct daily limits; opening well inside bounds'],
                 no_new_downloads=True,source_hashes=hashes,rows=audit)
    (output_dir/'local_exit_overlay.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding='utf-8')
    return payload

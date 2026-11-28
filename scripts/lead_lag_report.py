#!/usr/bin/env python3
"""lead-lag 时间窗分析 — 判断 edge 是「快信息(lead-lag 抢窗口)」还是「结构性(定价偏差持久)」。

职业团队做法: forward-window 分析(1h/24h/7d drift)区分 edge 类型。快信息=edge 秒级/分钟级衰减
(要抢窗口); 结构性=edge 持久到收盘(可等可重注)。

三个信号:
1. BB 追价时间(catchup_sec, bb_price_track.jsonl): BB 价多久追上 Pin 公平价。越久=定价偏差越持久。
2. CLV 按开赛前时间窗(clv_results.csv minutes_before_match): 临场 vs 远场 CLV 是否稳定。
3. EV 衰减(下注时 push_ev → 收盘 true_clv): 公平价漂移幅度。衰减小=结构性, 大=快信息。

用法:
    .venv312/bin/python scripts/lead_lag_report.py
"""
import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
STORAGE = ROOT / 'data' / 'storage'


def _bb_catchup():
    """BB 追价时间分布(bb_price_track.jsonl 的 catchup_sec)。"""
    f = STORAGE / 'bb_price_track.jsonl'
    if not f.exists():
        return None
    catch = []
    try:
        for l in open(f):
            if not l.strip():
                continue
            r = json.loads(l)
            c = r.get('catchup_sec')
            if c is not None:
                catch.append(c)
    except Exception:
        return None
    if not catch:
        return None
    catch.sort()
    bins = {'<10s': 0, '10-30s': 0, '30-60s': 0, '1-3min': 0, '3-10min': 0, '>10min(超时)': 0}
    for c in catch:
        if c < 10:
            bins['<10s'] += 1
        elif c < 30:
            bins['10-30s'] += 1
        elif c < 60:
            bins['30-60s'] += 1
        elif c < 180:
            bins['1-3min'] += 1
        elif c < 600:
            bins['3-10min'] += 1
        else:
            bins['>10min(超时)'] += 1
    caught = [c for c in catch if c < 600]
    timeout_n = len(catch) - len(caught)
    return {
        'n': len(catch),
        'timeout_n': timeout_n,
        'timeout_pct': timeout_n / len(catch) * 100,
        'caught_median': statistics.median(caught) if caught else None,
        'bins': bins,
    }


def _clv_by_window():
    """CLV 按开赛前时间窗 + EV 衰减(clv_results.csv)。"""
    f = STORAGE / 'clv_results.csv'
    if not f.exists():
        return None
    bins = defaultdict(lambda: {'n': 0, 'clv': [], 'ev': []})
    all_ev, all_clv = [], []
    for r in csv.DictReader(open(f)):
        if not r.get('true_clv_pct'):
            continue
        try:
            mb = float(r.get('minutes_before_match', '') or 0)
        except (TypeError, ValueError):
            continue
        try:
            clv = float(r['true_clv_pct'] or 0)
            ev = float(r.get('push_ev_pct') or 0)
        except (TypeError, ValueError):
            continue
        all_ev.append(ev)
        all_clv.append(clv)
        if mb < 5:
            b = '<5min'
        elif mb < 15:
            b = '5-15min'
        elif mb < 60:
            b = '15-60min'
        elif mb < 180:
            b = '1-3h'
        elif mb < 720:
            b = '3-12h'
        elif mb < 1440:
            b = '12-24h'
        else:
            b = '>24h'
        bins[b]['n'] += 1
        bins[b]['clv'].append(clv)
        bins[b]['ev'].append(ev)
    out = {}
    for b in ['<5min', '5-15min', '15-60min', '1-3h', '3-12h', '12-24h', '>24h']:
        c = bins.get(b)
        if not c or c['n'] < 5:
            continue
        mclv = statistics.median(c['clv'])
        mev = statistics.median(c['ev'])
        out[b] = {'n': c['n'], 'clv': mclv, 'ev': mev, 'decay': mev - mclv}
    if all_ev:
        mev = statistics.median(all_ev)
        mclv = statistics.median(all_clv)
        out['_total'] = {'n': len(all_ev), 'clv': mclv, 'ev': mev, 'decay': mev - mclv}
    return out


def main():
    bb = _bb_catchup()
    clv = _clv_by_window()

    print('=' * 70)
    print('lead-lag 时间窗分析 — edge 是「快信息」还是「结构性」')
    print('=' * 70)

    if bb:
        print(f'\n【1】BB 追价(采样 600s 超时判「不追 Pin」) — n={bb["n"]}')
        print(f'  {bb["timeout_pct"]:.0f}% 超时(10min 内不追 Pin, 定价偏差持久) | '
              f'能追平的 {bb["n"] - bb["timeout_n"]} 注中位 {bb["caught_median"]:.0f}s')
        print(f'  分桶: ' + '  '.join(f'{k}={v}' for k, v in bb['bins'].items()))

    if clv:
        print(f'\n【2】CLV 按开赛前时间窗:')
        print(f'  {"时间窗":<10}{"n":>6}{"中位CLV%":>10}{"中位EV%":>9}{"衰减pp":>8}')
        for b in ['<5min', '5-15min', '15-60min', '1-3h', '3-12h', '12-24h', '>24h']:
            c = clv.get(b)
            if not c:
                continue
            print(f'  {b:<10}{c["n"]:>6}{c["clv"]:>10.1f}{c["ev"]:>9.1f}{c["decay"]:>8.1f}')
        t = clv.get('_total')
        if t:
            print(f'\n【3】EV 衰减(下注时 → 收盘): 中位 EV {t["ev"]:.1f}% → CLV {t["clv"]:.1f}% '
                  f'(衰减 {t["decay"]:.1f}pp)')

    print('\n【结论】')
    if bb and clv and clv.get('_total'):
        decay = clv['_total']['decay']
        if decay < 1.0 and timeout_pct > 60:
            print('  → 结构性 edge: 公平价几乎不漂移 + BB 定价偏差持久 → 不用抢秒级窗口, 注码可更重')
        elif decay < 1.0:
            print('  → 偏结构性: EV 衰减小, 但 BB 追价较快, 部分临场快信息')
        else:
            print('  → 快信息 edge: EV 衰减大, 需抢窗口')


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""全量校准库自动拟合 — 从 calibration_wide.csv(全量 BB∩Pin 样本)拟合各盘口公平价校准表。

前提(2026-11-28 用户要求): 拟合数据必须准确有效 = 用「全量样本」(不做 ev/drop 筛选),
不能用 paper_bets(选择样本, 有选择 bias: 只在 BB>Pin 才记录, 会把选择 bias 混进去水 bias)。
calibration_wide.csv 由 build_calibration_wide.py 从 BB 快照全量 × Pin 四种去水生成,
settle 用 BB getList type=6 精确回填比分(准确)。

机制: 单个盘口(1x2/hc/ou)已结算样本 n≥400(8桶×50)才拟合; 经验分桶 + 单调约束 + 滑动平滑;
未达标的盘口保留旧表(若存在)。每天 settle 后跑(launchd 04:10), 达标自动拟合落盘。

用法:
    .venv312/bin/python scripts/fit_calibration_auto.py              # dry-run
    .venv312/bin/python scripts/fit_calibration_auto.py --save       # 落盘
"""
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import numpy as np

STORAGE = ROOT / 'data' / 'storage'
WIDE_CSV = STORAGE / 'calibration_wide.csv'
DEST = STORAGE / 'fair_calibration_prematch.json'

MIN_TOTAL = 400     # 每盘口已结算样本 ≥400(8 桶 × 50) 才拟合
MIN_BUCKET = 50     # 每桶最少样本
N_BINS = 8


def empirical_calibrate(p, y, n_bins=N_BINS):
    """分桶经验校准(与 refit_power_devig 同款): 分位数分桶 + 单调约束(PAV) + 滑动平均(窗3)。"""
    rows = sorted(zip(p, y))
    p = np.array([r[0] for r in rows])
    y = np.array([r[1] for r in rows])
    edges = list(np.percentile(p, np.linspace(0, 100, n_bins + 1)[1:-1]))
    centers, rates = [], []
    lo = 0.0
    for e in edges + [1.0 + 1e-9]:
        mask = (p >= lo) & (p < e)
        if mask.sum() >= MIN_BUCKET:
            centers.append(float(p[mask].mean()))
            rates.append(float(y[mask].mean()))
        lo = e
    if len(centers) < 3:
        return None
    centers = np.array(centers)
    rates = np.array(rates)
    for i in range(1, len(rates)):
        if rates[i] < rates[i - 1]:
            rates[i] = rates[i - 1]  # 单调不减(低概率段校准概率不能更高=方向错)
    sm = rates.copy()
    for i in range(1, len(rates) - 1):
        sm[i] = (rates[i - 1] + rates[i] + rates[i + 1]) / 3.0
    return [{"p_implied": round(float(c), 4), "p_cal": round(float(r), 4)}
            for c, r in zip(centers, sm)]


def main():
    save = '--save' in sys.argv

    # 读全量样本(只取已结算 y∈{0,1}; p_power = Power 去水概率 = 隐含)。按「运动|盘口|方向」分格。
    by_cell = defaultdict(list)
    for r in csv.DictReader(open(WIDE_CSV)):
        if r.get('y') not in ('0', '1'):
            continue
        sm = r.get('sub_market', '')
        side = r.get('side', '')
        sport = r.get('sport', '')
        if not sm or not side or not sport:
            continue
        try:
            p = float(r.get('p_power'))
            y = float(r.get('y'))
        except (TypeError, ValueError):
            continue
        if p <= 0 or p >= 1:
            continue
        # 2026-12-02 分层: 按「运动|盘口|方向」分格(去水 bias 因运动/盘口/方向而异, 不能一套标准)
        by_cell[f"{sport}|{sm}|{side}"].append((p, y))

    # 分层收缩(partial pooling): 格子(运动|盘口|方向) 向父层(盘口|方向) 收缩, 小样本运动借大样本先验
    from calibration_core import hierarchical_calibrate
    tables = hierarchical_calibrate(by_cell)

    # 读旧表(未达标格子保留)
    old = {}
    if DEST.exists():
        try:
            old = json.load(open(DEST)).get('tables', {})
        except (json.JSONDecodeError, OSError):
            old = {}

    new_tables = {}
    for cell in sorted(tables):
        table = tables[cell]
        # 🔴 方向护栏: 去水系统性高估赢率, 校准只能压概率(↓)不能抬(↑)。超半数桶抬升 → 拒绝。
        _n_raise = sum(1 for t in table if t['p_cal'] > t['p_implied'] + 0.005)
        if _n_raise >= max(2, len(table) // 2):
            print(f"[{cell}] ⚠️ {_n_raise}/{len(table)} 桶抬升概率(方向错=选择bias/噪声), 拒绝")
            continue
        new_tables[cell] = {'table': table}
        print(f"[{cell}] 拟合曲线:")
        for t in table:
            imp, cal = t['p_implied'], t['p_cal']
            arrow = '↑抬' if cal > imp + 0.005 else ('↓压' if cal < imp - 0.005 else '=')
            print(f'  隐含 {imp*100:4.0f}% → 校准 {cal*100:5.1f}% ({arrow} {(cal-imp)*100:+.1f}pp)')

    merged = dict(old)
    merged.update(new_tables)

    if save and new_tables:
        out = {'model': 'empirical_bucket_hier', 'tables': merged}
        json.dump(out, open(DEST, 'w'), ensure_ascii=False, indent=1)
        print(f'\n已保存 {len(new_tables)} 校准表(合并旧表共 {len(merged)}) -> {DEST}')
    elif not new_tables:
        print('\n无达标格子, 不产出(保持现有校准表)')


if __name__ == '__main__':
    main()

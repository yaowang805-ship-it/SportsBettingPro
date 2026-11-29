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

    # 读全量样本(只取已结算 y∈{0,1}; p_power = Power 去水概率 = 隐含)
    by_sm = defaultdict(list)
    for r in csv.DictReader(open(WIDE_CSV)):
        if r.get('y') not in ('0', '1'):
            continue
        sm = r.get('sub_market')
        side = r.get('side', '')
        try:
            p = float(r.get('p_power'))
            y = float(r.get('y'))
        except (TypeError, ValueError):
            continue
        if p <= 0 or p >= 1:
            continue
        # 2026-11-29 方向级校准: 按 (盘口|方向) 分桶, 修正方向性去水bias(客/平高估)。side=home/away/draw/over/under。
        by_sm[f"{sm}|{side}"].append((p, y))

    # 读旧表(未达标盘口保留)
    old = {}
    if DEST.exists():
        try:
            old = json.load(open(DEST)).get('tables', {})
        except (json.JSONDecodeError, OSError):
            old = {}

    new_tables = {}
    for sm in sorted(by_sm):
        rows = by_sm[sm]
        n = len(rows)
        if n < MIN_TOTAL:
            print(f"[{sm}] 已结算 n={n} < {MIN_TOTAL}, 未达标(保留旧表{'✅' if sm in old else '(无)'})")
            continue
        table = empirical_calibrate([r[0] for r in rows], [r[1] for r in rows])
        if not table:
            print(f"[{sm}] n={n} 分桶后不足, 跳过")
            continue
        print(f"[{sm}] n={n} 达标, 拟合曲线:")
        for t in table:
            imp, cal = t['p_implied'], t['p_cal']
            arrow = '↑抬' if cal > imp + 0.005 else ('↓压' if cal < imp - 0.005 else '=')
            print(f'  隐含 {imp*100:4.0f}% → 校准 {cal*100:5.1f}% ({arrow} {(cal-imp)*100:+.1f}pp)')
        # 🔴 方向护栏(2026-11-29): Power 去水系统性高估赢率, 校准只能压概率(↓压)不能抬(↑抬)。
        # 抬=选择bias/小样本噪声(03:20 hc 表中间段抬升致公平价跌破原价)。超半数桶抬升 → 拒绝拟合。
        _n_raise = sum(1 for t in table if t['p_cal'] > t['p_implied'] + 0.005)
        if _n_raise >= max(2, len(table) // 2):
            print(f"[{sm}] ⚠️ {_n_raise}/{len(table)} 桶抬升概率(方向错=选择bias/噪声), 拒绝拟合, 退回 Power 去水")
            continue
        new_tables[sm] = {'table': table}

    merged = dict(old)
    merged.update(new_tables)

    if save and new_tables:
        out = {'model': 'empirical_bucket', 'tables': merged}
        json.dump(out, open(DEST, 'w'), ensure_ascii=False, indent=1)
        print(f'\n已保存 {len(new_tables)} 盘口校准表(合并旧表共 {len(merged)} 盘口) -> {DEST}')
    elif not new_tables:
        print('\n无达标盘口, 不产出(保持现有校准表)')


if __name__ == '__main__':
    main()

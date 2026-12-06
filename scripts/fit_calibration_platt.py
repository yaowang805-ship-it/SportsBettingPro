#!/usr/bin/env python3
"""全量样本 platt 校准 — 替代分桶分层校准(分桶在概率集中方向失效)。

问题(2026-12-06 发现): fit_calibration_auto 的「分位数分桶 + 分层收缩」在概率集中方向失效。
平局(draw)的去水概率 p_power 全挤在 20-30%(中位 24.7%), 分位数桶边界塌缩到 0.16~0.30 之间,
桶内噪声大 → 拟合出锯齿曲线 → 被方向护栏拒绝 → 平局没有校准表, 4.6pp 高估一直裸奔。

职业做法: 用 logit 空间逻辑回归(platt, 2 参数)做平滑单调校准, 对任何概率分布都稳健,
不会在低概率尾部塌缩。数据用 calibration_wide.csv 全量样本(无选择 bias, 铁律)。

用法:
    .venv312/bin/python scripts/fit_calibration_platt.py              # dry-run(打印 log loss)
    .venv312/bin/python scripts/fit_calibration_platt.py --save       # 落盘 fair_calibration_prematch.json
"""
import csv
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STORAGE = ROOT / 'data' / 'storage'
WIDE_CSV = STORAGE / 'calibration_wide.csv'
DEST = STORAGE / 'fair_calibration_prematch.json'

EPS = 1e-6
MIN_N = 50          # platt 2 参数, 50 样本即可拟合(职业门槛)
BINS = np.linspace(0.03, 0.97, 48)  # 采样点(消费侧线性插值)


def logit(p):
    p = np.clip(p, EPS, 1 - EPS)
    return np.log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + np.exp(-x))


def _logloss(pts):
    if len(pts) < 30:
        return float('nan'), 0
    ll = 0.0
    for p, y in pts:
        p = max(min(p, 0.999), 0.001)
        ll += -(y * math.log(p) + (1 - y) * math.log(1 - p))
    return ll / len(pts), len(pts)


def _brier(pts):
    if len(pts) < 30:
        return float('nan')
    s = 0.0
    for p, y in pts:
        s += (p - y) ** 2
    return s / len(pts)


def _fit_platt(pts):
    """logit 空间逻辑回归: logit(p_cal) = a + b·logit(p_implied)。返回 (a, b) 或 None。"""
    if len(pts) < MIN_N:
        return None
    p = np.array([x[0] for x in pts])
    y = np.array([x[1] for x in pts])
    lr = LogisticRegression(C=1e6, max_iter=10000)
    lr.fit(logit(p).reshape(-1, 1), y)
    a = float(lr.intercept_[0])
    b = float(lr.coef_[0][0])
    # 方向护栏: b<0 表示 p_cal 随 p_implied 反单调(方向错=选择bias/噪声), 拒绝。
    # b 接近 0 表示校准无区分度(退化为常数), 也拒绝(no-op 无意义)。
    if b <= 0.01:
        return None
    return a, b


def _pred(a, b, p):
    return float(sigmoid(a + b * logit(np.array([p])))[0])


def _table(a, b):
    return [{"p_implied": round(float(x), 4), "p_cal": round(_pred(a, b, x), 4)} for x in BINS]


def main():
    save = '--save' in sys.argv

    # 读全量样本(只取已结算 y∈{0,1}; p_power = Power 去水概率)。按「运动|盘口|方向」+「盘口|方向」分格。
    by_cell = defaultdict(list)   # 运动|盘口|方向
    by_parent = defaultdict(list)  # 盘口|方向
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
        by_cell[f"{sport}|{sm}|{side}"].append((p, y))
        by_parent[f"{sm}|{side}"].append((p, y))

    # 先拟合父层(盘口|方向), 再拟合运动格子(样本够才覆盖父层)
    tables = {}
    report = []  # (key, n, ll_raw, ll_cal)

    def fit_key(key, pts):
        fit = _fit_platt(pts)
        if not fit:
            return
        a, b = fit
        tables[key] = {'table': _table(a, b)}
        ll_raw, n = _logloss(pts)
        cal_pts = [(_pred(a, b, p), y) for p, y in pts]
        ll_cal, _ = _logloss(cal_pts)
        br_raw = _brier(pts)
        br_cal = _brier(cal_pts)
        report.append((key, n, ll_raw, ll_cal))
        print(f"[{key}] n={n} a={a:+.3f} b={b:.3f} ll {ll_raw:.4f}→{ll_cal:.4f} brier {br_raw:.4f}→{br_cal:.4f}")

    # 父层
    for pk in sorted(by_parent):
        fit_key(pk, by_parent[pk])
    # 运动格子(覆盖父层)
    for ck in sorted(by_cell):
        fit_key(ck, by_cell[ck])

    # 保留旧表(未达标的格子)
    old = {}
    if DEST.exists():
        try:
            old = json.load(open(DEST)).get('tables', {})
        except (json.JSONDecodeError, OSError):
            old = {}

    merged = dict(old)
    merged.update(tables)

    if save and tables:
        out = {'model': 'platt_hier', 'tables': merged}
        json.dump(out, open(DEST, 'w'), ensure_ascii=False, indent=1)
        print(f'\n已保存 {len(tables)} 校准表(合并旧表共 {len(merged)}) -> {DEST}')
    elif not tables:
        print('\n无达标格子, 不产出')


if __name__ == '__main__':
    main()

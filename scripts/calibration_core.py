#!/usr/bin/env python3
"""分层收缩分桶校准 — 共享核心(早盘 fit_calibration_auto / 滚球 build_live_calibration 都用)。

职业做法(partial pooling / 经验贝叶斯): 不同运动、不同盘口、不同方向的去水 bias 不同, 不能
一套标准校准所有。但细格子(运动×盘口×方向)样本不足硬拟合会过拟合。正确做法 = 分桶经验校准 +
向父层(盘口×方向, 合并运动)收缩, 小样本格子借大样本先验:

    p_cal_final = α·p_cal_cell + (1-α)·p_cal_parent,  α = n_cell/(n_cell+k)

  n=0 → α=0 完全用父层; n=k → α=0.5 半收缩; n→∞ → α→1 用格子自己。
桶边界用父层分位数(全局对齐), 格子按父层边界分桶, 样本不足的桶自动落到父层 rate。

方向护栏: 去水系统性高估赢率, 校准只能压概率(↓)不能抬(↑); 超半数桶抬升 = 方向错/选择 bias,
拒绝该表(退回原始 Power 去水)。
"""
import bisect
from collections import defaultdict

import numpy as np

K_SHRINK = 400      # 收缩强度: α = n/(n+K), n=K 时半收缩(与 MIN_TOTAL=400 对齐)
N_BINS = 8
MIN_BUCKET = 50     # 父层每桶最少样本


def bucket_with_edges(p, y, edges, min_bucket):
    """按给定桶边界分桶, 返回 [(p_implied_center, rate), ...]。样本不足的桶跳过。"""
    p = np.asarray(p, dtype=float); y = np.asarray(y, dtype=float)
    out = []
    lo = 0.0
    for e in edges + [1.0 + 1e-9]:
        mask = (p >= lo) & (p < e)
        if mask.sum() >= min_bucket:
            out.append((float(p[mask].mean()), float(y[mask].mean())))
        lo = e
    return out


def monotone_smooth(table):
    """单调不减(低概率段校准概率不能更高) + 滑动平均(窗3)降噪。输入 [(center, rate), ...]。"""
    if len(table) < 3:
        return table
    centers = [t[0] for t in table]
    rates = [t[1] for t in table]
    for i in range(1, len(rates)):
        if rates[i] < rates[i - 1]:
            rates[i] = rates[i - 1]
    sm = rates[:]
    for i in range(1, len(rates) - 1):
        sm[i] = (rates[i - 1] + rates[i] + rates[i + 1]) / 3.0
    return list(zip(centers, sm))


def _rate_at(table, p_implied):
    """在 table=[(center, rate)] 里线性插值取 rate。table 按 center 升序。"""
    if not table:
        return None
    xs = [t[0] for t in table]
    ys = [t[1] for t in table]
    if p_implied <= xs[0]:
        return ys[0]
    if p_implied >= xs[-1]:
        return ys[-1]
    i = bisect.bisect_right(xs, p_implied) - 1
    x0, x1, y0, y1 = xs[i], xs[i + 1], ys[i], ys[i + 1]
    return y0 + (y1 - y0) * (p_implied - x0) / (x1 - x0)


def hierarchical_calibrate(samples_by_cell, k=K_SHRINK, n_bins=N_BINS, min_bucket=MIN_BUCKET):
    """分层收缩: 格子(运动|盘口|方向) → 父层(盘口|方向) 收缩。

    samples_by_cell: {"{sport}|{sub}|{side}": [(p_implied, y), ...]}
    返回: {"{sport}|{sub}|{side}": [{"p_implied","p_cal"},...], "{sub}|{side}": [...]}

    每个「盘口|方向」父层(合并运动)先分桶; 每「运动|盘口|方向」格子按父层桶边界分桶, 再 α 收缩。
    格子样本过少(n=0 或分桶空) → 不产运动级表(消费侧回退父层)。父层方向护栏超半桶抬升 → 拒绝。
    """
    # 父层聚合(盘口|方向)
    parent = defaultdict(list)
    for ck, rows in samples_by_cell.items():
        parts = ck.split("|")
        if len(parts) == 3:
            parent[f"{parts[1]}|{parts[2]}"].extend(rows)

    result = {}
    for pk, prow in parent.items():
        pp = np.array([r[0] for r in prow]); py = np.array([r[1] for r in prow])
        edges = list(np.percentile(pp, np.linspace(0, 100, n_bins + 1)[1:-1]))
        parent_table = monotone_smooth(bucket_with_edges(pp, py, edges, min_bucket))
        if len(parent_table) < 3:
            continue
        # 父层方向护栏: 超半桶抬升(方向错) → 拒绝整个父层
        n_raise = sum(1 for c, r in parent_table if r > c + 0.005)
        if n_raise >= max(2, len(parent_table) // 2):
            continue
        result[pk] = [{"p_implied": round(c, 4), "p_cal": round(r, 4)} for c, r in parent_table]

        # 每格子(运动)收缩
        for ck, rows in samples_by_cell.items():
            if not ck.endswith("|" + pk):
                continue
            n = len(rows)
            cp = np.array([r[0] for r in rows]); cy = np.array([r[1] for r in rows])
            cell_table = bucket_with_edges(cp, cy, edges, min_bucket=1)  # 格子桶 min_bucket=1, 缺失桶用父层
            if not cell_table:
                continue
            alpha = n / (n + k)
            final = []
            for c, pr in parent_table:
                cr = _rate_at(cell_table, c)
                if cr is None:
                    cr = pr  # 格子该桶无样本 → 完全用父层
                p_cal = alpha * cr + (1 - alpha) * pr
                final.append({"p_implied": round(c, 4), "p_cal": round(p_cal, 4)})
            result[ck] = final
    return result

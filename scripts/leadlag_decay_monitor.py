#!/usr/bin/env python3
"""lead-lag 追平时间衰减监控（2026-12-20）: 盯 BB 追价速度, 跌破生死线主动告警。

核心 edge = lead-lag（BB 滞后跟随 Pin, 抢在 BB 追上前下单）。
追平时间缩短 = BB 追价变快 = edge 变薄。监控 bb_price_track.jsonl 的 catchup_sec
（BB 价追上 Pin 校准公平价的时间）, 按天统计追平中位, 跌破生死线推钉钉。

用法: .venv312/bin/python scripts/leadlag_decay_monitor.py [--push]
launchd 每天 08:41 跑(和 leadlag_measure 错开, 用前一天落盘数据)。
"""
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
BB_TRACK = ROOT / "data" / "storage" / "bb_price_track.jsonl"

# 生死线(基于 11 月基线 ~160s 追平中位):
DEAD_LINE = 60.0     # 追平中位 <60s = lead-lag 快死, 生死告警
DECAY_LINE = 100.0   # 追平中位 <100s = 明显衰减, 衰减告警


def _daily_stats():
    """按天统计追平比例+中位。返回 [(date, n, ratio, median), ...] 升序。"""
    days = defaultdict(list)
    for line in open(BB_TRACK):
        try:
            r = json.loads(line)
        except Exception:
            continue
        ts = r.get("ts")
        c = r.get("catchup_sec")
        if not ts or c is None:
            continue
        days[time.strftime("%m-%d", time.localtime(ts))].append(c)
    out = []
    for d in sorted(days):
        cs = sorted(c for c in days[d] if c < 600)
        n = len(days[d])
        ratio = len(cs) / n * 100 if n else 0
        med = cs[len(cs) // 2] if cs else 600
        out.append((d, n, ratio, med))
    return out


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true", help="推钉钉告警")
    args = ap.parse_args()
    if not BB_TRACK.exists():
        print("[leadlag-monitor] bb_price_track.jsonl 不存在")
        return
    stats = _daily_stats()
    if len(stats) < 3:
        print(f"[leadlag-monitor] 数据不足({len(stats)}天)")
        return
    # 最近3天追平中位
    recent = stats[-3:]
    meds = [m for _, _, _, m in recent]
    ratios = [r for _, _, r, _ in recent]
    last_med = meds[-1]
    last_ratio = ratios[-1]
    print(f"[leadlag-monitor] 最近3天: {recent}")
    print(f"  最新追平中位={last_med:.0f}s 追平比例={last_ratio:.0f}%")

    # 生死线判定
    if last_med < DEAD_LINE:
        level = "dead"
        title = "🔴🔴 lead-lag 生死告警"
        body = (f"追平中位 {last_med:.0f}s 跌破生死线 {DEAD_LINE:.0f}s\n"
                f"BB 追价已追上 Pin, lead-lag edge 基本死亡, 建议停投滚球")
    elif last_med < DECAY_LINE:
        level = "decay"
        title = "🟠 lead-lag 衰减告警"
        body = (f"追平中位 {last_med:.0f}s 跌破 {DECAY_LINE:.0f}s\n"
                f"BB 追价显著加速, lead-lag edge 持续衰减, 注意降注")
    else:
        level = "ok"
        title = ""
        body = ""
    if level == "ok":
        print("[leadlag-monitor] ✅ 正常(追平中位仍充足)")
        return
    print(f"[leadlag-monitor] {level}: {body}")
    if args.push:
        from config.settings import send_dingtalk
        send_dingtalk(title, body)
        print("  已推钉钉告警")


if __name__ == "__main__":
    main()

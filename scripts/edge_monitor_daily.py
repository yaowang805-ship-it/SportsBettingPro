#!/usr/bin/env python3
"""每日 edge 监控（P0, 2026-12-17）: 把 edge 维护从「人工驱动」变「系统自驱动」。

每天自动:
1. 早盘 CLV(clv_results.csv true_clv_pct, 去水收盘口径) + 实盘 ROI, 按方向聚合
2. 滚球实盘 ROI 按方向聚合(滚球无收盘 CLV, 用实盘 ROI + 胜率)
3. 判定: CLV正+ROI正=真edge(该加) / CLV负+ROI负=假edge(该撤) / 矛盾=观察
4. 推钉钉日报 + 落盘 edge_monitor.json 供后续自动撤/加权

用法: .venv312/bin/python scripts/edge_monitor_daily.py [--days 14] [--push]
"""
import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DATA = ROOT / "data" / "storage"

PREM_SRC = ("ws_scan", "pin_drop", "early")
LIVE_SRC = ("drop", "poll", "betfair_ws", "pin")
SPORT_CN = {"football": "足球", "basketball": "篮球", "tennis": "网球", "ice_hockey": "冰球",
            "baseball": "棒球", "american_football": "美足", "volleyball": "排球"}
SUB_CN = {"1x2": "独赢", "hc": "让球", "ou": "大小", "dc": "双机会"}


def _sport(sp):
    m = {"1": "football", "2": "ice_hockey", "3": "basketball", "5": "tennis",
         "6": "american_football", "7": "baseball", "13": "volleyball"}
    if sp is None:
        return "?"
    if isinstance(sp, int):
        return m.get(str(sp), "?")
    return m.get(str(sp), str(sp))


def _sub(sub):
    return {"handicap": "hc", "over_under": "ou", "opportunities": "1x2",
            "double_chance": "dc"}.get(sub, sub or "?")


def _dir(desig, sub):
    d = str(desig or "")
    if "大" in d or "over" in d.lower():
        return "大"
    if "小" in d or "under" in d.lower():
        return "小"
    if ("和" in d or "平" in d or "draw" in d.lower()) and "客" not in d and "主" not in d:
        return "平"
    if "客" in d or "away" in d.lower():
        return "客"
    if "主" in d or "home" in d.lower():
        return "主"
    return "其他"


def _cn(sp, sub, dr):
    return f"{SPORT_CN.get(sp, sp)}·{SUB_CN.get(sub, sub)}·{dr}"


def _load_prematch_clv(cut_ts):
    """早盘 CLV 按方向聚合: {key: {n, clv}}"""
    g = defaultdict(lambda: {"n": 0, "clv": 0.0})
    f = DATA / "clv_results.csv"
    if not f.exists():
        return g
    for r in csv.DictReader(open(f)):
        if r.get("source", "") not in PREM_SRC:
            continue
        try:
            ts = time.mktime(time.strptime(r.get("push_time", "")[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            continue
        if ts < cut_ts:
            continue
        sp = _sport(r.get("sport")); sub = _sub(r.get("sub_market")); dr = _dir(r.get("designation"), r.get("sub_market"))
        try:
            clv = float(r.get("true_clv_pct") or 0)
        except Exception:
            continue
        k = f"{sp}|{sub}|{dr}"
        g[k]["n"] += 1
        g[k]["clv"] += clv
    return g


def _load_real_roi(cut_ts):
    """实盘 ROI 按方向+来源聚合: {key: {n, pnl, stk, won}}"""
    g = defaultdict(lambda: {"n": 0, "pnl": 0.0, "stk": 0.0, "won": 0})
    f = DATA / "real_bets.json"
    if not f.exists():
        return g
    d = json.load(open(f))
    bets = list(d.get("bets", {}).values())
    for b in bets:
        if b.get("result") is None:
            continue
        if b.get("ts", 0) < cut_ts:
            continue
        sp = _sport(b.get("sport")); sub = _sub(b.get("sub")); dr = _dir(b.get("desig"), b.get("sub"))
        src = "live" if (b.get("trigger_source") or "") in LIVE_SRC else "early"
        k = f"{sp}|{sub}|{dr}|{src}"
        g[k]["n"] += 1
        g[k]["pnl"] += b.get("profit") or 0
        g[k]["stk"] += b.get("stake") or 0
        if b.get("result") == "won":
            g[k]["won"] += 1
    return g


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--push", action="store_true", help="推钉钉")
    args = ap.parse_args()
    cut_ts = time.time() - args.days * 86400

    clv = _load_prematch_clv(cut_ts)
    roi = _load_real_roi(cut_ts)

    # 早盘: CLV + 实盘 ROI 合并判定
    true_edge, fake_edge, watch = [], [], []
    for k, c in clv.items():
        sp, sub, dr = k.split("|")
        mean_clv = c["clv"] / c["n"] if c["n"] else 0
        r = roi.get(f"{k}|early", {})
        rn = r.get("n", 0)
        rroi = r["pnl"] / r["stk"] * 100 if r.get("stk") else None
        if c["n"] < 10:
            continue
        if mean_clv > 1.0 and rn >= 5 and (rroi is None or rroi > 0):
            true_edge.append((_cn(sp, sub, dr), c["n"], mean_clv, rn, rroi))
        elif mean_clv < -1.0 and rn >= 5 and (rroi is None or rroi < 0):
            fake_edge.append((_cn(sp, sub, dr), c["n"], mean_clv, rn, rroi))
        elif mean_clv > 1.0 or (mean_clv < -1.0 and rn >= 5):
            watch.append((_cn(sp, sub, dr), c["n"], mean_clv, rn, rroi))

    # 滚球: 实盘 ROI 判定(无收盘 CLV)
    live_true, live_fake = [], []
    for k, r in roi.items():
        if not k.endswith("|live"):
            continue
        if r["n"] < 20:
            continue
        rroi = r["pnl"] / r["stk"] * 100 if r["stk"] else 0
        wr = r["won"] / r["n"] * 100
        sp, sub, dr, _ = k.split("|")
        if rroi > 5:
            live_true.append((_cn(sp, sub, dr), r["n"], rroi, wr))
        elif rroi < -5:
            live_fake.append((_cn(sp, sub, dr), r["n"], rroi, wr))

    # 实盘 ROI 200+ 复核(2026-12-20 职业标准): 样本 n≥200 时实盘 ROI 才可信, 负的自动标记撤回
    roi_200_neg = []
    for k, r in roi.items():
        if r["n"] < 200:
            continue
        rroi = r["pnl"] / r["stk"] * 100 if r["stk"] else 0
        if rroi < 0:
            sp, sub, dr, src = k.split("|")
            roi_200_neg.append((_cn(sp, sub, dr), src, r["n"], rroi))

    true_edge.sort(key=lambda x: -x[2])
    fake_edge.sort(key=lambda x: x[2])
    live_true.sort(key=lambda x: -x[2])
    live_fake.sort(key=lambda x: x[2])

    # 落盘
    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_days": args.days,
        "prematch_true_edge": [{"cell": t[0], "clv_n": t[1], "clv": round(t[2], 2), "real_n": t[3], "real_roi": round(t[4], 2) if t[4] is not None else None} for t in true_edge],
        "prematch_fake_edge": [{"cell": t[0], "clv_n": t[1], "clv": round(t[2], 2), "real_n": t[3], "real_roi": round(t[4], 2) if t[4] is not None else None} for t in fake_edge],
        "live_true_edge": [{"cell": t[0], "n": t[1], "roi": round(t[2], 2), "winrate": round(t[3], 1)} for t in live_true],
        "live_fake_edge": [{"cell": t[0], "n": t[1], "roi": round(t[2], 2), "winrate": round(t[3], 1)} for t in live_fake],
        "roi_200_neg": [{"cell": t[0], "src": t[1], "n": t[2], "roi": round(t[3], 2)} for t in roi_200_neg],
    }
    (DATA / "edge_monitor.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))

    # 打印
    print(f"[edge] 早盘真edge {len(true_edge)} / 假edge {len(fake_edge)} / 观察 {len(watch)}; 滚球真 {len(live_true)} / 假 {len(live_fake)}")
    if true_edge:
        print("\n早盘真 edge(该加):")
        for t in true_edge:
            print(f"  {t[0]}: CLV{t[2]:+.1f}%(n{t[1]}) 实盘{t[4]:+.1f}%(n{t[3]})")
    if fake_edge:
        print("\n早盘假 edge(该撤):")
        for t in fake_edge:
            print(f"  {t[0]}: CLV{t[2]:+.1f}%(n{t[1]}) 实盘{t[4]:+.1f}%(n{t[3]})")
    if live_true:
        print("\n滚球真 edge(该加):")
        for t in live_true:
            print(f"  {t[0]}: ROI{t[2]:+.1f}%(n{t[1]}) 胜率{t[3]:.0f}%")
    if live_fake:
        print("\n滚球假 edge(该撤):")
        for t in live_fake:
            print(f"  {t[0]}: ROI{t[2]:+.1f}%(n{t[1]}) 胜率{t[3]:.0f}%")
    if roi_200_neg:
        print("\n🔴🔴 实盘 n≥200 且 ROI<0(自动撤回候选):")
        for t in roi_200_neg:
            print(f"  {t[0]}({t[1]}): 实盘ROI{t[3]:+.1f}%(n{t[2]})")

    if args.push and (true_edge or fake_edge or live_true or live_fake or roi_200_neg):
        body = f"**每日 edge 监控(近{args.days}天)**\n\n"
        if true_edge:
            body += "🟢 早盘真 edge(该加):\n" + "\n".join(f"- {t[0]}: CLV{t[2]:+.1f}% 实盘{t[4]:+.1f}%" for t in true_edge) + "\n\n"
        if fake_edge:
            body += "🔴 早盘假 edge(该撤):\n" + "\n".join(f"- {t[0]}: CLV{t[2]:+.1f}% 实盘{t[4]:+.1f}%" for t in fake_edge) + "\n\n"
        if live_true:
            body += "🟢 滚球真 edge(该加):\n" + "\n".join(f"- {t[0]}: ROI{t[2]:+.1f}%(n{t[1]})" for t in live_true) + "\n\n"
        if live_fake:
            body += "🔴 滚球假 edge(该撤):\n" + "\n".join(f"- {t[0]}: ROI{t[2]:+.1f}%(n{t[1]})" for t in live_fake) + "\n\n"
        if roi_200_neg:
            body += "🔴🔴 实盘 n≥200 且 ROI<0(自动撤回):\n" + "\n".join(f"- {t[0]}({t[1]}): 实盘ROI{t[3]:+.1f}%(n{t[2]})" for t in roi_200_neg)
        from config.settings import send_dingtalk
        send_dingtalk("📊 每日 edge 监控", body)


if __name__ == "__main__":
    main()

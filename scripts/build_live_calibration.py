#!/usr/bin/env python3
"""滚球全量校准库 settle + 方向级拟合 — 修滚球公平价方向性 bias(客/平假 edge)。

背景(2026-12-01): 滚球校准缺「全量样本」。旧 calibrate_live_fair.py 用 real_bets(实盘, 选择 bias),
platt 单曲线(不分盘口/方向)。正确做法跟早盘 calibration_wide 一致: 全量滚球机会(不做 +EV 筛选,
由 pinnacle_live._record_live_cal_opp 在 ev 过滤前落盘 live_calibration_wide.csv)。

流程:
  1. settle: 用 getMatchDetail 终局比分 + 滚球口径(bsc 下注瞬间比分基准)判定 y。
  2. fit:   按「盘口|方向」(sub|side) 分桶经验校准, n≥400 才拟合, 单调约束 + 方向护栏。
  3. 产出:  fair_calibration.json (live 表, tables={sub|side: {table}})。

用法:
    .venv312/bin/python scripts/build_live_calibration.py                 # settle + 预览 fit
    .venv312/bin/python scripts/build_live_calibration.py --settle-only   # 只 settle
    .venv312/bin/python scripts/build_live_calibration.py --save          # settle + fit + 落盘
"""
import csv
import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
STORAGE = ROOT / "data" / "storage"
LIVE_CAL_CSV = STORAGE / "live_calibration_wide.csv"
LIVE_CAL_FIELDS = ["ts", "match_id", "market_id", "option_type", "sport", "home", "away",
                   "sub", "direction", "line", "bsc_h", "bsc_a", "bb_odds", "fair",
                   "home_score", "away_score", "y"]
OUT_JSON = STORAGE / "fair_calibration.json"

MIN_TOTAL = 400   # 每「盘口|方向」已结算样本 ≥400 才拟合(与 fit_calibration_auto 一致)
MIN_BUCKET = 50
N_BINS = 8

_DIR_TO_SIDE = {"主": "home", "客": "away", "和": "draw", "大": "over", "小": "under"}

MIN_N = 50          # platt 2 参数, 50 样本即可拟合
BINS = np.linspace(0.03, 0.97, 48)


def _logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def _sigmoid(x):
    return 1 / (1 + np.exp(-x))


def _fit_platt(pts):
    """logit 空间逻辑回归: logit(p_cal) = a + b·logit(p_implied)。返回 (a, b) 或 None。"""
    if len(pts) < MIN_N:
        return None
    p = np.array([x[0] for x in pts])
    y = np.array([x[1] for x in pts])
    lr = LogisticRegression(C=1e6, max_iter=10000)
    lr.fit(_logit(p).reshape(-1, 1), y)
    a = float(lr.intercept_[0])
    b = float(lr.coef_[0][0])
    if b <= 0.01:  # 反单调或无区分度 → 拒绝
        return None
    return a, b


def _platt_table(a, b):
    return [{"p_implied": round(float(x), 4),
             "p_cal": round(float(_sigmoid(a + b * _logit(np.array([x]))[0])), 4)} for x in BINS]


def _live_result(sport, sub, direction, line, bsc_h, bsc_a, home, away, games_home, games_away):
    """滚球口径判定(复用 second_level_monitor._settle_paper_bets 逻辑)。返回 won/lost/push/None。"""
    # 网球: 让局/总局数用 games(局数)
    if sport == 5 and sub in ("hc_games", "ou"):
        if games_home is not None and games_away is not None:
            home, away = games_home, games_away
    if sub in ("1x2", "opportunities"):
        if direction in ("主", "home"):
            return "won" if home > away else "lost"
        if direction in ("客", "away"):
            return "won" if away > home else "lost"
        return "won" if home == away else "lost"  # 和
    if sub in ("ou", "over_under"):
        if line is None:
            return None
        total = home + away
        diff = (total - line) if direction in ("大", "over") else (line - total)
        if abs(diff) < 1e-6:
            return "push"
        return "won" if diff > 0 else "lost"
    if sub in ("hc", "handicap", "hc_games"):
        if line is None:
            return None
        hb, ab = bsc_h, bsc_a
        if direction in ("主", "home"):
            # 篮球=赛前让分(全场净胜+line); 足球/冰球=滚球让分(下注后净胜+line, bsc 基准)
            diff = ((home - away) + line) if sport == 3 else (((home - hb) + line) - (away - ab))
        else:
            diff = ((away - home) + line) if sport == 3 else (((away - ab) + line) - (home - hb))
        if abs(diff) < 1e-6:
            return "push"
        return "won" if diff > 0 else "lost"
    return None


def settle():
    """滚球全量样本回填赛果。返回 (新增结算数, 已结算总数)。"""
    from src.scrapers.bb_api_fetcher import fetch_bb_match_result, bb_rate_limited

    if not LIVE_CAL_CSV.exists():
        print("live_calibration_wide.csv 不存在, 先等 second_level_monitor 采集")
        return 0, 0
    with open(LIVE_CAL_CSV, newline="") as f:
        rows = list(csv.DictReader(f))
    now = time.time()
    pending = [r for r in rows if r.get("y") in ("", None) and r.get("ts")
               and float(r["ts"]) < now - 2 * 3600]  # 采集后 2h(足球应已完赛)
    if not pending:
        return 0, len(rows)

    detail_cache = {}
    settled = 0
    for r in pending:
        if bb_rate_limited():
            print(f"[live-cal] BB 限流冷却中, 本轮停止(已回填 {settled}), 剩余下轮继续")
            break
        mid = r.get("match_id")
        if not mid:
            continue
        if mid not in detail_cache:
            detail_cache[mid] = fetch_bb_match_result(mid)
        detail = detail_cache[mid]
        if not detail or detail.get("home_score") is None or detail.get("away_score") is None:
            continue
        try:
            sport = int(r.get("sport") or 0)
            line = float(r["line"]) if r.get("line") not in ("", None) else None
            bsc_h = int(r.get("bsc_h") or 0)
            bsc_a = int(r.get("bsc_a") or 0)
        except (TypeError, ValueError):
            continue
        result = _live_result(sport, r.get("sub"), r.get("direction"), line, bsc_h, bsc_a,
                              detail["home_score"], detail["away_score"],
                              detail.get("games_home"), detail.get("games_away"))
        if result is None:
            continue
        r["home_score"] = str(detail["home_score"])
        r["away_score"] = str(detail["away_score"])
        r["y"] = "1" if result == "won" else ("0" if result == "lost" else "")  # push 留空
        settled += 1

    with open(LIVE_CAL_CSV, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LIVE_CAL_FIELDS)
        w.writeheader()
        w.writerows(rows)
    return settled, len(rows)


def _empirical_calibrate(p, y, n_bins=N_BINS):
    """分桶经验校准 + 单调约束 + 滑动平均(与 fit_calibration_auto 同款)。"""
    rows = sorted(zip(p, y))
    p = np.array([x[0] for x in rows]); y = np.array([x[1] for x in rows])
    edges = list(np.percentile(p, np.linspace(0, 100, n_bins + 1)[1:-1]))
    centers, rates = [], []
    lo = 0.0
    for e in edges + [1.0 + 1e-9]:
        mask = (p >= lo) & (p < e)
        if mask.sum() >= MIN_BUCKET:
            centers.append(float(p[mask].mean())); rates.append(float(y[mask].mean()))
        lo = e
    if len(centers) < 3:
        return None
    centers = np.array(centers); rates = np.array(rates)
    for i in range(1, len(rates)):
        if rates[i] < rates[i - 1]:
            rates[i] = rates[i - 1]  # 单调不减
    sm = rates.copy()
    for i in range(1, len(rates) - 1):
        sm[i] = (rates[i - 1] + rates[i] + rates[i + 1]) / 3.0
    return [{"p_implied": round(float(c), 4), "p_cal": round(float(r), 4)}
            for c, r in zip(centers, sm)]


def fit(save=False):
    """platt 平滑校准(运动|盘口|方向 + 盘口|方向), 产出 fair_calibration.json (live 表)。

    2026-12-06 改: 分桶分层校准在概率集中方向塌缩失效(与早盘同病), 换成 platt(逻辑回归)。
    """
    if not LIVE_CAL_CSV.exists():
        print("live_calibration_wide.csv 不存在, 无法拟合")
        return
    by_cell = defaultdict(list)     # 运动|盘口|方向
    by_parent = defaultdict(list)   # 盘口|方向
    with open(LIVE_CAL_CSV, newline="") as f:
        for r in csv.DictReader(f):
            if r.get("y") not in ("0", "1"):
                continue
            try:
                p = 1.0 / float(r["fair"])
                y = float(r["y"])
            except (TypeError, ValueError, ZeroDivisionError):
                continue
            if p <= 0 or p >= 1:
                continue
            side = _DIR_TO_SIDE.get(r.get("direction", ""), "")
            sport = r.get("sport", "")
            sub = r.get("sub", "")
            if not side or not sport or not sub:
                continue
            by_cell[f"{sport}|{sub}|{side}"].append((p, y))
            by_parent[f"{sub}|{side}"].append((p, y))

    old = {}
    if OUT_JSON.exists():
        try:
            old = json.load(open(OUT_JSON)).get("tables", {})
        except (json.JSONDecodeError, OSError):
            old = {}

    new_tables = {}

    def fit_key(key, pts):
        fit = _fit_platt(pts)
        if not fit:
            return
        a, b = fit
        new_tables[key] = {"table": _platt_table(a, b)}
        print(f"[{key}] n={len(pts)} a={a:+.3f} b={b:.3f}")

    # 先父层(盘口|方向), 再运动格子(样本够才覆盖父层)
    for pk in sorted(by_parent):
        fit_key(pk, by_parent[pk])
    for ck in sorted(by_cell):
        fit_key(ck, by_cell[ck])

    merged = dict(old)
    merged.update(new_tables)
    if save and new_tables:
        out = {"model": "platt_hier_live", "tables": merged}
        json.dump(out, open(OUT_JSON, "w"), ensure_ascii=False, indent=1)
        print(f"\n已保存滚球校准表 -> {OUT_JSON} (新增 {len(new_tables)} 格子, 共 {len(merged)})")
    elif not new_tables:
        print("\n无达标格子, 不产出(保持现有滚球表)")


def main():
    save = "--save" in sys.argv
    settled, total = settle()
    print(f"\nsettle: 本轮回填 {settled} 行, 总样本 {total} 行")
    if "--settle-only" not in sys.argv:
        fit(save=save)


if __name__ == "__main__":
    main()

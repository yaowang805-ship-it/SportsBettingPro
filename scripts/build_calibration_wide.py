#!/usr/bin/env python3
"""全量校准库构建 — 全运动 × 全盘口(1x2/hc/ou) 的方向级去水样本(不做 ev/drop 筛选)。

目的(2026-11-17 起, 2026-11-28 扩全盘口): 区分「去水 bias」vs「选择 bias」。
原版只采 1x2(home/draw/away), 早盘 hc/ou 无校准样本 → ou 公平价高估赢率 10-19pp 却无数据拟合。
2026-11-28 扩到 hc/ou: 每场 BB∩Pin 比赛采 1x2(home/draw/away) + hc(home/away+line) + ou(over/under+line)。

数据源:
  - 公平价: Pinnacle(pinnacle_fair_price 的 _raw 原始价 → 自己算四种去水)
  - 赛果:   BB getList type=6(fetch_bb_scores 的 id_map, 按 bb_match_id 精确匹配)

用法:
    .venv312/bin/python scripts/build_calibration_wide.py              # 落盘/追加当前 BB 全量比赛
    .venv312/bin/python scripts/build_calibration_wide.py --settle     # 回填已开赛且无结果的行

字段: bb_match_id,sport,league,home,away,match_epoch,sub_market,side,line,
      pin_raw,p_power,p_shin,p_prop,p_add,home_score,away_score,y
  sub_market: 1x2/hc/ou/draw; side: 1x2=home/away, draw=draw, hc=home/away, ou=over/under;
  line: hc=主队让分(主让=负)/ou=总分线; y: 1=赢 0=输 ""=走盘(push, 不进拟合)
"""
import csv
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
STORAGE = ROOT / "data" / "storage"

BB_SNAPSHOT = STORAGE / "bb_odds_extracted.json"
WIDE_CSV = STORAGE / "calibration_wide.csv"

FIELDS = ["bb_match_id", "sport", "league", "home", "away", "match_epoch", "sub_market", "side", "line",
          "pin_raw", "p_power", "p_shin", "p_prop", "p_add",
          "home_score", "away_score", "y"]

# bb_odds_extracted 的 sport slug(下划线) → 系统 sport id(与 BB_TO_PIN 一致)
SLUG_TO_ID = {
    "football": 1, "basketball": 3, "tennis": 5, "baseball": 7,
    "american_football": 6, "ice_hockey": 2, "volleyball": 13,
    "table_tennis": 15, "pingpong": 15, "mma": 18, "boxing": 19, "badminton": 47,
}

# 运动最长时长(小时) —— 赛果回填的「比赛必已结束」保守门槛。
# 2026-12-01 修: 之前 settle 门槛 `now - match_epoch > 1h` 太短, BB ms=5 状态码漂移(进行中+已结束
# 无法区分)会把「进行中比赛」的当前比分当终局回填(铁证: NBA 回填半场 40-58 vs 赛前线 227.5)。
# 现按运动最长时长门控: 开赛后超过该时长才结算, 确保比赛真结束、比分是终局。
SPORT_MAX_DURATION_H = {
    "football": 2.5, "basketball": 2.5, "tennis": 3.0,
    "american_football": 3.5, "baseball": 3.5, "ice_hockey": 2.5,
    "volleyball": 2.5, "boxing": 1.5, "mma": 1.5, "badminton": 2.0,
}

# side → determine_result 的 designation 方向(主/客/和/大/小)
_SIDE_DESIG = {"home": "主", "away": "客", "draw": "和", "over": "大", "under": "小"}


def _is_live_line(r):
    """判断行里的 line 是否为「滚球动态线」(应剔除)。滚球线随比赛递减, 与赛前全场线口径不同,
    settle 用全场终局比分去比滚球线会系统性 over 偏多。只判主力运动 ou(阈值明确):
      足球赛前线 >=2.0(主流联赛 2.5+), <2.0 是滚球线; 篮球赛前线 >=130(低级别), <120 是滚球线。
    """
    if r.get("sub_market") != "ou":
        return False
    try:
        ln = float(r.get("line") or "")
    except (TypeError, ValueError):
        return False
    sport = r.get("sport", "")
    if sport == "football" and ln < 2.0:
        return True
    if sport == "basketball" and ln < 120:
        return True
    return False


def _devig_probs(odds_list):
    """四种去水 → 概率列表(按输入顺序)。返回 (p_power, p_shin, p_prop, p_add)。"""
    from src.scrapers.devig import devig_power, devig_shin, devig_mult, devig_additive
    return (devig_power(odds_list), devig_shin(odds_list),
            devig_mult(odds_list), devig_additive(odds_list))


def _rows_for_submarket(mid, sport_slug, league, home, away, epoch, sub, fair):
    """单个盘口的公平价(fair) → 方向级行 list。失败返回 []。"""
    if not fair or not fair.get("_raw"):
        return []
    raw = fair["_raw"]
    if sub == "1x2":
        sides = ["home", "draw", "away"] if "draw" in raw else ["home", "away"]
        line_val = ""
    elif sub == "hc":
        sides = ["home", "away"]
        line_val = fair.get("line")
        if line_val is None:
            return []
        line_val = str(line_val)
    elif sub == "ou":
        sides = ["over", "under"]
        line_val = fair.get("line")
        if line_val is None:
            return []
        line_val = str(line_val)
    else:
        return []

    odds_list = []
    for s in sides:
        o = raw.get(s)
        if not o or float(o) <= 1.0:
            return []  # 缺腿, 整盘口丢弃
        odds_list.append(float(o))

    try:
        p_pw, p_sh, p_pr, p_ad = _devig_probs(odds_list)
    except Exception:
        return []

    rows = []
    for i, s in enumerate(sides):
        # 2026-11-29 和局单独拆成 sub_market="draw"(1x2 只留主客), 便于单独拟合(和局有独特的冷门高估 bias)。
        # 注意: 去水仍用 3-way(home/draw/away) 一起算, draw 的概率是对的, 只是落盘 sub_market 分开。
        _sub = "draw" if (sub == "1x2" and s == "draw") else sub
        rows.append({
            "bb_match_id": str(mid), "sport": sport_slug, "league": league,
            "home": home, "away": away, "match_epoch": epoch,
            "sub_market": _sub, "side": s, "line": line_val,
            "pin_raw": round(odds_list[i], 4),
            "p_power": round(p_pw[i], 6), "p_shin": round(p_sh[i], 6),
            "p_prop": round(p_pr[i], 6), "p_add": round(p_ad[i], 6),
            "home_score": "", "away_score": "", "y": "",
        })
    return rows


def _extract_rows(m):
    """单个 BB 比赛 → 全盘口(1x2/hc/ou)方向级行 list。失败返回 []。"""
    sport_slug = m.get("sport", "")
    sport_id = SLUG_TO_ID.get(sport_slug)
    home = (m.get("home") or "").strip()
    away = (m.get("away") or "").strip()
    mid = m.get("id")
    if not sport_id or not home or not away or not mid:
        return []

    from src.scrapers.pinnapi_client import pinnacle_fair_price
    bt = m.get("bt")
    try:
        epoch = float(bt) / 1000.0 if bt else ""
    except (TypeError, ValueError):
        epoch = ""
    # 2026-12-01 过滤已开赛: 已开赛比赛的 line 是「滚球动态线」(随比赛递减), 不是「赛前全场线」。
    # settle 用全场终局比分去比滚球线会系统性 over 偏多(铁证: 主流联赛 J.League/MLS 滚球 line=1.5,
    # 全场进球 2.62 → over 63% 假失真)。校准库只采「未开赛」比赛(赛前线口径)。
    if epoch and epoch < time.time():
        return []
    league = m.get("league", "")

    rows = []
    # 2026-12-01 修美足 line 选错: pinnacle_fair_price 不传 target_line 时 _select_line 用 min(abs)
    # 选线, 美足 ou 选到单节总分(7~9.5)/hc 选到 ±0.5(近似平手), 与 BB 实际线(全场 43.5/让分 -7)错配。
    # 现从 BB 快照 odds_ft 读 BB 实际线作 target_line, 让 Pin 在正确口径的线里选最接近的。
    _ft = m.get("odds_ft") or {}
    for sub in ("1x2", "hc", "ou"):
        _tl = None
        if sub == "hc":
            _hl = _ft.get("handicap") or {}
            _tl = _hl.get("home_line")
        elif sub == "ou":
            _tt = _ft.get("total") or {}
            _tl = _tt.get("line")
        try:
            fair = pinnacle_fair_price(home, away, sport_id, sub, target_line=_tl, event_type="prematch")
        except Exception:
            fair = None
        rows.extend(_rows_for_submarket(mid, sport_slug, league, home, away, epoch, sub, fair))
    return rows


def _existing_ids():
    ids = set()
    if WIDE_CSV.exists():
        try:
            with open(WIDE_CSV, newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("bb_match_id"):
                        ids.add(row["bb_match_id"])
        except Exception:
            pass
    return ids


def build():
    d = json.loads(BB_SNAPSHOT.read_text())
    matches = d.get("matches", d) if isinstance(d, dict) else d
    existing = _existing_ids()
    rows = []
    for m in matches:
        mid = str(m.get("id") or "")
        if not mid or mid in existing:
            continue
        rows.extend(_extract_rows(m))
    if not rows:
        print(f"无新增比赛(BB {len(matches)} 场, 已落盘 {len(existing)} 场)")
        return
    write_header = not WIDE_CSV.exists()
    with open(WIDE_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if write_header:
            w.writeheader()
        w.writerows(rows)
    n_match = len({r["bb_match_id"] for r in rows})
    n_sub = len(rows)
    print(f"落盘 {n_sub} 行方向级样本 (新增 {n_match} 场 BB∩Pin 比赛, 含 1x2/hc/ou)")


def settle(resettle=False):
    """回填赛果: 用 getMatchDetail(按 bb_match_id 逐场拉终局比分) + determine_result 判定。

    2026-12-01 重写(修三处赛果失真, 见 [[basketball-calibration-half-score-contamination-20261201]]):
    1. 比分源 fetch_bb_scores(type=6 批量, ms 枚举把「进行中」当已结束 → 回填半场/当前比分)
       → fetch_bb_match_result(getMatchDetail, 拿终局比分 + 网球局数 games)。
    2. 判定手写 total/diff → determine_result(已正确处理网球局数/盘分、让球符号、大小球、半赢半输)。
    3. pending 门槛 now-1h → 「运动最长时长」时间窗口, 确保比赛真结束(ms 状态码漂移不可靠)。
    """
    from src.scrapers.bb_api_fetcher import fetch_bb_match_result, bb_rate_limited
    from src.monitor.result_fetcher import determine_result

    if not WIDE_CSV.exists():
        print("宽样本 CSV 不存在, 先跑 build")
        return
    with open(WIDE_CSV, newline="") as f:
        rows = list(csv.DictReader(f))

    # 清空重算: 篮球/网球历史赛果被「进行中比分/盘分vs局数」污染, 清空 y/score 重算(其 line 本身正确)。
    # 美足: line 也错(旧 build 不传 target_line 选到单节总分 6.5~9.5 / ±0.5), 清 y 不够 → 整行删除,
    #       由 build 重新采(BB 快照当前仍有 33 场美足, 新 build 传 target_line 拿对 line)。
    # 足球已验证正确, 不动。
    if resettle:
        n_clr = 0
        n_del = 0
        n_live = 0
        kept = []
        for r in rows:
            if r.get("sport") == "american_football":
                n_del += 1  # 美足 line 错(单节总分/±0.5), 需删除重建
                continue
            if _is_live_line(r):
                n_live += 1  # 滚球线样本(口径错, settle 用全场比分比滚球线会 over 偏多)
                continue
            if r.get("sport") in ("basketball", "tennis") \
                    and (r.get("y") not in ("", None) or r.get("home_score")):
                r["home_score"] = ""; r["away_score"] = ""; r["y"] = ""
                n_clr += 1
            kept.append(r)
        rows = kept
        if n_del or n_live or n_clr:
            print(f"[resettle] 删除美足 {n_del} + 滚球线 {n_live} + 清空脏赛果 {n_clr} 行 待重算")

    now = time.time()
    pending = []
    for r in rows:
        if r.get("y") not in ("", None):
            continue
        if r.get("home_score"):
            continue
        ep = r.get("match_epoch")
        if not ep:
            continue
        try:
            ep = float(ep)
        except (TypeError, ValueError):
            continue
        dur = SPORT_MAX_DURATION_H.get(r.get("sport"), 2.5) * 3600
        if now - ep < dur:
            continue  # 比赛可能仍在进行, 不结算
        pending.append(r)

    if not pending:
        print("无待回填赛果的行(已结束且无结果)")
        return

    detail_cache = {}  # bb_match_id -> detail(同一场多行方向级样本共用一次 getMatchDetail)
    settled = 0
    for r in pending:
        # 2026-12-01 限流感知: BB 对 getMatchDetail 有速率限制(首轮全量回填几百场会触发 429),
        # 检测到冷却窗口就停止本轮(不徒劳短路几千次), 剩余 pending 留待下轮/每小时 settle 继续。
        if bb_rate_limited():
            print(f"[settle] BB 限流冷却中, 本轮停止(已回填 {settled} 行), 剩余待下轮继续")
            break
        mid = r.get("bb_match_id")
        if not mid:
            continue
        if mid not in detail_cache:
            detail_cache[mid] = fetch_bb_match_result(mid)
        detail = detail_cache[mid]
        if not detail or detail.get("home_score") is None or detail.get("away_score") is None:
            continue
        # 运动校验(防跨运动 id 冲突, 对齐 settle_via_bb)
        if detail.get("sport") and r.get("sport") and detail["sport"] != r["sport"]:
            continue
        match_result = {
            "home_score": detail["home_score"],
            "away_score": detail["away_score"],
        }
        if detail.get("games_home") is not None and detail.get("games_away") is not None:
            match_result["games_home"] = detail["games_home"]
            match_result["games_away"] = detail["games_away"]
        sub = r.get("sub_market", "1x2")
        side = r.get("side", "")
        designation = _SIDE_DESIG.get(side, side)
        sub_for_bet = sub
        if sub == "draw":
            # 和局独赢盘(平局则赢) = 1x2 的 draw 方向, determine_result 无 draw 分支
            sub_for_bet = "1x2"
            designation = "和"
        bet = {
            "sport": r.get("sport", ""),
            "sub_market": sub_for_bet,
            "designation": designation,
            "line": r.get("line", ""),
        }
        try:
            result, _hs, _as, _mult = determine_result(bet, match_result)
        except Exception:
            continue
        if result in ("won", "half_won"):
            y = "1"
        elif result in ("lost", "half_lost"):
            y = "0"
        else:  # void/push → 走盘, 不进拟合(y 留空)
            y = ""
        # home_score/away_score 统一记录全场比分(detail 口径; 网球=盘分, 其余=全场得分), 与 build 一致
        r["home_score"] = str(detail["home_score"])
        r["away_score"] = str(detail["away_score"])
        r["y"] = y
        settled += 1

    with open(WIDE_CSV, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(f"回填 {settled}/{len(pending)} 行赛果 (getMatchDetail 覆盖 {len(detail_cache)} 场)")


if __name__ == "__main__":
    if "--resettle" in sys.argv:
        settle(resettle=True)
    elif "--settle" in sys.argv:
        settle()
    else:
        build()

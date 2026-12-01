"""Pinnacle 滚球(live)赔率提取 (2026-09-06 逆向)。

关键结论:
  - live 数据**不在** /live/ 端点(404), 而是嵌在 /sports/{sport_id}/matchups 里,
    用 `isLive=True` 标识。实测足球(sportId=29) 15816 场里 295 场 live。
  - live 赔率在 /leagues/{league_id}/markets/straight, 与 pre-match 同端点。

结构差异(与 pre-match 比):
  - matchup: isLive=True / status="started"(非"live") / liveMode="both" / periods。
  - market 的 prices 用 **designation**(home/away/draw) 而非 pre-match 的 participantId。
  - market.status = "open"/"closed"(滚球盘口可能临时关闭)。

注意: /sports/{id}/matchups 响应 ~4MB(足球), 需长超时 + 结果缓存。
"""
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36")

# 有滚球的主要运动(足球/篮球/棒球/冰球/网球/美式足球)。
# 2026-09-13 修: 旧值 12 是 CS2 电竞(非真运动, 也不在 SPORT_IDS 映射里), 误当运动拉进来;
# 美式足球正确 id 是 15(实测 Pin 有 NCAA 美足 live 10 场), 之前漏拉 → BB 美足 live 无法比价。
LIVE_SPORT_IDS = (29, 4, 3, 19, 33, 15)

# BB 盘口 (mty, pe) → 子盘口 key。mty=盘口类型码, pe=period(1001全场/1002半场)。
# 必须 (mty, pe) 双键: 上半场1x2(1005,1002) 与 全场1x2(1005,1001) 是不同盘口。
# 修正: 1011 是"角球让球"不是"让球", 旧映射错当 hc。
_MTY_PE_TO_SUB = {
    (1005, 1001): "1x2",          # 独赢(全场)
    (1000, 1001): "hc",           # 让球(全场)
    (1007, 1001): "ou",           # 大小(全场)
    (1012, 1001): "dc",           # 双机会(全场)
    (1005, 1002): "ht",           # 上半场独赢
    (1000, 1002): "ht_hc",        # 上半场让球
    (1007, 1002): "ht_ou",        # 上半场大小
    (1012, 1002): "ht_dc",        # 上半场双机会
    (1033, 1001): "htft",         # 半全场
    (1027, 1001): "btts",         # 双边进球
    (1008, 1001): "oe",           # 单双
    (1099, 1001): "correct_score",  # 正确比分(全场)
    (1100, 1002): "correct_score_ht",  # 上半场正确比分
    (1103, 1002): "exact_goals_ht",  # 上半场精确进球
    (1101, 1001): "total_goals",  # 总进球区间
    (1018, 1001): "winning_margin",  # 净胜球
    (1009, 1001): "corner_1x2",   # 角球独赢
    (1010, 1001): "corner_ou",    # 角球大小
    (1011, 1001): "corner_hc",    # 角球让球
    # ── 非足球运动(2026-09-22 补: 之前只扩抓取没扩提取, 非足球盘口全空) ──
    # mty = sport_id*1000 + 市场码, 但各运动市场码不同, 实测逆向。
    # 网球: 独赢(5001)/让盘(5004)按盘数(sets)结算, 让局(5002)/总局数(5003)按局数(games)结算。
    # 2026-09-28 只补让局(5002→hc_games)/总局数(5003→ou); 让盘(5004)仍不采(早盘按盘数, 与滚球局数口径待对齐)。
    # 2026-09-27 修 mty 对调 bug: 旧映射把篮球独赢/让分、棒球独赢/让分写反(篮球独赢3004写成3002、
    # 棒球独赢7003写成7001), 导致篮球/棒球"独赢"样本实为让分盘口(赔率1.8~2.0), edge/ROI 全错位。
    # 对照 bb_api_fetcher.MARKET_TYPES: 篮 ml=3004/hc=3002/ou=3003; 棒 ml=7003/hc=7001/ou=7002。
    (2003, 2001): "1x2",    # 冰球独赢(1X2三向, 2026-09-28 滚球换冰球时补)
    (2001, 2001): "hc",     # 冰球让球
    (2002, 2001): "ou",     # 冰球大小
    (3004, 3001): "1x2",    # 篮球独赢
    (3002, 3001): "hc",     # 篮球让分
    (3003, 3001): "ou",     # 篮球大小
    (5001, 5001): "1x2",    # 网球独赢
    (5002, 5001): "hc_games",  # 网球让局(Game Handicap, 按局数, 2026-09-28 补)
    (5003, 5001): "ou",        # 网球总局数(Total Games, 按局数, 2026-09-28 补)
    (7003, 7001): "1x2",    # 棒球独赢
    (7001, 7001): "hc",     # 棒球让分(run line)
    (7002, 7001): "ou",     # 棒球大小
    (13001, 13001): "1x2",  # 排球独赢
    (13002, 13001): "hc",   # 排球让分
    (13003, 13001): "ou",   # 排球大小
    (15001, 15001): "1x2",  # 乒乓球独赢
    (15002, 15001): "hc",   # 乒乓球让球(2026-09-27 补)
    (15003, 15001): "ou",   # 乒乓球大小(2026-09-27 补)
}
# option type(ty) → 方向(主盘口 1x2/hc/ou/dc/ht 共用; 特殊盘口 ty 不同, 不在此表)
_TY_TO_DIR = {1: "主", 2: "客", 3: "和", 4: "大", 5: "小"}

# 特殊盘口 option-type → 方向/腿(2026-09-19): 主流盘口 ty 1-5 走上面, 这些盘口 ty 码不同。
# dc/btts 有 Betfair 公平价可收; oe/总进球/净胜球 BB 有但 Betfair 无(无公平价, 不在此表——收不进观察库)。
_SUB_TY_TO_DIR = {
    "dc": {50: "主/和", 51: "主/客", 52: "客/和"},
    "btts": {8: "双方进球", 9: "非双方进球"},
    "htft": {41: "主/主", 35: "主/和", 36: "主/客", 38: "和/主", 43: "和/和",
             39: "和/客", 42: "客/主", 37: "客/和", 40: "客/客"},
}

# 结果缓存(避免每次扫描拉 4MB)
_CACHE_FILE = ROOT / "data" / "storage" / "pin_live_matchups.json"
_CACHE_TTL = 30  # 30 秒内复用(滚球赔率变动快, 不能缓存太久)

# 滚球公平价缓存(15s): 避免秒级监控每 2s 轮询时反复拉 Pin markets 触发风控
_FAIR_CACHE = {"ts": 0.0, "data": {}}
_FAIR_TTL = 15  # Pin markets 本身被 CDN 缓存 15 分钟(见 fetch_live_odds 诊断), 拉到也是旧价, 15s 复用省请求不损新鲜度
# 公平价文件缓存(跨进程共享, 45s): BB 进程每 30s 刷一次, FB 观察库进程直接复用,
# 避免 FB 每 60s 重复拉 Pin markets(60MB足球+几十联赛 markets) 引起 Pin 额外负载/带宽争抢。
_FAIR_FILE = ROOT / "data" / "storage" / "pin_live_fair_prices.json"
_FAIR_FILE_TTL = 45


def _live_reserve():
    """滚球秒级 Pin 请求走跨进程共享限速, 最高优先级(主扫描/CLV 让路)。

    2026-09-14: 之前滚球直接 SESSION.get() 不经过 pin_rate_state, 和主扫描从同一个节点
    出口 IP 抢 Pin —— 是 Cloudflare 反复封 IP 的缺口之一。这里接入共享发号, priority=live
    立即取号(几乎不等待), 但会写 next_slot 让主扫描/CLV 排队让路。
    fail-open: 任何异常都放行, 绝不阻塞滚球秒级链路。
    """
    try:
        from src.scrapers import pin_rate_state
        from src.scrapers.pinnacle_api import (
            _current_min_interval, _REQUEST_BURST_LIMIT, _REQUEST_BURST_WINDOW)
        allowed, wait, reason = pin_rate_state.reserve(
            _current_min_interval(), _REQUEST_BURST_LIMIT, _REQUEST_BURST_WINDOW,
            priority="live")
        if allowed is False:
            # 熔断/封禁冷却中: 不取号, 让请求自然失败(调用方已有回退缓存逻辑)
            return
        if wait > 0:
            time.sleep(wait)
    except Exception:
        pass  # 共享层不可用则 fail-open, 退回无协调(和之前行为一致)


def fetch_live_matchups(sport_ids=LIVE_SPORT_IDS, use_cache=True):
    """拉 /sports/{id}/matchups, 过滤 isLive=True 的比赛。

    返回 list[matchup]。每个含 id(matchupId)/league.id/participants(name)/
    status/isLive/liveMode/periods。
    """
    from src.scrapers.pinnacle_api import SESSION, API_BASE, _load_cookie
    _load_cookie()

    # 上一轮缓存(足球超时兜底用): 读出来供回退, 不因本轮某运动失败丢光其滚球机会
    prev_live = []
    if _CACHE_FILE.exists():
        try:
            data = json.loads(_CACHE_FILE.read_text())
            prev_live = data.get("live", [])
            if use_cache and time.time() - data.get("ts", 0) < _CACHE_TTL:
                return prev_live
        except Exception:
            pass

    # 足球(sportId=29)matchups ~30MB, 慢网络实测 26s; 其它运动 <1MB 秒回。
    # curl_cffi 0.16.3 的 timeout 元组(connect,read)不生效(实测报 8s), 用 float 总超时;
    # connect 15s 快速失败已全局设(pinnacle_api SESSION.CONNECTTIMEOUT_MS)。
    FOOTBALL_SID = 29
    T_FOOTBALL = 45.0  # 足球 60MB: 快 edge(172.64.145.56)实测 9.5s, 45s 留 4.7x 余量; 慢网络波动也能扛
    T_OTHER = 20.0

    live = []
    for sid in sport_ids:
        _timeout = T_FOOTBALL if sid == FOOTBALL_SID else T_OTHER
        _t0 = time.time()
        try:
            _live_reserve()
            r = SESSION.get(f"{API_BASE}/sports/{sid}/matchups", timeout=_timeout)
            _dt = time.time() - _t0
            ms = r.json()
            n = 0
            for m in ms:
                if m.get("isLive"):
                    m["_sport_id"] = sid  # 附加运动标识, 供超时回退按运动过滤
                    live.append(m)
                    n += 1
            print(f"[pin_live] sport {sid}: {n} 场 live (总 {len(ms)} matchups, {_dt:.0f}s)")
            # edge IP 静默退化探针: 足球 60MB 快 edge(172.64.145.56)实测 ~9.5s,
            # 慢网络 <30s; 超 30s 说明 edge 又退化了(请求 200 但慢, 轻端点测不出)。
            if sid == FOOTBALL_SID and _dt > 30:
                print(f"[pin_live] ⚠️ 足球 matchups 下载 {_dt:.0f}s 超阈值(30s), edge IP 可能又退化 — 见 pin-edge-ip-degraded-silent-fix-20260913")

        except Exception as e:
            print(f"[pin_live] sport {sid} 失败: {type(e).__name__} {str(e)[:60]}")
            # 足球超时 → 回退上一轮足球 live(≤30s 旧), 避免丢光足球滚球机会/阻塞整轮
            if sid == FOOTBALL_SID:
                _fb = [m for m in prev_live if m.get("_sport_id") == FOOTBALL_SID]
                if _fb:
                    live.extend(_fb)
                    print(f"[pin_live] sport {sid} 超时, 回退上一轮缓存 {len(_fb)} 场")

    try:
        _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_FILE.write_text(json.dumps({"ts": time.time(), "live": live}, ensure_ascii=False))
    except Exception:
        pass
    return live


def fetch_live_odds(live_matchups):
    """给 live matchups 拉 straight markets 赔率。

    2026-09-17 诊断(结论): /markets/straight **无参数** 被 CDN 缓存 15 分钟
    (cf-cache=HIT, cache-control: public,max-age=904, must-revalidate, 由 Pin 源站主动设置),
    且**带任何 query 参数(since/period/type/sportId/... 全试过)都返回 204 空 body**。
    since 游标增量轮询实测不生效 —— 响应里没有 `last` 字段(只有 per-market `version`,
    且 `since={version}` 及任意值都 204), 是 ps3838 付费 API 才有的机制, guest API 没有。
    → Pin 滚球公平价固有 ~15 分钟陈旧, 是 guest API 限流的数据源限制, 非代码 bug。
    已回退全量拉取(每次全量, 靠 CDN max-age 到期后 must-revalidate 每 ~15min 自刷新)。

    返回 {matchupId: [market, ...]}, market 含 type/period/status/prices(designation+price)。
    """
    from src.scrapers.pinnacle_api import SESSION, API_BASE, _load_cookie
    _load_cookie()

    # 按 league 分组, 每联赛只拉一次 markets
    live_leagues = {}
    for m in live_matchups:
        lid = m.get("league", {}).get("id")
        if lid:
            live_leagues.setdefault(lid, set()).add(m.get("id"))

    odds = {}
    for lid, mids in live_leagues.items():
        try:
            _live_reserve()
            r = SESSION.get(f"{API_BASE}/leagues/{lid}/markets/straight", timeout=30)
            mks = r.json()
            for k in mks:
                if k.get("matchupId") in mids:
                    odds.setdefault(k["matchupId"], []).append(k)
        except Exception as e:
            print(f"[pin_live] 联赛 {lid} markets 失败: {str(e)[:60]}")
    return odds


def fetch_live_fair_prices(sport_ids=LIVE_SPORT_IDS, use_file_cache=False):
    """滚球公平价: live matchups + odds → 按队名索引的 {home/away → 赔率}。

    返回 {matchupId: {"home": name, "away": name, "status", "moneyline": [dec, dec, dec]}}
    (moneyline 三列: 主/和/客, 用 Pinnacle 美式价转十进制)。供秒级监控匹配 BB matchId。
    15s 缓存: 秒级监控每 2s 轮询, 若每次都拉 Pin markets 会超风控(26 联赛×2s≈13req/s)。

    use_file_cache=True 时(仅 FB 观察库收集进程用): 复用 BB 进程刚写入的公平价文件,
    不重复拉 Pin markets。BB 秒级监控永远 use_file_cache=False(要新鲜公平价)。
    """
    # 2026-10-18 彻底停用: 旧 arcadia.pinnacle.com 滚球公平价(15min 陈旧)已由
    # pinnapi 实时公平价替代(pinnacle_fair_price, 见 match_live_bb_pin 10-17 切)。
    # 本函数只剩 legacy match_live_bb_pin 和 __main__ 手动测试调用, 不再打旧端点。
    return {}
    if time.time() - _FAIR_CACHE["ts"] < _FAIR_TTL:
        return _FAIR_CACHE["data"]
    # 文件缓存(跨进程, 仅 FB 收集进程读): 复用 BB 进程刚拉的结果, 避免重复拉 Pin markets
    if use_file_cache:
        try:
            if _FAIR_FILE.exists():
                fd = json.loads(_FAIR_FILE.read_text())
                if time.time() - fd.get("ts", 0) < _FAIR_FILE_TTL:
                    _FAIR_CACHE["ts"] = fd["ts"]
                    _FAIR_CACHE["data"] = fd["data"]
                    return fd["data"]
        except Exception:
            pass
    live = fetch_live_matchups(sport_ids)
    odds = fetch_live_odds(live)
    result = {}
    for m in live:
        # 只留主比赛(type=matchup), 跳过 special 子比赛(道具/让球/双重机会等)
        if m.get("type") != "matchup":
            continue
        mid = m.get("id")
        parts = m.get("participants", [])
        home = next((p.get("name", "") for p in parts if p.get("alignment") == "home"), "")
        away = next((p.get("name", "") for p in parts if p.get("alignment") == "away"), "")
        mks = odds.get(mid, [])
        # 只取全场(period=0): 滚球路径只比全场盘口(1x2/hc/ou), 半场(period=1)混进来会错配线
        # (2026-09-16 修: 之前不按 period 过滤, moneyline 可能取到半场, spread/total 全场半场混一 dict)
        ml = next((k for k in mks if k.get("type") == "moneyline" and k.get("status") == "open" and k.get("period") == 0), None)
        # 按 designation 排序成 [home, draw, away], 供 1x2 devig
        price_by_desig = {}
        for p in (ml.get("prices", []) if ml else []):
            price_by_desig[p.get("designation")] = p.get("price")
        ml_dec = _us_to_decimal([price_by_desig.get(d) for d in ("home", "draw", "away")])
        # maxRiskStake = 定价信心(薄盘=噪声大=假 edge)
        _max_stake = 0
        if ml:
            for lim in ml.get("limits", []):
                if lim.get("type") == "maxRiskStake":
                    _max_stake = lim.get("amount", 0)
        # spread(让球) + total(大小球) 2-way 盘口: {line(points): [dec1, dec2]}
        spreads = {}; totals = {}
        for k in mks:
            if k.get("status") != "open" or k.get("period") != 0:  # 只取全场, 防半场线混入
                continue
            t = k.get("type"); prices = k.get("prices", [])
            if len(prices) < 2:
                continue
            if t == "spread":
                spreads[prices[0].get("points")] = _us_to_decimal([p.get("price") for p in prices])
            elif t == "total":
                totals[prices[0].get("points")] = _us_to_decimal([p.get("price") for p in prices])
        result[mid] = {
            "home": home, "away": away,
            "status": m.get("status"),
            "isLive": bool(m.get("isLive")),
            "moneyline": ml_dec,  # [home, draw, away] 十进制
            "spread": spreads,    # {line: [home_dec, away_dec]}
            "total": totals,      # {line: [over_dec, under_dec]}
            "league_id": m.get("league", {}).get("id"),
            "league_name": m.get("league", {}).get("name", ""),  # 联赛名(通知展示用)
            "max_stake": _max_stake,
        }
    _FAIR_CACHE["ts"] = time.time()
    _FAIR_CACHE["data"] = result
    try:
        _FAIR_FILE.write_text(json.dumps({"ts": time.time(), "data": result}, ensure_ascii=False))
    except Exception:
        pass
    return result


_CN_NAME_CACHE = {"ts": 0.0, "data": {}}  # 早盘中文名缓存(60s TTL, 滚球不拉CMN, 从早盘数据免费拿)


def _load_cn_names():
    """从早盘 bb_odds_extracted.json 读 id→(home_cn,away_cn,league_cn) 映射(60s 缓存)。

    滚球不再单独拉 CMN(中文只做钉钉展示, 不参与比价), 中文名从早盘已抓的中文名免费补。
    """
    global _CN_NAME_CACHE
    if time.time() - _CN_NAME_CACHE["ts"] < 60:
        return _CN_NAME_CACHE["data"]
    try:
        from src.scrapers.bb_incremental_scanner import BB_EXTRACTED
        d = json.loads(BB_EXTRACTED.read_text())
        m = {}
        for x in d.get("matches", []):
            if x.get("home_cn") or x.get("away_cn"):
                m[x.get("id")] = (x.get("home_cn", ""), x.get("away_cn", ""), x.get("league_cn", ""))
        _CN_NAME_CACHE = {"ts": time.time(), "data": m}
    except Exception:
        pass
    return _CN_NAME_CACHE["data"]


# 2026-09-25 后台 CMN 中文名缓存: 滚球实时中文名(推送全中文), 后台线程每 60s 拉, 不占下单链路
import threading
_LIVE_CN_CACHE = {"ts": 0.0, "data": {}}
_LIVE_CN_LOCK = threading.Lock()


def _fetch_live_cn(sport_ids=(1, 3, 5, 7, 13, 2), platform="BB"):
    """后台拉滚球 CMN 中文名(不占下单链路), 更新 _LIVE_CN_CACHE {match_id: (home_cn, away_cn, league_cn)}。"""
    global _LIVE_CN_CACHE
    try:
        from src.betting.bb_auto_bet import read_token, _session
        from src.scrapers.bb_api_fetcher import PLATFORMS, bb_domain_candidates, persist_bb_domain
        token = read_token()
        if not token:
            return
        s = _session()
        domains = bb_domain_candidates() if platform == "BB" else [PLATFORMS.get(platform, PLATFORMS["BB"])["api_base"]]

        def _fetch(sid):
            for dom in domains:
                try:
                    r = s.post(f"{dom}/v1/match/getList",
                               json={"sportId": sid, "type": 1, "current": 1, "pageSize": 50,
                                     "isPC": True, "languageType": "CMN"},
                               headers={"Content-Type": "application/json", "user-token": token,
                                        "User-Agent": _UA}, timeout=15, verify=False)
                except Exception:
                    continue
                if r.status_code == 403:
                    continue
                d = r.json()
                if d.get("code") != 0:
                    return []
                if platform == "BB":
                    persist_bb_domain(dom)
                return (d.get("data") or {}).get("records") or []
            return []

        from concurrent.futures import ThreadPoolExecutor
        m = {}
        with ThreadPoolExecutor(max_workers=len(sport_ids)) as ex:
            for rec_list in ex.map(_fetch, sport_ids):
                for rec in rec_list:
                    ts = rec.get("ts") or []
                    if len(ts) < 2:
                        continue
                    m[int(rec.get("id"))] = (ts[0].get("na", ""), ts[1].get("na", ""), "")
        with _LIVE_CN_LOCK:
            _LIVE_CN_CACHE = {"ts": time.time(), "data": m}
    except Exception:
        pass


def start_cn_prefetch(interval=60.0, sport_ids=(1, 3, 5, 7, 13, 2), platform="BB"):
    """启动后台 CMN 中文名预取线程(推送全中文, 2026-09-25)。"""
    def _loop():
        while True:
            try:
                _fetch_live_cn(sport_ids, platform)
            except Exception:
                pass
            time.sleep(interval)
    _threading.Thread(target=_loop, daemon=True, name="cn-prefetch").start()


def fetch_bb_live_matches(sport_ids=(1, 3, 5, 7, 6, 18, 19, 47, 2, 13), platform="BB"):
    """BB/FB 滚球比赛。EN 拉英文队名(直配 Pin) + 提取盘口; CMN 拉中文队名/联赛名(展示用)。

    2026-10-11: 滚球扩展到 Pin∩BB 全部 10 运动(足1/篮3/网5/棒7/美足6/MMA18/拳击19/羽毛47/冰球2/排13),
    用户要求全量接入(美足/MMA/拳击/羽毛 live 场次少, 有就收, 无则空拉)。乒乓15仍排除(局级盘无全场可比价)。

    platform="BB" 用 BB 域名, "FB" 用 FB 域名(api.5c4r3.com)。两者同一账户 user-token,
    但 match_id 各自独立(FB 的比赛要用 FB 域名 getMatchDetail 结算)。
    返回 {matchId: {home_en, away_en, home_cn, away_cn, league_cn, sport, markets, mc, sc}}。
    """
    from src.betting.bb_auto_bet import read_token, _session
    from src.scrapers.bb_api_fetcher import PLATFORMS, bb_domain_candidates, persist_bb_domain, bb_rate_limited, set_bb_rate_limited
    if bb_rate_limited(platform):
        return {}  # 2026-11-06 429 限流冷却中, getList 短路(不打 BB, 治"打群架")
    token = read_token()
    if not token:
        return {}
    s = _session()
    domains = bb_domain_candidates() if platform == "BB" else [PLATFORMS.get(platform, PLATFORMS["BB"])["api_base"]]

    def _fetch(sid, lang):
        for dom in domains:
            try:
                r = s.post(f"{dom}/v1/match/getList",
                           json={"sportId": sid, "type": 1, "current": 1, "pageSize": 50,
                                 "isPC": True, "languageType": lang},
                           headers={"Content-Type": "application/json", "user-token": token,
                                    "User-Agent": _UA}, timeout=15, verify=False)
            except Exception:
                continue
            if r.status_code == 403:
                continue
            if r.status_code == 429:
                # 2026-11-07 getList 也吃 429 限流: 设全局冷却(让 getMatchDetail 等短路) + 换域名
                set_bb_rate_limited(platform)
                continue
            if r.status_code != 200:
                continue  # 500/502 等非200 → 换域名
            try:
                d = r.json()
            except Exception:
                continue  # 非 JSON(如 WAF HTML) → 换域名
            if d.get("code") != 0:
                return []
            if platform == "BB":
                persist_bb_domain(dom)
            return (d.get("data") or {}).get("records") or []
        return []

    result = {}
    # 2026-09-19 优化: EN 并发拉取(足篮), 耗时从 9s 串行降到 ~1s。
    # 2026-09-20 撤销 CMN 并发: CMN 只为钉钉中文展示, 不该占下单路径(会把 BB 拉取 1.6s 拖回 2.5-4.7s)。
    # 中文名回到「早盘快照免费补」的方式(_load_cn_names)。
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(sport_ids)) as _ex:
        _en_records = list(_ex.map(lambda _sid: (_sid, _fetch(_sid, "EN")), sport_ids))
    for sid, _en_list in _en_records:
        # 1. EN: 英文队名 + 盘口提取(英文直配 Pin 用)
        for m in _en_list:
            ts = m.get("ts") or []
            if len(ts) < 2:
                continue
            markets = []
            for mg in m.get("mg") or []:
                sub = _MTY_PE_TO_SUB.get((mg.get("mty"), mg.get("pe")))
                if not sub:
                    continue
                for mk in (mg.get("mks") or []):
                    if mk.get("ss") != 1:
                        continue
                    # 2026-11-07 修跨线套价根因: 让球/大小线必须统一成「主队让分(home-line)」约定,
                    # 否则跨线套价 → 假溢价(ev_raw 22~34%)。之前读每个 op 自己的 li: 足球让球客胜 op.li
                    # 符号反('+0.5' 应 '-0.5'), 篮球/冰球 mk.li 又无符号(丢主让/主受让方向)。
                    # hc/hc_games/ht_hc: 主 option(ty=1) 的 li 是带符号 home-line(主让=负/主受让=正);
                    # ou/ht_ou: 无主客方向, 用 mk.li(权威数值线, 四分盘拆注串只在 op.li 出现)。
                    _home_li = None
                    if sub in ("hc", "hc_games", "ht_hc"):
                        for _op in (mk.get("op") or []):
                            if _op.get("ty") == 1:
                                _home_li = _op.get("li")
                                break
                    for op in (mk.get("op") or []):
                        od = op.get("od", 0)
                        if od <= 0:
                            continue
                        _li = _home_li if _home_li is not None else mk.get("li")
                        markets.append({
                            "sub": sub, "market_id": mk.get("id"),
                            "option_type": op.get("ty"), "odds": od,
                            "line": _parse_line(_li),
                            "direction": _TY_TO_DIR.get(op.get("ty")) or _SUB_TY_TO_DIR.get(sub, {}).get(op.get("ty")),
                        })
            # 当前比分(下注瞬间比分): 滚球让球按「当前比分让球」结算要用(2026-09-13 修根因)。
            # nsg 里 pe=全场码(SCORE_PE_BY_SID) + tyg=5 是比分, sc=[主,客]。
            sc = None
            try:
                from src.scrapers.bb_api_fetcher import SCORE_PE_BY_SID
                pe_full = SCORE_PE_BY_SID.get(sid)
                if pe_full:
                    for sg in (m.get("nsg") or []):
                        if sg.get("pe") == pe_full and sg.get("tyg") == 5:
                            scv = sg.get("sc") or []
                            if len(scv) >= 2:
                                sc = [int(scv[0]), int(scv[1])]
                            break
            except Exception:
                sc = None
            result[int(m.get("id"))] = {
                "home_en": ts[0].get("na", ""), "away_en": ts[1].get("na", ""),
                "home_cn": "", "away_cn": "", "league_cn": "",
                "sport": sid, "markets": markets,
                "mc": (m.get("mc") or {}).get("s", 0),
                "sc": sc,  # [主,客] 当前比分(让球按当前比分结算用)
            }
    # 2. 中文名: 优先后台 CMN 缓存(滚球实时中文名), 兜底早盘快照, 都无则留英文
    _cn = _load_cn_names()
    with _LIVE_CN_LOCK:
        _cn_live = _LIVE_CN_CACHE["data"]
    for _mid, _info in result.items():
        if _mid in _cn_live and _cn_live[_mid][0]:
            _info["home_cn"], _info["away_cn"], _info["league_cn"] = _cn_live[_mid]
        elif _mid in _cn:
            _info["home_cn"], _info["away_cn"], _info["league_cn"] = _cn[_mid]
    return result


def _norm(name):
    """队名归一化: 小写 + 去非字母数字(空格/./FC等)。"""
    return "".join(c for c in (name or "").lower() if c.isalnum())


def _parse_line(li):
    """BB 盘口线字符串('-0.5'/'+0/0.5'/'2/2.5') → float。

    quarter-ball(含 /)取平均(2/2.5→2.25), 与早盘 parse_asian_line 同口径。
    之前返回 None 会丢线: 推送只显示"大球"不带"大几球", 且线匹配被跳过(假EV)。
    """
    if li is None:
        return None
    s = str(li)
    if "/" in s:
        try:
            parts = s.split("/")
            return (float(parts[0]) + float(parts[1])) / 2.0
        except (ValueError, IndexError):
            return None
    try:
        return float(s)
    except ValueError:
        return None


def _norm_team(name):
    """队名归一化(模糊匹配用): 小写 + 去非字母数字 + 去俱乐部前后缀 + Saint→St。"""
    import re
    # 2026-11-07 前缀归一(对齐 odds_api_io._norm_team): KK/BC/SC/CD 等, 否则篮球匹配率低
    # 2026-11-30 回滚: 之前 delegate 到 odds_api_io 全量归一化(剥年份/世代/大量前缀)太激进,
    # 致滚球 BB→Pin 错配(主方向假公平价假+EV), 实盘主从+9.4%转-8.6%。回到保守版。
    name = re.sub(r'^(KK|BC|SC|CD|CA|AC|AD|UD|RC|FC|HC|BK)\s+', '', (name or '').strip(), flags=re.I)
    n = "".join(c for c in name.lower() if c.isalnum())
    for suf in ("footballclub", "club", "cfc", "afc", "fc", "sc", "cf", "cd", "ac"):
        if n.endswith(suf) and len(n) > len(suf) + 3:
            n = n[:-len(suf)]
            break
    return n.replace("saint", "st")


def _match_score(h1, a1, h2, a2):
    """队名/球员名匹配得分: 精确/子串/rapidfuzz/交叉(主客互换)/姓名token顺序反转(网球)。"""
    import re
    from rapidfuzz import fuzz

    def clean(name):
        return re.sub(r"\([^)]*\)", "", name or "").strip()  # 去国家码 (THA)/(CHN)

    nh1, na1 = _norm_team(clean(h1)), _norm_team(clean(a1))
    nh2, na2 = _norm_team(clean(h2)), _norm_team(clean(a2))
    if nh1 == nh2 and na1 == na2:
        return 1.0

    def sub(x, y):
        return x and y and len(x) > 4 and len(y) > 4 and (x in y or y in x)
    if sub(nh1, nh2) and sub(na1, na2):
        return 0.8
    # rapidfuzz 模糊(处理拼写/别名差异)
    hs, as_ = fuzz.ratio(nh1, nh2), fuzz.ratio(na1, na2)
    if hs >= 80 and as_ >= 80:
        return 0.7
    # 交叉(主客互换)
    hs2, as2 = fuzz.ratio(nh1, na2), fuzz.ratio(na1, nh2)
    if hs2 >= 80 and as2 >= 80:
        return 0.6
    # 姓名 token 顺序反转(网球个人: "Sun Qian" vs "Qian Sun", 姓/名顺序不同)
    def toks(name):
        return sorted(re.findall(r"[a-z0-9]+", clean(name).lower()))
    t = toks(h1), toks(a1), toks(h2), toks(a2)
    if t[0] == t[2] and t[1] == t[3] and len(t[0]) >= 2 and len(t[1]) >= 2:
        return 0.5
    return 0.0


def _is_sub_market(name):
    """Pin 队名带括号(如 'Atlas (Corners)')是角球/罚牌子比赛, 跳过。"""
    return "(" in (name or "") or ")" in (name or "")


def _match_2way_line(line, d2way):
    """匹配 2-way 盘口线(spread/total)。主/客方向线符号相反, 试 line 和 -line。"""
    if not d2way:
        return None
    if line in d2way:
        return d2way[line]
    if line is not None and -line in d2way:
        return d2way[-line]
    return None


def fetch_live_opportunities(threshold=3.0, platform="BB", use_file_cache=False):
    """轮询 getList type=1 + 匹配 Pin live 公平价 → 返回 +EV 滚球机会列表。

    platform="BB"|"FB"。use_file_cache=True 时复用 BB 进程已写入的公平价文件(仅 FB 收集进程用)。
    返回 [{bb_match_id, home, away, sub, direction, bb_odds, fair, ev, market_id,
           option_type, line, pin_matchup_id, league_id, max_stake}]。
    """
    from src.scrapers.pinnapi_client import pinnacle_fair_price, _pin_cache_find_event, BB_TO_PIN
    bb = fetch_bb_live_matches(platform=platform)
    _bb_ts = time.time()  # BB 拉取时间(本次 getList 完成时刻)
    # 2026-10-17 停 Pin 官方 guest(15min 陈旧价), 改用 pinnapi 实时公平价(pinnacle_fair_price)。
    # 之前 fetch_live_fair_prices 走 arcadia.pinnacle.com 拉 15 分钟前的陈旧价 → 滚球比价基准是旧的。
    opps = []
    for bmid, b in bb.items():
        # 按英文队名匹配 pinnapi 缓存, 拿 event_id 作 pin_matchup_id(与 lag_sec/clv 对齐)
        # 2026-11-07 传 pin_sid 区分运动(队名撞车跨运动混淆)
        _ev = _pin_cache_find_event(b["home_en"], b["away_en"], pin_sid=BB_TO_PIN.get(b["sport"]))
        _eid = str(_ev.get("event_id") or _ev.get("id")) if _ev else None
        for mk in b["markets"]:
            sub = mk["sub"]; d = mk["direction"]
            if not d:
                continue
            bb_odds = mk["odds"]
            # 用 pinnapi 实时公平价(已 Shin 去水), 替代 Pin 官方原始价 + 自己 power_fair_odds
            fair = pinnacle_fair_price(b["home_en"], b["away_en"], b["sport"], sub, mk["line"], event_type='live')
            if not fair:
                continue
            if sub in ("1x2", "ht"):
                fair_p = fair.get({"主": "home", "和": "draw", "客": "away"}.get(d))
            elif sub in ("hc", "hc_games"):
                fair_p = fair.get({"主": "home", "客": "away"}.get(d))
            elif sub == "ou":
                fair_p = fair.get({"大": "over", "小": "under"}.get(d))
            else:
                continue
            if not fair_p or fair_p <= 1:
                continue
            ev = (bb_odds - fair_p) / fair_p * 100.0
            # EV 上限 12%(防临时高价假机会/数据错配): BB 滚球价远高于 Pin 多是假 edge
            if ev >= threshold and ev <= 8.0:
                opps.append({
                    "bb_match_id": bmid,
                    "home": b.get("home_cn") or b["home_en"], "away": b.get("away_cn") or b["away_en"],
                    "league_cn": b.get("league_cn", ""),
                    "sport": b["sport"],  # BB 运动 id(1足球/3篮球/5网球/7棒球/6美足), 供按运动×盘口分账
                    "sub": sub, "direction": d, "bb_odds": bb_odds, "fair": fair_p, "ev": ev, "pin_raw": fair.get("_raw"),
                    "market_id": mk["market_id"], "option_type": mk["option_type"], "line": mk["line"],
                    "pin_matchup_id": _eid, "league_id": None,
                    "max_stake": 0,
                    "sc": b.get("sc"),  # [主,客] 下注瞬间比分(让球按当前比分结算用, 2026-09-13)
                    "bb_ts": _bb_ts, "pin_ts": _bb_ts,  # BB/Pin 数据拉取时间(供推送展示数据新鲜度)
                    "platform": platform,  # BB/FB(推送时标注在哪平台投注, 2026-09-13)
                })
    return opps


# BB 滚球列表后台预取缓存(2026-09-21): 把 1.6s 的 getList 从下单链路移出, 后台每 ~2s 拉一次,
# 下单时直接读缓存(0ms)。这样 WS触发→下单 的 critical path 去掉 BB 拉取, 从 ~6s 压到 ~4.5s。
import threading as _threading
_bb_cache = {}
_bb_cache_ts = 0.0
_bb_cache_lock = _threading.Lock()
_bb_prefetch_stop = False


def _bb_prefetch_loop(interval=2.0):
    """后台预取 BB 滚球列表。失败(如 token 过期)静默跳过, 缓存保持旧值, 下次再试。"""
    global _bb_cache, _bb_cache_ts, _bb_prefetch_stop
    while not _bb_prefetch_stop:
        try:
            _bb = fetch_bb_live_matches(platform="BB")
            if _bb:
                with _bb_cache_lock:
                    _bb_cache = _bb
                    _bb_cache_ts = time.time()
        except Exception:
            pass
        time.sleep(interval)


def start_bb_prefetch(interval=2.0):
    """启动后台 BB 预取线程。返回 Thread。"""
    t = _threading.Thread(target=_bb_prefetch_loop, args=(interval,), daemon=True, name="bb-prefetch")
    t.start()
    return t


def get_bb_cached(max_age=5.0):
    """读预取的 BB 缓存(返回 (bb_data, ts))。缓存过期/为空则同步拉一次兜底。"""
    global _bb_cache, _bb_cache_ts
    with _bb_cache_lock:
        if _bb_cache and time.time() - _bb_cache_ts < max_age:
            return _bb_cache, _bb_cache_ts
    _bb = fetch_bb_live_matches(platform="BB")
    _ts = time.time()
    return _bb, _ts


# ── WS 触发现拉 BB(2026-09-22): 与 persistence 稳定期并行 ──
# 原始 WS 变动一出现就后台现拉 BB(只足球), 让 BB 价取自"sharp 动那一刻"而非"稳定确认后 2s",
# 且 persistence 确认稳定时 BB 已拉好 → 总耗时 = max(persistence 2s, BB拉取 1.6s) ≈ 2s。
_bb_fresh = {}
_bb_fresh_ts = 0.0
_bb_fresh_busy = False
_bb_fresh_lock = _threading.Lock()


def trigger_fresh_bb_fetch(sport_ids=(1,)):
    """WS 原始变动触发: 后台现拉 BB(只足球, 非足球交给预取慢周期)。幂等(拉取中则跳过)。"""
    global _bb_fresh_busy
    if _bb_fresh_busy:
        return
    _bb_fresh_busy = True

    def _do():
        global _bb_fresh, _bb_fresh_ts, _bb_fresh_busy
        try:
            _bb = fetch_bb_live_matches(sport_ids=sport_ids, platform="BB")
            with _bb_fresh_lock:
                _bb_fresh = _bb
                _bb_fresh_ts = time.time()
        except Exception:
            pass
        finally:
            _bb_fresh_busy = False

    _threading.Thread(target=_do, daemon=True, name="bb-fresh").start()


def get_bb_fresh_or_cached(max_age=5.0, wait_for_fresh=True):
    """WS 触发路径优先读"现拉"的足球 BB; 非足球从预取缓存补(非足球慢周期, 缓存够)。

    wait_for_fresh(2026-09-23): 若现拉 BB 还在进行中(getList 1.6s > persistence 0.5s), 等它完成
    (最多 3s)再返回——否则 poll 在 persistence 0.5s 时触发, 现拉 BB 还没好, 只能退回陈旧缓存,
    "同步拉 BB"白做。等现拉后 BB 价才是"sharp 动那一刻"的价。
    """
    global _bb_fresh, _bb_fresh_ts
    if wait_for_fresh:
        _deadline = time.time() + 3.0
        while _bb_fresh_busy and time.time() < _deadline:
            time.sleep(0.05)
    with _bb_fresh_lock:
        _f = _bb_fresh if (_bb_fresh and time.time() - _bb_fresh_ts < max_age) else None
        _fts = _bb_fresh_ts
    if _f is not None:
        _cached, _ = get_bb_cached(max_age=max_age)
        _merged = dict(_cached)
        _merged.update(_f)  # 新鲜足球覆盖, 非足球保留缓存
        return _merged, _fts
    return get_bb_cached(max_age=max_age)


_nonfb_poll_counter = 0  # 非足球降频计数器(2026-09-22): 非足球不需要 lead-lag 秒级, 每 15 轮匹配一次
NONFB_EVERY = 15  # 非足球公平价匹配频率: 每 15 轮(≈30s)才匹配一次非足球, 省公平价匹配任务数


# 2026-11-05 接近0延迟: drop 信号实时价(price_x/y/z)算的公平价, 供 live drop 绕开落盘缓存
# key=(bb_match_id, line, 方向), 值=去水公平价。second_level_monitor 写, _process 读。
# 2026-11-06 修: key 加 line —— drop 的 point(如 3.25)与 BB 下注线(如 3.0)不同线时不得互相覆盖
# (之前只按方向覆盖, 把「小3.25球」公平价套到「小3球」, 造出公平价<原价的假溢价)。
DROP_FRESH = {}


def _line_key(line):
    """线值归一化成可作 dict key 的浮点(0.25 步长精确可表示)。None(1x2 无盘口线)→None。"""
    if line is None:
        return None
    try:
        return round(float(line), 2)
    except (TypeError, ValueError):
        return None


def set_drop_fresh(home, away, line, direction, fair):
    """live drop 实时公平价, 按归一化队名作 key(早盘快照匹配不上时滚球列表按队名匹配, 2026-11-07)。"""
    DROP_FRESH[(_norm_team(home), _norm_team(away), _line_key(line), direction)] = (fair, time.time())


def get_drop_fresh(home, away, line, direction, max_age=5.0):
    """取 drop 实时公平价。2026-11-07 加 TTL: drop 价只在 lead-lag 窗口(默认5s)内有效,
    超时返回 None 退回 WS 缓存(有60s新鲜度检查)。否则防风控 skip 后下次 poll 下单会用到
    3~45s 前的 stale drop 价, 不是下单那一刻的实时赔率。"""
    v = DROP_FRESH.get((_norm_team(home), _norm_team(away), _line_key(line), direction))
    if not v:
        return None
    fair, ts = v
    if time.time() - ts > max_age:
        return None
    return fair


import threading
import csv as _csv

_LIVE_CAL_CSV = ROOT / "data" / "storage" / "live_calibration_wide.csv"
_LIVE_CAL_FIELDS = ["ts", "match_id", "market_id", "option_type", "sport", "home", "away",
                    "sub", "direction", "line", "bsc_h", "bsc_a", "bb_odds", "fair"]
_live_cal_lock = threading.Lock()
_live_cal_keys = None  # 惰性加载的去重 keys set


def _load_live_cal_keys():
    """从 live_calibration_wide.csv 重建去重 keys set(惰性, 进程重启后不丢去重)。"""
    global _live_cal_keys
    if _live_cal_keys is not None:
        return _live_cal_keys
    keys = set()
    if _LIVE_CAL_CSV.exists():
        try:
            with open(_LIVE_CAL_CSV, newline="") as f:
                for r in _csv.DictReader(f):
                    keys.add((r.get("match_id"), r.get("market_id"), r.get("option_type"), r.get("sub")))
        except Exception:
            pass
    _live_cal_keys = keys
    return keys


def _record_live_cal_opp(base):
    """滚球全量校准样本落盘(不管 ev, 避免 +EV 选择 bias 污染方向级校准)。

    2026-12-01: 滚球方向级校准需「全量样本」(所有可结算滚球机会), 不能用 live_paper_bets(+EV 选择,
    系统性只记 BB 高估方向, 把 BB 诱导盘混进去水 bias)。在 _process 里 ev 过滤前落盘。
    线程安全(锁) + 异常吞掉(落盘失败不影响滚球主循环) + CSV append(O(1), 不整文件重写)。
    """
    try:
        key = (str(base.get("bb_match_id") or ""), str(base.get("market_id") or ""),
               str(base.get("option_type") or ""), base.get("sub"))
        with _live_cal_lock:
            keys = _load_live_cal_keys()
            if key in keys:
                return
            keys.add(key)
            sc = base.get("sc")
            row = {
                "ts": base.get("poll_ts") or time.time(),
                "match_id": base.get("bb_match_id"),
                "market_id": base.get("market_id"),
                "option_type": base.get("option_type"),
                "sport": base.get("sport"),
                "home": base.get("home"), "away": base.get("away"),
                "sub": base.get("sub"), "direction": base.get("direction"),
                "line": base.get("line"),
                "bsc_h": sc[0] if isinstance(sc, list) and len(sc) >= 2 else "",
                "bsc_a": sc[1] if isinstance(sc, list) and len(sc) >= 2 else "",
                "bb_odds": base.get("bb_odds"), "fair": base.get("fair"),
            }
            write_header = not _LIVE_CAL_CSV.exists()
            with open(_LIVE_CAL_CSV, "a", newline="") as f:
                w = _csv.DictWriter(f, fieldnames=_LIVE_CAL_FIELDS)
                if write_header:
                    w.writeheader()
                w.writerow(row)
    except Exception:
        pass


def fetch_live_opportunities_oa(threshold=3.0, poll_ts=None, platform="BB"):
    """滚球机会: BB live + Sbobet/Betfair 公平价(替代 Pin, 2026-09-18)。

    公平价来源从 Pin(15分钟旧) 换成 odds-api.io 的 Betfair 中间价(实时, 加流动性门槛)
    + Sbobet 置信度。返回 opp 结构对齐 fetch_live_opportunities, 供 _opp_to_sig 直接复用。
    只处理主流盘口 1x2/hc/ou(带线匹配), 特殊盘口不走实盘。
    poll_ts(2026-09-23): 原始WS触发时刻, 供推送「端到端耗时(WS触发→下单完成)」; 缺省用本轮 poll 开始时间。
    platform(2026-09-24): "BB"(默认, 用BB缓存) | "FB"(FB观察库, 现拉FB比赛, 公平价同Betfair)。
    """
    from src.scrapers.odds_api_io import fair_price_bb
    from concurrent.futures import ThreadPoolExecutor
    global _nonfb_poll_counter
    _nonfb_poll_counter += 1
    _do_nonfb = (_nonfb_poll_counter % NONFB_EVERY == 0)
    _t0 = time.time()
    _poll_ts = poll_ts if poll_ts else _t0
    # 2026-09-22 读"现拉优先"的 BB: WS 触发路径用 trigger_fresh_bb_fetch 现拉的足球价(persistence并行),
    # 非足球从预取缓存补。_bb_ts 用现拉时间戳(供快照单新鲜度判断)。
    # 2026-09-24 FB 观察库: 现拉 FB 比赛(不用 BB 缓存), 公平价同样走 Betfair 中间价。
    if platform == "FB":
        bb, _bb_ts = fetch_bb_live_matches(platform="FB")
        _bb_ts = time.time()
    else:
        bb, _bb_ts = get_bb_fresh_or_cached(wait_for_fresh=False)  # 2026-09-28 去掉现拉, 直接读预取缓存

    # 收集任务(比赛×盘口)。非足球降频(2026-09-22): 非足球只每 15 轮匹配一次, 省公平价匹配任务,
    # 防 9.5s 尖峰挤占足球让球快照单(≤6s)新鲜度。非足球只收纸单攒数据, 不需要秒级。
    tasks = []
    for bmid, b in bb.items():
        if b.get("sport") != 1 and not _do_nonfb:
            continue
        for mk in b["markets"]:
            sub = mk["sub"]; d = mk["direction"]
            if not d or sub not in ("1x2", "hc", "ou", "dc", "btts", "ht", "ht_ou", "hc_games"):
                continue
            tasks.append((bmid, b, mk))

    def _process(task):
        """单个 (比赛,盘口) → 机会列表。并发执行(2026-09-20), 公平价匹配 11s→2-3s。"""
        bmid, b, mk = task
        sub = mk["sub"]; d = mk["direction"]
        bb_odds = mk["odds"]
        # 2026-11-05 dc(推导公平价) + 2026-11-06 ht系列(半场比分源缺失无法结算) 停投+停入库, 源头跳过
        if sub in ("dc", "double_chance", "ht", "ht_hc", "ht_ou"):
            return []
        # 2026-09-22 修 quarter-ball 假溢价根因: |line| 是 0.25/0.75 这类四分盘(hc/ou/ht_ou 都有,
        # 实测让球55%/大小球58%是四分盘), BB 与 Betfair 的合成口径不一致(半注挂0/半注挂0.5),
        # 线匹配算出假公平价(实测让球 EV>20% 桶 87% 是 0.25 线, 观察库让球 +13.8pp 假 edge 主因)。
        # 且结算层也无法可靠判半赢半走盘 → 与 line=0 void 同策略不采集。只采 0.5 整数倍线。
        if sub in ("hc", "hc_games", "ou", "ht_ou") and mk.get("line") is not None:
            _l = float(mk["line"])
            if abs(_l * 2 - round(_l * 2)) > 1e-6:
                return []
        # 2026-09-20 修线错配: hc/ou 必须传 BB 的具体线(target_line), 否则公平价永远选 main line,
        # 三个不同让球线(3.17/2.14/1.48)都拿同一个 main line 公平价去比 → 虚高 +37% 假溢价。
        _target_line = mk.get("line") if sub in ("hc", "hc_games", "ou", "ht_ou") else None
        # 2026-10-11 Pin 主锚: 滚球公平价切三锚共识(Pin 去水优先, Betfair 只交叉验证/兜底)
        from src.scrapers.pinnapi_client import consensus_fair_price
        res = consensus_fair_price(b.get("home_en") or b.get("home"), b.get("away_en") or b.get("away"), b["sport"], sub, target_line=_target_line, status="live",
                                   skip_betfair=True)  # 2026-11-03 修: b["home_en"] 恒 None, 英文名在 b["home"], 用 or 回退
        if not res or not res["fair"]:
            return []
        fair = res["fair"]
        if sub == "1x2":
            idx = {"主": "home", "和": "draw", "客": "away"}
        elif sub == "ht":
            idx = {"主": "home", "和": "draw", "客": "away"}  # 上半场独赢(同 1x2 三向)
        elif sub in ("hc", "hc_games"):
            idx = {"主": "home", "客": "away"}
        elif sub == "dc":
            idx = {"主/和": "1X", "客/和": "X2", "主/客": "12"}
        elif sub == "btts":
            idx = {"双方进球": "yes", "非双方进球": "no"}
        else:  # ou / ht_ou
            idx = {"大": "over", "小": "under"}
        k = idx.get(d)
        fair_p = fair.get(k)
        # 2026-11-05 fast path: drop 实时价覆盖(绕开落盘缓存, 接近0延迟)
        # 2026-11-06 修: 按 BB 下注线(mk["line"])匹配 drop 的 point, 不同线不覆盖(修「公平价<原价」根因)
        _dropf = get_drop_fresh(b.get("home_en") or b.get("home"), b.get("away_en") or b.get("away"), mk.get("line"), d)
        if _dropf and _dropf > 1:
            fair_p = _dropf
        if not fair_p or fair_p <= 1:
            return []
        # 2026-11-06 护栏: 去水公平价必应 ≥ 原价(同线); < 原价 = 线错配/去水bug, 拒单(宁缺毋滥)
        _raw_p = (fair.get("_raw") or {}).get(k)
        try:
            if _raw_p and float(_raw_p) > 1 and fair_p < float(_raw_p) - 0.01:
                return []
        except (TypeError, ValueError):
            pass
        # hc/ou 线匹配: BB 线必须 = Betfair 线(否则比的是不同线的价, 假EV)。
        # 2026-09-22 收紧 0.25→0.01: 之前 0.25 容差允许 BB线0.5 匹配 Betfair线0.25(差0.25不被拦),
        # 是假溢价的又一处漏。线是 0.5 整数倍, 正确匹配差=0, 任何差>0.01 都是错配。
        if sub in ("hc", "hc_games", "ou", "ht_ou") and mk.get("line") is not None and fair.get("line") is not None:
            if abs(float(mk["line"]) - float(fair["line"])) > 0.01:
                return []
        # 2026-11-05 补滚球校准(#6): platt 校准表把 Power 公平价映射到真胜率, 修热门 favorite-longshot 残留
        # (滚球独赢热门方向还假溢价亏损的根因)。ev 用校准值做决策, fair 保留原始 Power 价供 kelly_shrink 算 KL。
        from src.scrapers.fair_calibration import calibrated_ev
        # 2026-12-01 滚球方向级校准(传 sub_market + side); 2026-12-02 补 sport(运动层, 分层收缩校准)。
        # 滚球 sport 是数字 id(b["sport"]), 与 build_live_calibration 的 cell key 对齐。
        ev, ev_raw, fair_cal = calibrated_ev(bb_odds, fair_p, market="live", raw=_raw_p, sub_market=sub, side=k, sport=b["sport"])
        if ev is None:  # 校准表异常/缺失 → 退回原始口径
            ev = (bb_odds - fair_p) / fair_p * 100.0
            ev_raw = ev
            fair_cal = fair_p
        _conf = res.get("sbo") or res.get("confidence")
        _conf_p = _conf.get(k) if _conf else None
        _sbo_dir = 'none' if _conf_p is None else ('same' if _conf_p > fair_p else 'diff')
        # 2026-11-21 修让球线符号: mk["line"] 是「主队让分(home-line, 主让=负/主受让=正)」约定
        # (11-07 修跨线套价时统一), 但落盘/结算/推送按「投注侧线(bet-side)」约定(客胜=客队让分)。
        # 客方向不取反 → 客队受让却记成主队让分(如客胜@-48.5 实为 +48.5), 结算/展示符号全反。
        # 早盘(extract_bb_handicap away_line=-line_val)与 G04 推送(name 已按侧给)都是 bet-side,
        # 这里取反对齐, 让 downstream(determine_result 客方向 -goal_diff+line)一致。
        _line = mk["line"]
        if sub in ("hc", "hc_games") and d == "客" and _line is not None:
            try:
                _line = -float(_line)
            except (TypeError, ValueError):
                pass
        base = {
            "bb_match_id": bmid,
            "home": b.get("home_cn") or b.get("home_en") or b.get("home"),
            "away": b.get("away_cn") or b.get("away_en") or b.get("away"),
            "home_en": b.get("home_en") or b.get("home", ""),  # 2026-11-03 英文名(供 _pin_cache_find_event 匹配 Pin)
            "away_en": b.get("away_en") or b.get("away", ""),
            "league_cn": b.get("league_cn", ""),
            "sport": b["sport"],
            "sub": sub, "direction": d,
            "bb_odds": bb_odds, "fair": fair_p, "ev": round(ev, 2), "ev_raw": round(ev_raw, 2), "fair_cal": round(fair_cal, 4), "pin_raw": (fair.get("_raw") or {}).get(k),
            "market_id": mk["market_id"], "option_type": mk["option_type"], "line": _line,
            "pin_matchup_id": res.get("event_id"),
            "spread": res.get("spread"),  # 2026-09-19 流动性门槛: back-lay 价差
            "league_id": None,
            "max_stake": 0,
            "sc": b.get("sc"),
            "bb_ts": _bb_ts, "pin_ts": _bb_ts,
            "poll_ts": _poll_ts,  # 2026-09-20 poll开始时间; 2026-09-23 改原始WS触发时刻(端到端耗时)
            "platform": "BB",
        }
        # 2026-12-01 滚球全量校准样本: ev 过滤前落盘(不管 ev), 供方向级校准用全量样本(免 +EV 选择 bias)
        _record_live_cal_opp(base)
        if _sbo_dir == 'diff':
            # 2026-09-20 diff 从「跳过」改「半额投注」后, 也必须过滤 EV 上下限——
            # 之前只拦高 EV(>20% 线错配假EV), 漏了负 EV: 负 EV diff(如 -14%) 也进观察库污染统计
            # (2026-09-21 修: 补 ev < threshold 下限, 与 same 同口径)。
            if ev < threshold or ev > 8.0:
                return []
            base["sbo_confirm"] = False
            base["sbo_direction"] = "diff"
            return [base]
        if ev < threshold or ev > 8.0:
            # 2026-10-26 上限 12%→8%(8-12%桶-7.3%/12-20%桶-4.3% 低赔率热门假溢价), 对齐 LIVE_MAX_EV
            return []
        base["sbo_confirm"] = (_sbo_dir == 'same')
        base["sbo_direction"] = _sbo_dir
        return [base]

    opps = []
    if tasks:
        # 并发公平价匹配(2026-09-20): 之前串行 ~11s, 现并发 ~2-3s。线程安全: get_odds 读 WS 缓存有 _lock,
        # _events_cache/_odds_cache 是模块级 dict, 并发写是良性竞态(同值覆盖)。
        with ThreadPoolExecutor(max_workers=min(len(tasks), 16)) as ex:
            for out in ex.map(_process, tasks):
                opps.extend(out)
    _t_done = time.time()
    if tasks:
        print(f"[oa] 耗时: BB拉取{_bb_ts-_t0:.1f}s + 公平价匹配{_t_done-_bb_ts:.1f}s = 总{_t_done-_t0:.1f}s ({len(tasks)}任务)", flush=True)
    return opps


def match_live_bb_pin(platform="BB"):
    """匹配 BB/FB 滚球 ↔ Pin 滚球(英文队名), 返回 {bb_match_id: {pin_matchup_id, home, away, moneyline}}。"""
    bb = fetch_bb_live_matches(platform=platform)
    pin = fetch_live_fair_prices()
    # Pin 按 (norm_home, norm_away) 索引(精确匹配 O(1))
    pin_by_name = {}
    pin_list = []
    for mid, v in pin.items():
        pin_by_name[(_norm(v["home"]), _norm(v["away"]))] = (mid, v)
        pin_list.append((mid, v))

    def _build(bmid, b, pin_mid, pv):
        return {
            "pin_matchup_id": pin_mid,
            "home": pv["home"], "away": pv["away"],
            "home_cn": b.get("home_cn", "") or pv["home"],  # BB 中文队名(展示), 兜底 Pin 英文
            "away_cn": b.get("away_cn", "") or pv["away"],
            "moneyline": pv["moneyline"],  # [主, 和, 客] 十进制
            "spread": pv.get("spread", {}),
            "total": pv.get("total", {}),
            "league_id": pv.get("league_id"),
            "league_name": pv.get("league_name", ""),  # 联赛名(通知展示用)
            "league_cn": b.get("league_cn", "") or pv.get("league_name", ""),  # BB 中文联赛名
            "max_stake": pv.get("max_stake", 0),
            "sport": b["sport"],
            "mc": b.get("mc", 0),  # 比赛进行秒数(纯比赛时间)
            "sc": b.get("sc"),  # [主,客] 当前比分(下注瞬间, 让球按当前比分结算用)
        }

    result = {}
    for bmid, b in bb.items():
        key = (_norm(b["home_en"]), _norm(b["away_en"]))
        hit = pin_by_name.get(key)
        if hit:
            result[bmid] = _build(bmid, b, *hit)
            continue
        # 精确匹配失败 → 模糊兜底(美足全名"Nebraska Cornhuskers" vs Pin短名"Nebraska"、
        # 网球个人名"Sun Qian" vs "Qian Sun" 顺序反转)。用 _match_score(子串/rapidfuzz/token反转)。
        h1, a1 = b["home_en"], b["away_en"]
        best = None
        best_sc = 0.0
        for mid, pv in pin_list:
            sc = _match_score(h1, a1, pv["home"], pv["away"])
            if sc > best_sc:
                best_sc = sc
                best = (mid, pv)
            if sc >= 1.0:
                break
        if best and best_sc >= 0.5:
            result[bmid] = _build(bmid, b, *best)
    return result


def reverify_live_markets(pin_matchup_id, league_id, allow_closed=False):
    """下注前重拉指定联赛 markets, 返回该滚球 match 最新 {moneyline, spread, total}。

    用于滚球延迟修正: 缓存(30s)可能过期, 下单前重验 Pin 滚球价是否已漂移。返回 None=失败。
    moneyline: [home, draw, away] 十进制(无则 None); spread/total: {line: [dec1, dec2]}。

    allow_closed: 只给「下注后 CLV」路径开(closed 的最后一笔价 = 真收盘线); 下单前验价必须
    False(绝不能拿 closed 的 stale 价下单)。closed 盘口若无有效 prices 则 len 检查自然过滤, 无副作用。
    """
    from src.scrapers.pinnacle_api import SESSION, API_BASE, _load_cookie
    _load_cookie()
    try:
        _live_reserve()
        r = SESSION.get(f"{API_BASE}/leagues/{league_id}/markets/straight", timeout=30)
        mks = [k for k in r.json() if str(k.get("matchupId")) == str(pin_matchup_id)]
        result = {"moneyline": None, "spread": {}, "total": {}}
        _ok_status = ("open", "closed") if allow_closed else ("open",)
        for k in mks:
            # 只取全场(period=0): 验价/CLV 复验都只针对全场盘口, 半场线混入会错配
            if (k.get("status") not in _ok_status or k.get("period") != 0):
                continue
            t = k.get("type"); prices = k.get("prices", [])
            if t == "moneyline" and len(prices) >= 2:
                pbd = {p.get("designation"): p.get("price") for p in prices}
                if len(prices) >= 3:
                    result["moneyline"] = _us_to_decimal([pbd.get(d) for d in ("home", "draw", "away")])
                else:
                    # 2-way(网球/篮球等无和局): 只 home/away, 供 opportunities 二路 devig
                    result["moneyline"] = _us_to_decimal([pbd.get(d) for d in ("home", "away")])
            elif t == "spread" and len(prices) >= 2:
                result["spread"][prices[0].get("points")] = _us_to_decimal([p.get("price") for p in prices])
            elif t == "total" and len(prices) >= 2:
                result["total"][prices[0].get("points")] = _us_to_decimal([p.get("price") for p in prices])
        return result
    except Exception:
        return None


def _us_to_decimal(us_prices):
    """Pinnacle 美式价 → 十进制。[-119, 634, 151] → [1.84, 7.34, 2.51]"""
    out = []
    for p in us_prices:
        if p is None:
            out.append(0.0)
        elif p > 0:
            out.append(round(1 + p / 100.0, 4))
        else:
            out.append(round(1 + 100.0 / abs(p), 4))
    return out


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(ROOT))
    res = fetch_live_fair_prices()
    print(f"\n滚球公平价: {len(res)} 场")
    n_with_ml = sum(1 for v in res.values() if v["moneyline"])
    print(f"有 moneyline 赔率的: {n_with_ml} 场")
    for mid, v in list(res.items())[:5]:
        print(f"  {v['home']} vs {v['away']} | status={v['status']} ml={v['moneyline']}")

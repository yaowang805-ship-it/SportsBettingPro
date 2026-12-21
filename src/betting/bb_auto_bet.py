"""BB 体育真实下单模块（2026-09-05 逆向完成 + 实测下单成功）。

从"BB 无下单接口"到实测 code=0 下单成功, 完整链路见记忆 [[bb-order-api-reverse-20260905]]。

用法:
    from src.betting.bb_auto_bet import place_single_bet
    code, order_id, msg = place_single_bet(market_id, odds, option_type, stake=10)

下单链路:
    getList → marketId(mg.mks.id) + odds(op.od) + optionType(op.ty)
    → 实时读 user-token → POST /v1/order/bet/singlePass

错误码: code=5(参数错) / 14010(token过期) / 3015(盘口关闭) / 0(成功)
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import requests
import urllib3

urllib3.disable_warnings()

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_DOMAIN = "https://api.x-vip8.com"
FB_DOMAIN = "https://api.c7z4.com"  # FB体育真实域名(2026-09-15 从 5c4r3 改 c7z4: 5c4r3 是FB空钱包, c7z4 走中心钱包共享BB余额)
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36")

# 单场比赛最大投注额(2026-09-06 用户要求: 400)
MAX_MATCH_STAKE = 400.0
# 单盘口(含重推)最大投注额(2026-09-06 用户要求: 含重推加一起 ≤ 400)
MAX_MARKET_STAKE = 400.0
# 投注额记录文件(按比赛+盘口维度累计, 跨扫描共享)
STAKE_RECORD_FILE = ROOT / "data" / "storage" / "bet_stake_record.json"


def _load_stake_record():
    """读投注额记录 {match_id: {market_id: 累计注额}}。"""
    if STAKE_RECORD_FILE.exists():
        try:
            return json.loads(STAKE_RECORD_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save_stake_record(rec):
    STAKE_RECORD_FILE.write_text(json.dumps(rec, ensure_ascii=False))


def check_stake_limit(match_id, market_id, stake):
    """检查注额上限。返回 (是否超限, 原因)。

    单场比赛累计 ≤ 300; 单盘口(含重推)累计 ≤ 300。跨盘口可各 300。
    """
    rec = _load_stake_record()
    match_key = str(match_id)
    market_key = str(market_id)
    match_total = sum(rec.get(match_key, {}).values())
    market_total = rec.get(match_key, {}).get(market_key, 0.0)
    if match_total + stake > MAX_MATCH_STAKE:
        return False, f"单场超限(已投{match_total:.0f}+{stake:.0f}>{MAX_MATCH_STAKE:.0f})"
    if market_total + stake > MAX_MARKET_STAKE:
        return False, f"单盘口超限(已投{market_total:.0f}+{stake:.0f}>{MAX_MARKET_STAKE:.0f})"
    return True, ""


def record_stake(match_id, market_id, stake):
    """下单成功后记录投注额。"""
    rec = _load_stake_record()
    match_key = str(match_id)
    market_key = str(market_id)
    rec.setdefault(match_key, {})
    rec[match_key][market_key] = rec[match_key].get(market_key, 0.0) + stake
    _save_stake_record(rec)


# ── 同场同盘口互斥锁(2026-09-19) ──
# 根因: 早盘 auto_bet_flow 无任何去重; 滚球 market_id 去重粒度太粗(让球 home/away 同线=同一
# market_id 但不同线=不同 market_id, 拦不住不同线的对立方向)。导致「同一盘线正负都下注」
# (让球主↔客、大小 over↔under) + 「同方向多线」重复下注 → 白交双边抽水/过度暴露。
# 规则: 同一 match_id + 同一标准化盘口(sub) 只下一注, 覆盖对立方向 + 同方向多线两种情况。
SUB_RECORD_FILE = ROOT / "data" / "storage" / "bet_sub_record.json"

# 观察库命名 → BB 命名(统一 canonical sub, 早盘/滚球口径一致)
_SUB_CANON = {
    "opportunities": "1x2", "handicap": "hc", "over_under": "ou",
    "double_chance": "dc",
}


def _canonical_sub(sub):
    return _SUB_CANON.get(sub, sub)


def _load_sub_record():
    """读同场同盘口投注记录 {match_id: [sub, ...]}。"""
    try:
        if SUB_RECORD_FILE.exists():
            return json.loads(SUB_RECORD_FILE.read_text())
    except Exception:
        pass
    return {}


def check_sub_market_bet(match_id, sub_market, scope="live"):
    """同一 match + 同一标准化盘口 + 同一 scope 是否已下过注。True=已投(跳过), False=可投。

    scope: "live"(滚球)/"prematch"(早盘)。2026-10-18 滚球/早盘分开锁互不干预——之前只按 match_id,
    早盘下注会拦掉滚球同场同盘口(反过来也拦), 但两注是不同窗口的不同注。
    """
    if match_id is None:
        return False
    rec = _load_sub_record()
    sub = _canonical_sub(sub_market)
    return sub in rec.get(f"{match_id}|{scope}", [])


def record_sub_market_bet(match_id, sub_market, scope="live"):
    """下单成功后记录该场该盘口该 scope 已投(互斥锁落盘)。"""
    if match_id is None:
        return
    rec = _load_sub_record()
    key = f"{match_id}|{scope}"
    sub = _canonical_sub(sub_market)
    rec.setdefault(key, [])
    if sub not in rec[key]:
        rec[key].append(sub)
    try:
        SUB_RECORD_FILE.write_text(json.dumps(rec, ensure_ascii=False))
    except OSError:
        pass


# ── 全局投注冷却(跨进程共享) ──
# 早盘(auto_bet_flow) + 滚球(second_level_monitor)是两个独立进程, 各自有随机间隔但互不知晓,
# 可能"同一时间"各下一单, 像机器投注被风控识别。用共享时间戳文件强制全局随机间隔。
GLOBAL_BET_TS_FILE = ROOT / "data" / "storage" / "last_bet_ts.txt"
EARLY_BET_TS_FILE = ROOT / "data" / "storage" / "last_bet_ts_early.txt"
DROP_BET_TS_FILE = ROOT / "data" / "storage" / "last_bet_ts_drop.txt"  # 2026-10-24 Drop 独立冷却(与 WS 分开, 防 WS 高频下注拖慢 Drop 秒级投注)


def global_bet_cooldown(min_s=15.0, max_s=45.0, scope="live"):
    """返回还需等待的秒数(随机间隔 min~max)。跨进程读共享时间戳。

    scope: live(滚球)/early(早盘) 各自独立冷却时间戳(2026-10-18 分开: 滚球 2s 高频下单让早盘
    每次都等 20-90s → 早盘 WS 触发一轮超 60s。分开后早盘只跟早盘错开, 不被滚球拖慢)。
    下单成功后必须调 record_global_bet(scope)。
    """
    import random as _r
    _file = GLOBAL_BET_TS_FILE  # 2026-10-25 统一全局冷却(三源共享), 修复14068跨源连发
    last = 0.0
    try:
        if _file.exists():
            last = float(_file.read_text().strip() or 0)
    except Exception:
        pass
    if not last:
        return 0.0
    wait = _r.uniform(min_s, max_s)
    return max(0.0, wait - (time.time() - last))


def record_global_bet(scope="live"):
    """下单成功后记录时间戳(冷却起点)。scope: live/early 各自独立文件。"""
    _file = GLOBAL_BET_TS_FILE  # 2026-10-25 统一全局冷却(三源共享), 修复14068跨源连发
    try:
        _file.parent.mkdir(parents=True, exist_ok=True)
        _file.write_text(str(time.time()))
    except Exception:
        pass


def _read_localstorage():
    """用 applescript 读 Chrome 活动标签的 localStorage(含 user-token/st-domain)。"""
    script = ROOT / "scripts" / "get_h5_token.applescript"
    if not script.exists():
        return {}
    try:
        raw = subprocess.check_output(["osascript", str(script)], text=True, timeout=15)
        return json.loads(raw.strip())
    except Exception:
        return {}


def read_token(platform="BB"):
    """实时读 user-token(下单接口鉴权用, 有效期短, 必须下单瞬间读)。

    platform="BB": 读 .bb_token; platform="FB": 读 .fb_token(独立 token, 避免和 BB 互相覆盖)。
    顺序: token 文件(用户手动配置最新 token) > applescript(Chrome 活动标签)。
    """
    # 1. token 文件(持久化, 分平台)
    tok_file = ROOT / "data" / "storage" / (".bb_token" if platform == "BB" else ".fb_token")
    if tok_file.exists():
        tok = tok_file.read_text().strip()
        if tok and len(tok) > 30:
            return tok
    # 2026-10-09: 去掉 AppleScript 读 Chrome 兜底(会启动浏览器), 文件缺失返回空让下单失败
    return ""


def read_domain(platform="BB"):
    """读 API 域名。platform="FB" 用固定 FB 域名; BB 动态读 .bb_domain/Chrome/默认。"""
    if platform == "FB":
        return FB_DOMAIN
    dom_file = ROOT / "data" / "storage" / ".bb_domain"
    if dom_file.exists():
        dom = dom_file.read_text().strip()
        if dom:
            return dom.rstrip("/")
    # 2026-10-09: 去掉 AppleScript 读 Chrome 兜底, 文件缺失返回默认域名
    return DEFAULT_DOMAIN


_token_refresh_until = 0.0  # token 刷新冷却(避免频繁扫 LevelDB + 打 API)


def refresh_token(platform="BB"):
    """token 失效(14010)时自动重抓: 扫 Chrome LevelDB 里所有 tt_ token, 找该平台有效的写入文件。

    2026-09-15: BB/FB 的 token 都不稳定(几分钟到几小时就「账号已登出」), 下单前/后失效了要能
    自动从 Chrome 缓存里挖一个新鲜的有效 token, 否则投注一直被打断。60s 冷却防刷。
    返回新 token 或 None(没找到)。
    """
    global _token_refresh_until
    now = time.time()
    if now < _token_refresh_until:
        return None
    _token_refresh_until = now + 60
    dom = read_domain("BB").replace("https://", "").rstrip("/") if platform == "BB" else "api.c7z4.com"
    tok_file = ROOT / "data" / "storage" / (".bb_token" if platform == "BB" else ".fb_token")
    import re, glob, os
    db = os.path.expanduser('~/Library/Application Support/Google/Chrome/Default/Local Storage/leveldb')
    tokens = set()
    for f in sorted(glob.glob(db + '/*.ldb') + glob.glob(db + '/*.log')):
        try:
            data = open(f, 'rb').read()
        except Exception:
            continue
        for m in re.finditer(rb'tt_[A-Za-z0-9_.]{40,90}', data):
            tokens.add(m.group(0).decode())
    urllib3.disable_warnings()
    for tok in sorted(tokens):
        try:
            r = requests.post(f'https://{dom}/v1/order/new/bet/list',
                json={'languageType': 'CMN', 'isSettled': True, 'current': 1, 'size': 1},
                headers={'Content-Type': 'application/json', 'Authorization': tok, 'User-Agent': _UA},
                timeout=8, verify=False)
            if r.json().get('code') == 0:
                try:
                    tok_file.write_text(tok)
                except Exception:
                    pass
                return tok
        except Exception:
            pass
    return None


def _refresh_bb_page():
    """苹果脚本: 打开 BB 网址 + 清 st-auth + reload, 触发自动登录生成新 token。

    2026-09-24 修(用户纠正): 之前只 reload 活动标签, cookie 过期后停在登录页不会自动登录。
    正确方式 = 打开网址 vv899.bbty0vip7.com(靠持久 cookie 自动登录, 不走账号密码) + 清 st-auth
    + reload 生成新 st-auth。用 AppleScript set URL 模拟用户访问, 不用 CDP page.goto
    (后者触发网易易盾验证码, 见 [[bb-token-self-renew-20260906]])。
    """
    BB_URL = "https://vv899.bbty0vip7.com"
    script = ('tell application "Google Chrome"\n'
              '    activate\n'
              '    set t to active tab of front window\n'
              '    set URL of t to "%s"\n'
              '    delay 10\n'
              '    execute t javascript "localStorage.removeItem(\\"st-auth\\"); localStorage.removeItem(\\"user-token\\"); '
              'localStorage.removeItem(\\"h5-token\\")"\n'
              '    reload t\n'
              '    delay 12\n'
              'end tell\n' % BB_URL)
    try:
        subprocess.check_output(["osascript", "-e", script], text=True, timeout=120)
        return True
    except Exception as e:
        print(f"[auto_renew] 打开网址+清st-auth+reload 失败: {str(e)[:80]}", flush=True)
        return False


def auto_renew_token():
    """自动续期: 苹果脚本读 Chrome 活动标签 st-auth → 测下单接口 → 更新 .bb_token。

    用 osascript(读活动标签)而非 playwright CDP(9222): 后者在 asyncio 异步上下文里会报
    "Playwright Sync API inside async context"(秒级监控的 run() 是 asyncio), 且依赖 9222 端口常开。
    苹果脚本两条都不依赖, 只要 Chrome 活动标签是 BB 页即可。

    2026-09-08 用户要求: 一旦 token 过期, 自动刷新 BB 页面重新登录拿新 token(Chrome 已最小化、
    登录态持久, 刷新自动登录不需要验证码)。
    """
    tok_file = ROOT / "data" / "storage" / ".bb_token"
    dom_file = ROOT / "data" / "storage" / ".bb_domain"

    def _test_save(new_tok, new_dom):
        if not new_tok or len(new_tok) < 30:
            return False
        dom = new_dom or read_domain()
        try:
            r = _session().post(f"{dom}/v1/order/new/bet/list",
                                json={"languageType": "CMN", "isSettled": False, "current": 1, "size": 1},
                                headers={"Content-Type": "application/json", "Authorization": new_tok,
                                         "User-Agent": _UA}, timeout=15, verify=False)
        except Exception:
            return False
        if r.json().get("code") != 0:
            return False
        try:
            tok_file.write_text(new_tok)
            if new_dom:
                dom_file.write_text(new_dom)
        except Exception:
            pass
        return True

    try:
        # 0. 先测磁盘 token(若还有效, 不碰浏览器) —— 2026-10-06 修:
        #    之前直接读 Chrome localStorage, Chrome 关着就误判失效 → AppleScript 开浏览器跳 vv899。
        #    磁盘 token 有效就说明下单 14010 是瞬时抖动(单会话顶一下/网络), 不用续。
        try:
            disk_tok = tok_file.read_text().strip()
            if disk_tok and len(disk_tok) > 30 and _test_save(disk_tok, None):
                return True, f"磁盘 token 仍有效 {disk_tok[:20]}..."
        except Exception:
            pass
        # 1. 再读当前 st-auth(不刷新)
        ls = _read_localstorage()
        new_tok = ls.get("st-auth", "") or ls.get("user-token", "")
        new_dom = (ls.get("st-domain", "") or "").rstrip("/")
        if _test_save(new_tok, new_dom):
            return True, f"已续期 {new_tok[:20]}..."
        # 2. 失效 → 刷新 BB 页面重新登录(2026-09-08)
        _refresh_bb_page()
        time.sleep(8)  # 等重载 + 自动登录
        ls = _read_localstorage()
        new_tok = ls.get("st-auth", "") or ls.get("user-token", "")
        new_dom = (ls.get("st-domain", "") or "").rstrip("/")
        if _test_save(new_tok, new_dom):
            return True, f"已刷新续期 {new_tok[:20]}..."
        return False, "刷新后 st-auth 仍失效"
    except Exception as e:
        return False, f"续期失败: {type(e).__name__} {str(e)[:60]}"


def fetch_balance():
    """读账户余额(下单接口 Authorization 鉴权, 比 user-token 严格)。返回余额 float 或 None。

    2026-10-26 从返回 str 改为返回 float(从根杜绝「字符串比整数」的 TypeError 坑)。
    """
    tok = read_token(); dom = read_domain()
    if not tok:
        return None
    try:
        r = _session().post(f"{dom}/v1/user/base",
                            json={"languageType": "CMN"},
                            headers={"Content-Type": "application/json", "Authorization": tok,
                                     "User-Agent": _UA}, timeout=15, verify=False)
        d = r.json()
        if d.get("code") == 0:
            try:
                return float((d.get("data") or {}).get("bl", 0))
            except (TypeError, ValueError):
                return None
    except Exception:
        pass
    return None


BALANCE_MIN = 0.0  # 余额熔断已取消(2026-10-11 用户要求), 0 表示永不拦截(余额>=0 恒真)
_balance_cache = {"ts": 0.0, "value": None}
_reject_stats = {}  # 下单失败 code 统计(oddsChange=0 被拒率实测, 2026-09-19)
_last_bet_audit = {}  # 最近一注审计(2026-10-11): 触发/重拉/成交的价+EV+reason, 供 slippage 指标
# 注: 不存全局 adj_factor 预乘值(那是把条件概率当常数)。存分量 is_line_zero/sport/sub/line,
# settled_adj_ev 在查询时按 (sport, is_line_zero) 分组率计算, 口径永远自洽(过滤开关怎么改都不污染)。


def _append_bet_audit():
    """把 _last_bet_audit 追加到 bet_audit.jsonl(2026-10-11): 每注一条, 防将来 worker pool 并发覆盖单条 dict。"""
    try:
        import json as _json
        from pathlib import Path as _Path
        _f = _Path(__file__).resolve().parent.parent.parent / "data" / "storage" / "bet_audit.jsonl"
        _rec = dict(_last_bet_audit)
        _rec["ts"] = time.time()
        with open(_f, "a", encoding="utf-8") as _fh:
            _fh.write(_json.dumps(_rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _append_acceptance(rec):
    """下单请求层 acceptance 埋点(2026-10-11): 独立文件 bet_acceptance.jsonl, 不污染观察库/不碰 n。

    记请求层(非结果层): ts/platform/market_id/stake/requested_price/result_code/returned_price/elapsed_ms。
    result_code: 成交/拒单/压额/超时/异常。这是反制领先指标(acceptance_rate/repriced/void) +
    执行延迟真实测量(elapsed_ms)的唯一数据源——区分「主流信号过不了闸门」是 CLV 假溢价 /
    执行太慢 / 已被反制 三个完全相反的处置方向。
    """
    try:
        import json as _json
        from pathlib import Path as _Path
        _f = _Path(__file__).resolve().parent.parent.parent / "data" / "storage" / "bet_acceptance.jsonl"
        with open(_f, "a", encoding="utf-8") as _fh:
            _fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def check_balance_ok(min_balance=BALANCE_MIN):
    """BB 账户余额是否 >= min_balance(60s 缓存, 避免每次下单都拉余额 HTTP)。

    余额 < min_balance → 暂停投注; 读不到余额 → 放行(不误拦)。
    """
    global _balance_cache
    now = time.time()
    if now - _balance_cache["ts"] < 60 and _balance_cache["value"] is not None:
        return _balance_cache["value"] >= min_balance
    ok = True
    try:
        bal = fetch_balance()
        if bal:
            v = float(str(bal).replace(",", "").replace("¥", "").strip())
            _balance_cache = {"ts": now, "value": v}
            ok = v >= min_balance
    except (TypeError, ValueError, OSError):
        pass
    return ok


def get_balance_cached():
    """读缓存余额(不联网)。下单关键路径展示用, 避免 fetch_balance 的 1-2s HTTP 阻塞秒级投注。

    2026-10-27: 早盘 drop 实盘须 <3s 完成投注, fetch_balance 是 1-2s 阻塞 HTTP(timeout=15),
    在 drop 关键路径上每触发一次卡一次是「总耗时很高」主因之一。余额展示容忍 60s 陈旧。
    返回 float 或 None(从未取到过)。
    """
    return _balance_cache.get("value")


def warm_balance():
    """后台预热余额缓存(不阻塞下单)。供早盘余额预取线程调用, 让 check_balance_ok 命中缓存 0ms。

    2026-10-27: 与 check_balance_ok 共享 _balance_cache, 提前在后台拉余额, 下单时 0ms。
    """
    try:
        bal = fetch_balance()
        if bal:
            v = float(str(bal).replace(",", "").replace("¥", "").strip())
            _balance_cache["ts"] = time.time()
            _balance_cache["value"] = v
    except (TypeError, ValueError, OSError):
        pass


_session_singleton = None  # 2026-09-30 单例 session: 复用 keep-alive 连接, 省每次 TLS 握手 ~0.7s


def _session():
    global _session_singleton
    if _session_singleton is None:
        s = requests.Session()
        s.trust_env = False
        s.proxies = {"http": "", "https": ""}
        # 2026-09-24 增大连接池(同 bb_api_fetcher): 避免并发请求时连接反复重建+TLS握手阻塞。
        # 2026-09-30 改单例: 之前每次新建 session 连接池空转(无历史连接可复用), 每次 BB 请求
        # (下单/验价/预取) 都重做 TLS 握手 ~0.7s, 下单 HTTP ~1.2s。单例后第2次起复用连接,
        # 实测 ~0.65s。urllib3 连接池按 host 键控, BB/FB 不同域名自动分池不冲突。
        from requests.adapters import HTTPAdapter as _HTTPAdapter
        s.mount("https://", _HTTPAdapter(pool_connections=50, pool_maxsize=50))
        s.mount("http://", _HTTPAdapter(pool_connections=50, pool_maxsize=50))
        _session_singleton = s
    return _session_singleton


def fetch_current_odds(market_id, match_id, option_type, token=None, domain=None):
    """下注前拉最新赔率(batchBetMatchMarketOfJumpLine)。返回 (最新赔率, smin, smax) 或 None。

    用于下注前验价: 扫描赔率和下单赔率可能不同, 用最新赔率下单并校验漂移。
    """
    token = token or read_token()
    domain = domain or read_domain()
    if not token:
        return None
    body = {
        "languageType": "CMN",
        "isSelectSeries": False,
        "currencyId": 1,
        "betMatchMarketList": [{
            "marketId": market_id,
            "matchId": match_id,
            "type": option_type,
            "oddsType": 1,
        }],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": token,
        "User-Agent": _UA,
        "Origin": "https://pc.x14ff.com",
        "Referer": "https://pc.x14ff.com/",
    }
    try:
        r = _session().post(f"{domain}/v1/order/batchBetMatchMarketOfJumpLine",
                            json=body, headers=headers, timeout=15, verify=False)
        d = r.json()
        if d.get("code") == 0 and d.get("data", {}).get("bms"):
            b = d["data"]["bms"][0]
            _op = b.get("op", {}) or {}
            cur_odds = _op.get("od")
            cur_line = _op.get("li")  # 盘口线(让球/大小阈值), 2026-10-11 线变更校验用(响应带才返回)
            smin = b.get("smin")
            smax = b.get("smax")
            return cur_odds, smin, smax, cur_line
    except Exception:
        pass
    return None


def place_single_bet(market_id, odds, option_type, stake=10.0, token=None, domain=None,
                     match_id=None, check_limit=True, verify_price=True,
                     platform="BB", fair_price=None, min_ev_pct=None, prefetched_odds=None,
                     decision_version=None, bet_meta=None, fast=False):
    """单关下单。返回 (code, order_id, message)。

    code=0 成功; code=5 参数错; code=14010 token过期; code=3015 盘口关闭;
    code=-3 注额超限; code=-4 验价拦截(EV 跌破入场门槛, 2026-10-11 从 5% 赔率硬阈值改 EV 语义);
    code=-1 无 token; code=-2 异常。

    match_id: 比赛 id, 用于注额上限 + 验价。verify_price=False 跳过验价。
    fair_price/min_ev_pct(2026-09-15): 传入 Pin 公平价 + EV 阈值。2026-10-11 统一 EV 语义:
        重拉后 EV_new < min_ev_pct 即放弃(不再用 5% 赔率漂移硬常数——5% 在高低赔盘口 EV 含义差一个数量级);
        否则用新价新注额重下(Kelly stake∝edge/(odds-1))。
    platform: "BB"|"FB"(2026-09-15)。FB 用 api.5c4r3.com + .fb_token, 与 BB 独立 session 不冲突。

    审计(2026-10-11): 每次调用写全局 _last_bet_audit {trigger_odds/ev, reverify_odds/ev,
    final_odds/ev, reason}, 供 slippage = trigger_ev - final_ev 指标。
    """
    token = token or read_token(platform)
    domain = domain or read_domain(platform)
    if not token:
        return -1, None, "无法读取 user-token(Chrome 未登录 BB 或活动标签不对)"

    # 注额上限检查(单场 300 + 单盘口 300, 含重推)
    if check_limit and match_id is not None:
        ok, reason = check_stake_limit(match_id, market_id, stake)
        if not ok:
            return -3, None, reason

    # 下注前验价(2026-10-11 统一 EV 语义): 拉最新赔率, 重算 EV, 跌破入场门槛即放弃。
    # 审计: 记触发/重拉/成交的价+EV, 供 slippage = trigger_ev - final_ev 指标。
    _fp = float(fair_price) if fair_price else 0.0
    _od = float(odds) if odds else 0.0
    _audit = {"trigger_odds": _od, "reverify_odds": None, "final_odds": _od, "reason": None,
              "decision_version": decision_version}
    if bet_meta:
        _audit.update(bet_meta)  # is_line_zero/sport/sub/line 等分量(2026-10-11, 供分组率算 settled_adj_ev)
    _audit["trigger_ev"] = round((_od - _fp) / _fp * 100, 3) if _fp > 1 and _od > 1 else None
    final_odds = odds
    if verify_price and match_id is not None:
        if prefetched_odds is not None:
            cur_odds = prefetched_odds  # 已预拉的 BB 当前赔率(与 Pin 验价并行, 省 1-2s)
        else:
            cur = fetch_current_odds(market_id, match_id, option_type, token, domain)
            cur_odds = cur[0] if cur else None
        if cur_odds and _od > 0:
            _cod = float(cur_odds)
            _audit["reverify_odds"] = _cod
            _audit["reverify_ev"] = round((_cod - _fp) / _fp * 100, 3) if _fp > 1 else None
            # EV 跌破入场门槛 → 放弃(统一 EV 语义, 不再用 5% 赔率漂移硬常数)
            if min_ev_pct is not None and _audit["reverify_ev"] is not None and _audit["reverify_ev"] < min_ev_pct:
                _audit["reason"] = "ev_below_entry"
                _audit["final_ev"] = _audit["reverify_ev"]
                _last_bet_audit.update(_audit)
                _append_bet_audit()
                return -4, None, f"重拉后 EV {_audit['reverify_ev']:.1f}%<{min_ev_pct}%, 放弃(触发{odds}→现{cur_odds})"
            # 用新价重算注额(Kelly stake∝edge/(odds-1)), 新价 edge 变了按比例缩放
            if _fp > 1 and _cod > 1 and _audit["trigger_ev"] and _audit["reverify_ev"] and _audit["trigger_ev"] > 0:
                stake = stake * (_audit["reverify_ev"] / _audit["trigger_ev"]) * (_od - 1) / (_cod - 1)
                stake = int(round(stake / 10.0) * 10)  # 四舍五入到10的倍数(36→40)防风控
            final_odds = cur_odds  # 用最新赔率下单
    _audit["final_odds"] = float(final_odds) if final_odds else _od
    _audit["final_ev"] = round((_audit["final_odds"] - _fp) / _fp * 100, 3) if _fp > 1 and _audit["final_odds"] > 1 else None
    _last_bet_audit.update(_audit)

    # 2026-12-20 硬保证: 取10的整数倍(不能有15/36这种)
    stake = int(round(stake / 10.0) * 10)
    if stake < 30:
        stake = 30  # 2026-12-21 注额<30抬到30(而非拦截)
    _audit["final_stake"] = stake  # 2026-12-21 记录最终下单金额(重算+取整+抬30后), 供推送/实盘库对齐
    _last_bet_audit["final_stake"] = stake  # 2026-12-21 修复: 上面 update(_audit) 在取整前, final_stake 没进 _last_bet_audit → 滚球读回 None 回退原始注额(15/25 落盘) 实盘库/推送金额失真

    body = {
        "languageType": "CMN",
        "singleBetList": [{
            "unitStake": stake,
            "oddsChange": 0,  # 2026-09-19 实测: 0=不接受赔率变动(下单瞬间价格变了就拒), 替代时间验价
            "betOptionList": [{
                "marketId": market_id,
                "odds": final_odds,
                "optionType": option_type,
                "oddsFormat": 1,
            }],
        }],
        "currencyId": 1,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": token,
        "User-Agent": _UA,
        "Origin": "https://pc.7y99z.com" if platform == "FB" else "https://pc.x14ff.com",
        "Referer": "https://pc.7y99z.com/" if platform == "FB" else "https://pc.x14ff.com/",
    }
    for attempt in range(1 if fast else 3):
        _t0 = time.time()  # 请求发出时刻(acceptance 埋点)
        try:
            r = _session().post(f"{domain}/v1/order/bet/singlePass",
                                json=body, headers=headers, timeout=(5 if fast else 15), verify=False)
            _elapsed_ms = round((time.time() - _t0) * 1000, 1)
            d = r.json()
            code = d.get("code", -1)
            msg = d.get("message") or ""
            if code == 14010 and attempt == 0:
                # token 失效 → 自动从 Chrome 缓存重抓一个有效的, 重试一次(2026-09-15)
                _new_tok = refresh_token(platform)
                if _new_tok:
                    token = _new_tok
                    headers["Authorization"] = _new_tok
                    continue
            # 二次验价(2026-09-19 用户要求): 下单失败(盘口关闭3015/赔率变等可重试错误,
            # 排除注额超限-3/参数错5) → 重拉实时价, edge 还在则用实时价重试一次, 否则放弃。
            if not fast and attempt == 0 and code not in (0, 14010, -3, 5) and fair_price and min_ev_pct is not None:
                _cur = fetch_current_odds(market_id, match_id, option_type, token, domain)
                _new_odds = _cur[0] if _cur else None
                if _new_odds and float(fair_price) > 1:
                    _edge = (float(_new_odds) - float(fair_price)) / float(fair_price) * 100
                    if _edge >= min_ev_pct:
                        # edge 仍在, 用实时价重试下单(二次验价后的成交价)
                        body["singleBetList"][0]["betOptionList"][0]["odds"] = _new_odds
                        final_odds = _new_odds
                        continue
            order_id = None
            if code == 0 and d.get("data"):
                # data[0].id = 订单号
                data = d.get("data") or []
                if isinstance(data, list) and data:
                    order_id = data[0].get("id")
            # 下单成功后记录投注额(供上限检查)
            if code == 0 and match_id is not None:
                record_stake(match_id, market_id, stake)
            if code != 0:
                # 2026-09-19 统计下单失败 code(oddsChange=0 被拒率实测)
                _reject_stats[code] = _reject_stats.get(code, 0) + 1
                print(f"[bb] 下单失败 code={code} msg={str(msg)[:60]} | 累计{_reject_stats}", flush=True)
            # 2026-10-11 审计 reason + 成交价(二次验价可能改了 final_odds)
            if code == 0:
                _last_bet_audit["reason"] = "success"
                if final_odds:
                    _last_bet_audit["final_odds"] = float(final_odds)
                    _fod = float(final_odds)
                    _last_bet_audit["final_ev"] = round((_fod - _fp) / _fp * 100, 3) if _fp > 1 else None
            else:
                _last_bet_audit["reason"] = {14010: "token_expired", 3015: "market_closed",
                                             5: "param_error"}.get(code, f"rejected_{code}")
            _append_bet_audit()
            _append_acceptance({
                "ts": _t0, "platform": platform, "market_id": market_id,
                "stake": stake, "requested_price": final_odds,
                "result_code": "成交" if code == 0 else ("压额" if code == -3 else "拒单"),
                "code": code, "returned_price": final_odds if code == 0 else None,
                "elapsed_ms": _elapsed_ms,
            })
            return code, order_id, msg
        except Exception as e:
            _last_bet_audit["reason"] = "exception"
            _append_bet_audit()
            _append_acceptance({
                "ts": _t0, "platform": platform, "market_id": market_id,
                "stake": stake, "requested_price": final_odds,
                "result_code": "超时" if ("timeout" in str(e).lower() or "timed out" in str(e).lower()) else "异常",
                "code": None, "returned_price": None,
                "elapsed_ms": round((time.time() - _t0) * 1000, 1),
            })
            return -2, None, f"下单异常: {type(e).__name__} {e}"
    _last_bet_audit["reason"] = "retry_exhausted"
    _append_bet_audit()
    return -1, None, "下单失败(重试后仍失败)"


def find_market_from_match(match, sub_market="1x2", direction=None):
    """从 getList 的比赛 dict 里找指定盘口/方向的 marketId+odds+optionType。

    match: getList 返回的 record(dict, 含 mg[]/ts[])
    sub_market: "1x2"(独赢)/"hc"(让球)/"dc"(双重机会)/"ou"(大小球)
    direction: "主"/"客"/"和"/"大"/"小" 或 optionType 数字
    返回 (market_id, odds, option_type) 或 None
    """
    # 2026-10-15 运动感知: 各运动盘口码不同(足球1x2=1005/篮球=3004/网球=5001...),
    # 之前硬编码足球码 → 篮球/网球早盘机会找到 +EV 也"未找到盘口"下不了单。
    _sport_id = match.get("_sport_id")
    if _sport_id is None:
        for _mg in match.get("mg", []):
            _m = _mg.get("mty", 0)
            if 1000 <= _m < 2000: _sport_id = 1; break
            elif 2000 <= _m < 3000: _sport_id = 2; break
            elif 3000 <= _m < 4000: _sport_id = 3; break
            elif 5000 <= _m < 6000: _sport_id = 5; break
            elif 6000 <= _m < 7000: _sport_id = 6; break
            elif 7000 <= _m < 8000: _sport_id = 7; break
            elif 13000 <= _m < 14000: _sport_id = 13; break
            elif 15000 <= _m < 16000: _sport_id = 15; break
    # 主盘口(全场): 运动 → sub_market → (mty, ft period)。mty=盘口类型码(语言无关),
    # pe=period(分运动: 足球1001/篮球3001/网球5001...), 必须同时匹配 mty+pe 才能区分全场/半场。
    _MAIN_CODES = {
        1: {"1x2": (1005, 1001), "hc": (1000, 1001), "ou": (1007, 1001),
            "dc": (1012, 1001), "btts": (1027, 1001)},
        3: {"1x2": (3004, 3001), "hc": (3002, 3001), "ou": (3003, 3001)},
        5: {"1x2": (5001, 5001), "hc": (5004, 5001), "hc_games": (5002, 5001), "ou": (5003, 5001)},
        7: {"1x2": (7003, 7001), "hc": (7001, 7001), "ou": (7002, 7001)},
        6: {"1x2": (6003, 6001), "hc": (6001, 6001), "ou": (6002, 6001)},
        2: {"1x2": (2003, 2001), "hc": (2001, 2001), "ou": (2002, 2001)},
    }
    _code = _MAIN_CODES.get(_sport_id, {}).get(sub_market)
    target_codes = [_code] if _code is not None else None
    if target_codes is None and _sport_id == 1:
        # 足球专属特殊盘口(半场/正确比分等)保留旧码
        market_codes = {
            "ht": [(1005, 1002)], "ht_hc": [(1000, 1002)], "ht_ou": [(1007, 1002)], "ht_dc": [(1012, 1002)],
            "htft": [(1033, 1001)], "correct_score": [(1099, 1001), (1188, 1001)],
            "correct_score_ht": [(1100, 1002), (1188, 1002)], "exact_goals_ht": [(1103, 1002)],
            "corner": [(1009, 1001), (1010, 1001), (1011, 1001)], "oe": [(1008, 1001)],
            "winning_margin": [(1018, 1001)], "total_goals": [(1101, 1001)],
        }
        target_codes = market_codes.get(sub_market)
    # 方向 → optionType
    dir_map = {
        "主": 1, "客": 2, "和": 3, "大": 4, "小": 5,
        "主/和": 50, "主/客": 51, "和局/客": 52,
        # 2026-10-20 修: _designation_to_dir 对 dc 返回 1X/12/X2, 之前 dir_map 没这些 key
        # → target_ty=None → 返回第一个在售选项(下错盘口), 导致 dc 的 BB价 2.48 被下成 1.60 等。
        "1X": 50, "12": 51, "X2": 52,
    }
    target_ty = dir_map.get(direction) if direction else None

    for mg in match.get("mg", []):
        if target_codes is not None:
            if (mg.get("mty"), mg.get("pe")) not in target_codes:
                continue
        else:
            # 未支持的盘口: 退回名称匹配(兜底)
            nm = (mg.get("nm") or "").lower()
            if sub_market.lower() not in nm:
                continue
        for mk in mg.get("mks", []):
            if mk.get("ss") != 1 or not mk.get("op"):
                continue
            for op in mk.get("op", []):
                if op.get("od", 0) <= 0:
                    continue
                if target_ty is not None:
                    if int(op.get("ty")) == target_ty:
                        return int(mk["id"]), op["od"], int(op["ty"])
                else:
                    # 没指定方向, 返回第一个在售选项
                    return int(mk["id"]), op["od"], int(op["ty"])
    return None


if __name__ == "__main__":
    # 测试: 从 getList 拿一场比赛, 找让球主胜盘口, 下单 10 元
    from src.betting.bb_auto_bet import place_single_bet, find_market_from_match, read_token, read_domain
    tok = read_token()
    dom = read_domain()
    print(f"token: {tok[:40]}... domain: {dom}")
    r = _session().post(f"{dom}/v1/match/getList",
                        json={"sportId": 1, "type": 2, "current": 1, "pageSize": 5,
                              "isPC": True, "languageType": "CMN"},
                        headers={"Content-Type": "application/json", "user-token": tok,
                                 "User-Agent": _UA}, timeout=10, verify=False)
    d = r.json()
    if d.get("code") != 0:
        print("getList 失败:", d.get("code"), d.get("message"))
        sys.exit(1)
    for m in d["data"]["records"]:
        mk = find_market_from_match(m, "hc", "主")
        if mk:
            market_id, odds, opt_ty = mk
            print(f"比赛: {m['ts'][0]['na']} vs {m['ts'][1]['na']} | marketId={market_id} odds={odds} ty={opt_ty}")
            code, oid, msg = place_single_bet(market_id, odds, opt_ty, stake=10)
            print(f"下单: code={code} order_id={oid} msg={msg}")
            break

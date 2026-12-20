"""公平价校准 — 把「下注时 Pin 公平价」映射到「真实胜率」。

问题(2026-10-18 实测): Pin 公平价(Shin 去水后)系统性高估热门, 隐含胜率比实际
高 ~8-10pp(滚球) / ~7pp(早盘), 导致 ev=(bb-fair)/fair 虚高, 投的是假溢价。

方案: 用历史已结算注拟合 isotonic 校准曲线, 把 p_implied=1/fair 映射到 p_cal,
再回代 fair_cal=1/p_cal。滚球/早盘分开拟合(偏差幅度不同):
  - scripts/calibrate_live_fair.py     → fair_calibration.json (滚球, 回测 ROI -2.5%→+7%)
  - scripts/calibrate_prematch_fair.py → fair_calibration_prematch.json (早盘, 回测 +0.8%→+14%)

用法:
    from src.scrapers.fair_calibration import calibrate_fair, calibrated_ev
    fair_cal = calibrate_fair(fair, market="prematch")      # 校准公平价(无表时 no-op)
    ev_cal, ev_raw, fair_cal = calibrated_ev(bb, fair, market="prematch")

开关: CALIBRATE_FAIR=False 时全部 no-op(可回退)。
"""
import bisect
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

# 总开关(分市场, 可回退): 关掉则该端校准不生效, 回到 ev=(bb-fair)/fair 原始口径。
# 2026-11-16 重开早盘 1x2 校准: refit 分桶经验校准(方向天然对=全段压低), 只 1x2(表只含1x2,
# hc/ou 无表 → calibrate_fair no-op)。hc/ou 中间段抬升是样本噪声(每桶<20), 等每桶 n≥50 再拟合。
# 滚球样本不够(结算bug刚修), 仍关。
CALIBRATE_FAIR = {"prematch": True, "live": True}

_TABLE_FILES = {
    "live": "fair_calibration.json",
    "prematch": "fair_calibration_prematch.json",
}

_cal_tables = {}   # (market, sub_market) -> [(p_implied, p_cal), ...]
_cal_loaded = {}   # (market, sub_market) -> mtime


def _load_table(market="live", sub_market=None):
    p = ROOT / "data" / "storage" / _TABLE_FILES.get(market, _TABLE_FILES["live"])
    key = (market, sub_market or "all")
    try:
        mtime = p.stat().st_mtime if p.exists() else 0.0
    except OSError:
        mtime = 0.0
    # 2026-10-21 改 mtime 缓存: 校准表每日自动更新后, 无需重启进程即可重读新表(旧 bool 缓存永不刷新)
    if _cal_loaded.get(key) == mtime:
        return _cal_tables.get(key)
    _cal_loaded[key] = mtime
    try:
        if p.exists():
            d = json.load(open(p, encoding="utf-8"))
            tbl = None
            # 2026-11-09 分表: 优先按盘口(sub_market)取, 回退 all, 再回退旧单表格式(向后兼容)
            _tables = d.get("tables")
            if isinstance(_tables, dict):
                _t = _tables.get(sub_market) or _tables.get("all") or {}
                tbl = _t.get("table")
            if not tbl:
                tbl = d.get("table")  # 旧单表格式
            if tbl and len(tbl) >= 2:
                _cal_tables[key] = [(float(t["p_implied"]), float(t["p_cal"])) for t in tbl]
    except Exception:
        _cal_tables[key] = None
    return _cal_tables.get(key)


def calibrate_fair(fair, market="live", sub_market=None, raw=None, side=None, sport=None):
    """校准公平价: fair(十进制赔率) → fair_cal(校准到真实胜率)。

    无表/开关关/非法输入 → 返回原 fair(no-op)。
    market ∈ {'live', 'prematch'}。
    sub_market(2026-11-09): 按盘口(1x2/hc/ou)分表, 修正全局单曲线掩盖盘口 bias 差异(hc-81% vs 1x2-30%)。
    side(2026-11-29): 方向级校准(home/away/draw/over/under)。修正方向性去水bias(客/平高估)。
    sport(2026-12-02): 运动层(早盘=slug football/basketball..., 滚球=数字 id)。去水 bias 因运动而异,
      不能一套标准; 先查「运动|盘口|方向」, 回退「盘口|方向」, 再回退「盘口」。
    raw(2026-11-13): Pin 原始价(去抽水前)。校准表方向错(抬冷门)时 p_cal 被调高 → fair_cal < raw,
    这是"公平价跌破原价"的低级错误。传 raw 后强制 clamp 到 ≥ raw; raw=None 时护栏 no-op(安全)。
    """
    if not CALIBRATE_FAIR.get(market, False):
        return fair
    if fair is None or fair <= 1.0:
        return fair
    # 2026-12-06 归一化 sub_market: 滚球消费侧(second_level_monitor)用 opportunities/handicap/over_under,
    # 而校准表按 1x2/hc/ou 分, 之前口径不一致 → live 校准匹配不上 no-op。统一归一化。
    if sub_market:
        sub_market = {"opportunities": "1x2", "handicap": "hc", "over_under": "ou",
                      "hc_games": "hc_games", "ht_hc": "ht_hc", "ht_ou": "ht_ou"}.get(sub_market, sub_market)
    # 2026-12-02 三层查表: 「运动|盘口|方向」→「盘口|方向」→「盘口」
    tbl = _load_table(market, f"{sport}|{sub_market}|{side}") if (sport and sub_market and side) else None
    if not tbl and sub_market and side:
        tbl = _load_table(market, f"{sub_market}|{side}")
    if not tbl and sub_market:
        tbl = _load_table(market, sub_market)
    if not tbl:
        return fair
    try:
        p_imp = 1.0 / fair
        xs = [t[0] for t in tbl]
        ys = [t[1] for t in tbl]
        if p_imp <= xs[0]:
            p_cal = ys[0]
        elif p_imp >= xs[-1]:
            p_cal = ys[-1]
        else:
            i = bisect.bisect_right(xs, p_imp) - 1
            x0, x1 = xs[i], xs[i + 1]
            y0, y1 = ys[i], ys[i + 1]
            p_cal = y0 + (y1 - y0) * (p_imp - x0) / (x1 - x0)
        p_cal = max(p_cal, 0.01)  # 防 fair_cal 爆炸(热门档校准后 p 可很低)
        fair_cal = 1.0 / p_cal
        # 🔴 原则护栏(2026-11-29): 校准后公平价必须 > 原价。去水只剥 margin, 校准不可能让公平价
        # 反而比原价差。校准表方向错(抬概率)会致 fair_cal <= raw —— 旧逻辑 clamp 回 raw 把去水信息
        # 也丢了(=公平价=原价, 无校准)。改为: 跌破时退回未校准的 Power 去水价 fair(恒 > raw), 计数告警。
        if raw is not None and float(raw) > 1.0 and fair_cal <= float(raw):
            from src.scrapers.stats import count as _count
            _count("fair_cal_below_raw")
            return fair
        return fair_cal
    except Exception:
        return fair


def kelly_shrink(fair, market="live", lam=10.0):
    """不确定性调整 Kelly 收缩系数(2026-11-01 职业团队做法)。

    f_adj = f* × exp(-λ × KL(p_imp || p_cal))。KL 散度度量「隐含概率 vs 校准概率」的偏差,
    偏差越大(edge 估计越不可靠)注额收缩越多——防止「高估 edge + 全 Kelly」走向破产。
    校准表无/开关关 → 返回 1.0(不收缩)。λ=风险厌恶系数(默认 10, 中间段偏差~11pp → 收缩~16%)。
    """
    if not CALIBRATE_FAIR.get(market, False):
        return 1.0
    if fair is None or fair <= 1.0:
        return 1.0
    tbl = _load_table(market)
    if not tbl:
        return 1.0
    try:
        import math
        p_imp = 1.0 / fair
        xs = [t[0] for t in tbl]
        ys = [t[1] for t in tbl]
        if p_imp <= xs[0]:
            p_cal = ys[0]
        elif p_imp >= xs[-1]:
            p_cal = ys[-1]
        else:
            i = bisect.bisect_right(xs, p_imp) - 1
            x0, x1 = xs[i], xs[i + 1]
            y0, y1 = ys[i], ys[i + 1]
            p_cal = y0 + (y1 - y0) * (p_imp - x0) / (x1 - x0)
        p_imp = max(p_imp, 0.01)
        p_cal = max(p_cal, 0.01)
        kl = p_imp * math.log(p_imp / p_cal) + (1.0 - p_imp) * math.log((1.0 - p_imp) / (1.0 - p_cal))
        kl = max(kl, 0.0)
        return math.exp(-lam * kl)
    except Exception:
        return 1.0


def calibrated_ev(bb, fair, market="live", raw=None, side=None, sub_market=None, sport=None):
    """返回 (ev_cal, ev_raw, fair_cal)。

    ev_cal  用校准公平价, 纠正热门高估(用于闸门/定仓)
    ev_raw  原始 ev=(bb-fair)/fair(落盘对照)
    fair_cal 校准后公平价
    raw(2026-11-13): Pin 原始价, 透传 calibrate_fair 做 fair_cal ≥ raw 护栏。
    side(2026-11-29): 方向(home/away/draw/over/under), 透传 calibrate_fair 做方向级校准。
    sub_market(2026-12-01): 盘口(1x2/hc/ou), 透传 calibrate_fair 按「盘口|方向」查表(滚球方向级校准)。
    sport(2026-12-02): 运动层, 透传 calibrate_fair 按「运动|盘口|方向」查表(分层收缩校准)。
    非法输入返回 (None, None, None)。
    """
    if not bb or not fair or bb <= 0 or fair <= 0:
        return None, None, None
    try:
        ev_raw = (bb - fair) / fair * 100.0
        fair_cal = calibrate_fair(fair, market=market, raw=raw, side=side, sub_market=sub_market, sport=sport)
        if fair_cal is None or fair_cal <= 0:
            return None, ev_raw, None
        ev_cal = (bb - fair_cal) / fair_cal * 100.0
        return ev_cal, ev_raw, fair_cal
    except Exception:
        return None, None, None


def robust_edge(bb, raw_odds, idx, min_ev_pct=0.0, max_ev_pct=None):
    """robust 去水门槛: Power 和 Shin 两种去水下 edge 都 > min_ev_pct, 才算真 edge。

    职业标准(2026-12-17): 单一去水方法有 favorite-longshot 残留(de-vig artefact),
    热门方向 Power 去水虚高 → 假溢价(如篮球让球主 bias -19.3pp)。edge 必须在两种
    去水下都成立, 否则判为去水残留, 过滤(不投)。

    max_ev_pct(诱导盘过滤): bb/fair 偏离过大(两种去水下 ev 都超上限)=BB 给异常高
    赔率的诱饵盘, 实际胜率极低, 一并过滤。

    返回 (ev_power, ev_shin, robust: bool)。raw_odds 为 Pin 原始赔率列表,
    idx 为下注方向索引。min_ev_pct 默认 0(两种去水下至少都正)。
    """
    from src.scrapers.devig import power_fair_odds, shin_fair_odds
    try:
        fp_list = power_fair_odds(raw_odds)
        fs_list = shin_fair_odds(raw_odds)
    except Exception:
        return None, None, False
    if (not fp_list or not fs_list or idx < 0
            or idx >= len(fp_list) or idx >= len(fs_list)):
        return None, None, False
    fp = fp_list[idx]
    fs = fs_list[idx]
    if fp <= 0 or fs <= 0:
        return None, None, False
    ev_power = (bb - fp) / fp * 100.0
    ev_shin = (bb - fs) / fs * 100.0
    robust = ev_power >= min_ev_pct and ev_shin >= min_ev_pct
    if robust and max_ev_pct is not None and (ev_power > max_ev_pct or ev_shin > max_ev_pct):
        robust = False  # 诱导盘: bb/fair 偏离过大
    return ev_power, ev_shin, robust


# 数据质量统一断言(2026-12-20 职业标准): 单一事实来源, 所有下单路径统一调用。
# 之前散落在 second_level_monitor(线落盘)/bb_real_bet_flow(流动性)两处, 改一处漏一处。
PIN_MIN_MAX_STAKE = 200.0  # Pin 定价信心硬门槛(美元): 低于此=低级别联赛=尺子不准=假溢价源头


def validate_signal_consistency(sub, desig, line=None, pin_max_stake=None):
    """下单前数据质量交叉校验, 返回 (ok: bool, reason: str)。

    覆盖三层防线(防盘口线bug/假溢价复发):
    1. 让球/大小球线必须落盘(line=None 是线bug哨兵, 结算必需)
    2. 流动性门槛(pin_max_stake<200 低级别联赛尺子不准=假溢价)
    3. (预留)让球符号 vs 方向
    """
    if sub in ("handicap", "over_under", "hc", "ou") and line is None:
        return False, "line_missing"
    if pin_max_stake is not None:
        try:
            if float(pin_max_stake) < PIN_MIN_MAX_STAKE:
                return False, "low_liquidity"
        except (TypeError, ValueError):
            pass
    return True, ""

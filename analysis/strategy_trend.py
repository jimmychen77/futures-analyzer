"""趋势突破 · 量仓确认：独立交易机会策略（analysis 内，v2.1）。

这一版不再在支撑/阻力位上做“接飞刀/摸顶”式反转，而是只做
“趋势方向 + 放量 + 关键结构突破/回踩确认”的顺势机会：

- 日线：55 周期突破，日线均线多头/空头排列，量能 >= 1.2 倍；
- 60m：20 周期突破，日线 + 60m 同向，量能 >= 1.2 倍；
- 15m：只做日线 + 60m 同向时的回踩 15m MA20 确认，量能 >= 1.0 倍；
  不单独在 15m 上做突破。

v2.1 的关键口径：
- 趋势评分固定为 0–6 的方向化公式（D/H/M），不再用不可复现的多因子快照；
- 量能是硬门槛，5 期持仓变化只用于分级；weak/churn 只观察，不执行；
- TP1=2R 固定退出，TP2=3R 仅作延伸参考；不做分批/移动止损；
- 日线/15m 是可执行周期；60m 成本后优势太薄，默认只观察；
- 质量闸门：日线要求近端反向关键位至少 2R 目标空间、且最近关键位评分 <=2；
  15m 要求日线满分级共振（D=6）、60m 偏强（H>=4）且不远离 15m MA20（<=2 ATR）；
  未通过闸门的信号保留在图上，但降为“观察”并写明原因；
- 回放按下一根开盘入场，最大追价 0.3 ATR 是硬规则；
- 回放扣除双边手续费、0.05 ATR 滑点和 0.01R 换月摊销，同时输出毛 R/净 R。

设计约束：
- 不修改 analysis/signals.py 的主程序日线逻辑；
- 只读行情，不写数据；
- 所有判断只用已经收盘的 K 线；
- 结果用于规则回放，不构成投资建议。
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np
import pandas as pd

from . import strategy_zone as base

STRATEGY_ID = "zone"  # 保持 API/前端旧 id，避免破坏已保存的策略选择
SUPPORTED_PERIODS = ("1d", "60m", "15m")
PERIOD_LABEL = {"1d": "日线", "60m": "60分钟", "15m": "15分钟"}

BREAKOUT_N = {"1d": 55, "60m": 20}
STOP_ATR = {"1d": 1.5, "60m": 1.5, "15m": 1.2}
COOLDOWN = {"1d": 5, "60m": 6, "15m": 10}
MIN_VOL = {"1d": 1.2, "60m": 1.2, "15m": 1.0}

TP1_R = 2.0
TP2_R = 3.0
MAX_CHASE_ATR = 0.3
COST_SLIP_ATR = 0.05
COST_ROLL_R = 0.01

# 质量闸门：先看位置/目标空间，再看共振，最后才看量仓。
# 参数尽量少、可解释；目的是把“方向对但位置差/追高”的机会降为观察，
# 不是把策略改成另一套指标系统。
QUALITY_MIN_TARGET_R_1D = 2.0
QUALITY_MAX_ZONE_SCORE_1D = 2
QUALITY_MIN_DAILY_15M = 6
QUALITY_MIN_MID_15M = 4
QUALITY_MAX_EXT_ATR_15M = 2.0

# 60m 成本后优势太薄：默认只观察，不生成可执行信号。
EXECUTION_PERIODS = ("1d", "15m")

# 60m 是否强制日线同向。保留开关便于复核“只按 60m 趋势”的表现；
# 线上默认要求日线同向，避免 60m 逆着日线做、用户看起来“方向又错了”。
REQUIRE_DAILY_FOR_60M = True


def _align(c: np.ndarray, ma20: np.ndarray, ma60: np.ndarray, i: int) -> tuple[bool, bool]:
    if i < 0 or i >= len(c):
        return False, False
    if not (math.isfinite(c[i]) and math.isfinite(ma20[i]) and math.isfinite(ma60[i])):
        return False, False
    bull = bool(c[i] > ma60[i] and ma20[i] > ma60[i])
    bear = bool(c[i] < ma60[i] and ma20[i] < ma60[i])
    return bull, bear


def _rolling_high(a: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(a).rolling(n, min_periods=n).max().shift(1).to_numpy(dtype=float)


def _rolling_low(a: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(a).rolling(n, min_periods=n).min().shift(1).to_numpy(dtype=float)


def _score_at(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray,
              ma20: np.ndarray, ma60: np.ndarray, i: int, direction: str,
              slope20: int, slope60: int) -> int:
    """固定 0–6 分方向化评分。做多计分，做空镜像。"""
    if i < max(40, slope20 + 2, slope60 + 2):
        return 0
    vals = (c[i], ma20[i], ma60[i], ma20[i - slope20], ma60[i - slope60])
    if not all(math.isfinite(float(x)) for x in vals):
        return 0
    hi20 = float(np.nanmax(h[i - 19:i + 1]))
    hi_prev = float(np.nanmax(h[i - 39:i - 19]))
    lo20 = float(np.nanmin(l[i - 19:i + 1]))
    lo_prev = float(np.nanmin(l[i - 39:i - 19]))
    if not all(math.isfinite(x) for x in (hi20, hi_prev, lo20, lo_prev)):
        return 0
    if direction == "long":
        checks = [
            c[i] > ma60[i],
            ma20[i] > ma60[i],
            ma20[i] > ma20[i - slope20],
            c[i] > ma20[i],
            ma60[i] > ma60[i - slope60],
            hi20 > hi_prev,
        ]
    else:
        checks = [
            c[i] < ma60[i],
            ma20[i] < ma60[i],
            ma20[i] < ma20[i - slope20],
            c[i] < ma20[i],
            ma60[i] < ma60[i - slope60],
            lo20 < lo_prev,
        ]
    return int(sum(bool(x) for x in checks))


def _state_from_score(bull: bool, bear: bool, score: int) -> dict:
    """把均线排列和方向化评分合成可展示状态；评分只表示强度。"""
    s = int(score or 0)
    if bull:
        label = "强多" if s >= 5 else ("偏多" if s >= 3 else "多头回踩")
        return {
            "state": "up", "key": "up", "regime": "bull", "allowed": ["long"],
            "label": label, "score": s,
            "note": f"D/H 评分 {s}/6；均线多头排列，只做多。",
        }
    if bear:
        label = "强空" if s >= 5 else ("偏空" if s >= 3 else "空头反抽")
        return {
            "state": "down", "key": "down", "regime": "bear", "allowed": ["short"],
            "label": label, "score": s,
            "note": f"D/H 评分 {s}/6；均线空头排列，只做空。",
        }
    return {
        "state": "range", "key": "range", "regime": "mixed", "allowed": [],
        "label": "震荡", "score": 0,
        "note": "均线不排列，观望；不猜底/猜顶。",
    }


def _vol_oi(v: np.ndarray, oi: np.ndarray, i: int) -> dict:
    if i < 20:
        return {"ratio": None, "oi5": None, "grade": "none", "text": "数据不足"}
    base_v = float(np.nanmean(v[i - 20:i]))
    ratio = float(v[i] / base_v) if base_v > 0 and math.isfinite(v[i]) else None
    oi5 = None
    if i >= 5 and math.isfinite(oi[i]) and math.isfinite(oi[i - 5]) and oi[i - 5] > 0:
        oi5 = (float(oi[i]) / float(oi[i - 5]) - 1.0) * 100.0
    if ratio is None:
        return {"ratio": None, "oi5": oi5, "grade": "none", "text": "量能数据不足"}
    if oi5 is None:
        if ratio >= 1.0:
            return {"ratio": ratio, "oi5": None, "grade": "weak",
                    "text": f"量能 {ratio:.2f}×，5期持仓数据缺失"}
        return {"ratio": ratio, "oi5": None, "grade": "none",
                "text": f"量能 {ratio:.2f}×，5期持仓数据缺失"}
    if ratio >= 1.8 and oi5 < -1.0:
        return {"ratio": ratio, "oi5": oi5, "grade": "churn",
                "text": f"量能 {ratio:.2f}×，5期持仓 {oi5:+.2f}%（放量减仓/换手）"}
    if ratio >= 1.5 and oi5 > 0.2:
        return {"ratio": ratio, "oi5": oi5, "grade": "strong",
                "text": f"量能 {ratio:.2f}×，5期持仓 {oi5:+.2f}%"}
    if ratio >= 1.2 and oi5 > 0.0:
        return {"ratio": ratio, "oi5": oi5, "grade": "ok",
                "text": f"量能 {ratio:.2f}×，5期持仓 {oi5:+.2f}%"}
    if ratio >= 1.0:
        return {"ratio": ratio, "oi5": oi5, "grade": "weak",
                "text": f"量能 {ratio:.2f}×，5期持仓 {oi5:+.2f}%"}
    return {"ratio": ratio, "oi5": oi5, "grade": "none",
            "text": f"量能 {ratio:.2f}×，未达门槛"}


def _zones_for_context(daily_snap: Optional[dict], mid_snap: Optional[dict],
                       prof: list[tuple[float, str]], close: float, atr: float,
                       tick: Optional[float]) -> list[dict]:
    if not atr or not math.isfinite(atr) or atr <= 0:
        return []
    levels = base._candidate_levels(daily_snap, mid_snap, prof, close, atr, tick)
    return base._build_zones(levels, close, atr, tick)


def _nearest_adverse_zone(zones: list[dict], entry: float,
                          direction: str) -> Optional[dict]:
    """最近的反向关键位：做多找上方阻力，做空找下方支撑。"""
    if direction == "long":
        cands = [
            z for z in zones
            if "阻力" in str(z.get("label") or "")
            and math.isfinite(float(z.get("center") or 0))
            and float(z.get("center") or 0) > entry
        ]
        return min(cands, key=lambda z: float(z["center"])) if cands else None
    cands = [
        z for z in zones
        if "支撑" in str(z.get("label") or "")
        and math.isfinite(float(z.get("center") or 0))
        and float(z.get("center") or 0) < entry
    ]
    return max(cands, key=lambda z: float(z["center"])) if cands else None


def _sr_list(zones: list[dict]) -> list[dict]:
    return [
        {
            "type": z["label"],
            "center": z["center"],
            "low": z["low"],
            "high": z["high"],
            "score": z["score"],
            "sources": z["sources"],
            "dist_atr": z["dist_atr"],
        }
        for z in zones[:8]
    ]


def _fee_r(spec: Optional[dict], entry: float, risk: float) -> float:
    if not spec or risk <= 0:
        return 0.0
    mult = float(spec.get("multiplier") or 1.0)
    fee_side = 0.0
    if spec.get("commission_per_contract") is not None:
        fee_side = float(spec["commission_per_contract"])
    elif spec.get("commission_rate") is not None:
        fee_side = abs(entry) * mult * float(spec["commission_rate"])
    return 2.0 * fee_side / (risk * mult) if risk > 0 else 0.0


def _cost_r(spec: Optional[dict], entry: float, atr: float, risk: float) -> float:
    if risk <= 0:
        return 0.0
    return (_fee_r(spec, entry, risk)
            + 2.0 * COST_SLIP_ATR * atr / risk
            + COST_ROLL_R)


def _attach_outcome(sig: dict, h: np.ndarray, l: np.ndarray, c: np.ndarray,
                    bars: int = 40, spec: Optional[dict] = None) -> None:
    """回放：固定以 TP1=2R 为退出；止损先触；不做加减仓/移动止损。

    TP2=3R 只作为延伸参考目标，不参与 R 统计，避免把仓位管理混进规则回放。
    """
    i = int(sig["i"])
    n = len(c)
    if i >= n - 1:
        sig.update(result="待开盘", result_i=0, result_r=None, gross_r=None,
                   cost_r=None, net_r=None, tp1_hit=False)
        return
    entry, stop, tp1, risk = sig["entry"], sig["stop"], sig["tp1"], sig["risk"]
    long = sig["dir"] == "long"
    end = min(n, i + 1 + bars)
    cost = _cost_r(spec, entry, sig.get("atr") or 0.0, risk)
    for j in range(i + 1, end):
        if long:
            if l[j] <= stop:
                sig.update(result="止损", result_i=j - i, result_r=-1.0,
                           gross_r=-1.0, cost_r=round(cost, 3),
                           net_r=round(-1.0 - cost, 3), tp1_hit=False)
                return
            if h[j] >= tp1:
                gross = (tp1 - entry) / risk
                sig.update(result="止盈1", result_i=j - i,
                           result_r=round(float(gross), 2),
                           gross_r=round(float(gross), 2),
                           cost_r=round(cost, 3),
                           net_r=round(float(gross - cost), 3), tp1_hit=True)
                return
        else:
            if h[j] >= stop:
                sig.update(result="止损", result_i=j - i, result_r=-1.0,
                           gross_r=-1.0, cost_r=round(cost, 3),
                           net_r=round(-1.0 - cost, 3), tp1_hit=False)
                return
            if l[j] <= tp1:
                gross = (entry - tp1) / risk
                sig.update(result="止盈1", result_i=j - i,
                           result_r=round(float(gross), 2),
                           gross_r=round(float(gross), 2),
                           cost_r=round(cost, 3),
                           net_r=round(float(gross - cost), 3), tp1_hit=True)
                return
    last = c[end - 1] if end > 0 else entry
    mark = ((last - entry) / risk) if long else ((entry - last) / risk)
    sig.update(result="未决", result_i=end - 1 - i, result_r=round(float(mark), 2),
               gross_r=round(float(mark), 2), cost_r=round(cost, 3),
               net_r=round(float(mark - cost), 3), tp1_hit=False)


def _make_signal(*, i: int, d: pd.DataFrame, o, h, l, c,
                 direction: str, daily_state: dict, mid_state: Optional[dict],
                 entry_state: Optional[dict], daily_score: int,
                 mid_score: Optional[int], entry_score: Optional[int],
                 breakout_level: Optional[float], trigger: dict, vol: dict,
                 zones: list[dict], atr: float, tick: Optional[float],
                 period: str, executable: bool, watch_reason: str,
                 ext_atr: Optional[float] = None) -> Optional[dict]:
    n = len(c)
    # 收盘确认，下一根开盘执行；最新一根还没有下一根，用收盘价作参考。
    if i + 1 < n and math.isfinite(o[i + 1]) and o[i + 1] > 0:
        entry = float(o[i + 1])
        exec_note = "下一根开盘执行"
    else:
        entry = float(c[i])
        exec_note = "收盘信号，等下一根开盘执行"

    if not math.isfinite(entry) or entry <= 0:
        return None
    risk_width = STOP_ATR.get(period, 1.5) * atr
    if not math.isfinite(risk_width) or risk_width <= 0:
        return None

    if direction == "long":
        stop = entry - risk_width
        entry = base._round_tick(entry, tick)
        stop = base._round_tick(stop, tick, "floor")
        risk = entry - stop
        if risk <= 0:
            return None
        tp1 = base._round_tick(entry + TP1_R * risk, tick, "floor")
        tp2 = base._round_tick(entry + TP2_R * risk, tick, "floor")
        if tp1 <= entry or tp2 <= tp1:
            return None
        rr1 = (tp1 - entry) / risk
        rr2 = (tp2 - entry) / risk
    else:
        stop = entry + risk_width
        entry = base._round_tick(entry, tick)
        stop = base._round_tick(stop, tick, "ceil")
        risk = stop - entry
        if risk <= 0:
            return None
        tp1 = base._round_tick(entry - TP1_R * risk, tick, "ceil")
        tp2 = base._round_tick(entry - TP2_R * risk, tick, "ceil")
        if tp1 >= entry or tp2 >= tp1:
            return None
        rr1 = (entry - tp1) / risk
        rr2 = (entry - tp2) / risk

    trend_score = int(daily_score)
    regime = daily_state.get("regime", "mixed")
    if period == "15m":
        code, label = ("P1", "顺势回踩多") if direction == "long" else ("P2", "顺势回踩空")
    else:
        code, label = ("B1", "趋势突破多") if direction == "long" else ("B2", "趋势突破空")

    trend_ok = trend_score >= 4 or (mid_score is not None and int(mid_score) >= 4)
    grade = "A" if (trend_ok and vol.get("grade") == "strong") else "B"
    if (period == "15m" and vol.get("grade") == "strong"
            and mid_score is not None and int(mid_score) >= 3 and trend_score >= 3):
        grade = "A"
    if vol.get("grade") == "churn":
        grade = "B"

    # ---- 质量闸门：目标空间 / 多级别共振 / 不追价 ----
    quality_ok = True
    quality_fail: list[str] = []
    quality_note_parts: list[str] = []
    overhead_zone = None
    overhead_r = None
    if period == "1d":
        # 位置闸门 1：离最近反向关键位至少 2R，避免目标空间被近端阻力/支撑堵住。
        overhead_zone = _nearest_adverse_zone(zones, entry, direction)
        if overhead_zone is not None:
            overhead_r = abs(float(overhead_zone["center"]) - entry) / risk
            if overhead_r < QUALITY_MIN_TARGET_R_1D:
                quality_ok = False
                quality_fail.append(
                    f"近端{'阻力' if direction == 'long' else '支撑'}距入场 "
                    f"{overhead_r:.2f}R（<{QUALITY_MIN_TARGET_R_1D:.1f}R），目标空间不足"
                )
            else:
                quality_note_parts.append(f"近端反向位距离 {overhead_r:.2f}R")
        else:
            quality_note_parts.append("近端无反向关键位，目标空间充足")
        # 位置闸门 2：最近关键位本身不能太强，否则突破容易在区间内反复。
        near_zone = min(zones, key=lambda z: abs(float(z["center"]) - entry)) if zones else None
        if near_zone is not None:
            near_score = int(near_zone.get("score") or 0)
            if near_score > QUALITY_MAX_ZONE_SCORE_1D:
                quality_ok = False
                quality_fail.append(
                    f"近端关键位评分 {near_score}/5（>{QUALITY_MAX_ZONE_SCORE_1D}），"
                    "强支撑/阻力附近易反复"
                )
            else:
                quality_note_parts.append(f"近端关键位评分 {near_score}/5")
    elif period == "15m":
        if trend_score < QUALITY_MIN_DAILY_15M:
            quality_ok = False
            quality_fail.append(
                f"日线评分 D={trend_score}/6（<{QUALITY_MIN_DAILY_15M}），未形成满分共振"
            )
        if mid_score is None or int(mid_score) < QUALITY_MIN_MID_15M:
            quality_ok = False
            quality_fail.append(
                f"60m评分 H={'—' if mid_score is None else int(mid_score)}/6"
                f"（<{QUALITY_MIN_MID_15M}），中级别确认不足"
            )
        if ext_atr is not None and ext_atr > QUALITY_MAX_EXT_ATR_15M:
            quality_ok = False
            quality_fail.append(
                f"收盘偏离 15m MA20 {ext_atr:.2f} ATR"
                f"（>{QUALITY_MAX_EXT_ATR_15M:.1f}），不追价"
            )
        if quality_ok:
            quality_note_parts.append(
                f"D={trend_score}/6、H={int(mid_score or 0)}/6、"
                f"偏离 MA20 {0.0 if ext_atr is None else ext_atr:.2f} ATR"
            )
    else:
        quality_note_parts.append("60m 观察周期，不参与执行闸门")

    base_exec = (
        period in EXECUTION_PERIODS
        and vol.get("grade") in ("strong", "ok")
        and quality_ok
    )
    watch_parts: list[str] = []
    if period == "60m":
        watch_parts.append("60m 成本后优势太薄，暂列观察周期")
    elif period not in EXECUTION_PERIODS:
        watch_parts.append("只观察，不进入执行候选")
    if vol.get("grade") == "weak":
        watch_parts.append("量仓偏弱，只观察")
    elif vol.get("grade") == "churn":
        watch_parts.append("放量减仓/换手，只观察")
    elif vol.get("grade") == "none":
        watch_parts.append("量仓数据不足，只观察")
    if period in ("1d", "15m") and not quality_ok:
        watch_parts.extend(quality_fail)
    executable = bool(base_exec)
    if not executable and not watch_parts:
        watch_parts.append("只观察，不进入执行候选")
    watch_reason = "" if executable else "；".join(dict.fromkeys(watch_parts))
    quality_note = "；".join(quality_note_parts + quality_fail)

    level_txt = "—" if breakout_level is None else f"{breakout_level:.2f}"
    reasons = [
        f"日线评分 D={trend_score}/6（{daily_state.get('label', '—')}）",
        daily_state.get("note", ""),
    ]
    if mid_score is not None:
        reasons.append(
            f"60m评分 H={int(mid_score)}/6（{mid_state.get('label', '—') if mid_state else '—'}）"
        )
    if period == "15m":
        reasons.append(
            f"15m辅助评分 M={int(entry_score or 0)}/6；回踩15m MA20后收阳/收阴并越过前一根K线"
        )
    else:
        reasons.append(
            f"{PERIOD_LABEL.get(period, period)}突破前 {BREAKOUT_N.get(period, 20)} 根"
            f"{'高点' if direction == 'long' else '低点'} {level_txt}"
        )
    reasons += [
        f"量仓：{vol.get('text', '—')}（{vol.get('grade', 'none')}）",
        f"质量闸门：{'通过' if quality_ok else '未通过'}"
        + (f"（{quality_note}）" if quality_note else ""),
        f"执行等级：{grade}级；{'可执行候选' if executable else '观察：' + watch_reason}",
        f"执行：{exec_note}，参考入场 {entry:.2f}；止损 {stop:.2f}；"
        f"TP1 {tp1:.2f}（{rr1:.2f}R）；TP2 {tp2:.2f}（{rr2:.2f}R）",
        "回放口径：固定以 TP1=2R 退出；TP2=3R 仅作延伸参考；"
        "成本按双边手续费 + 0.05 ATR 滑点 + 0.01R 换月摊销。",
        "只做已收盘 K 线；规则回放，不构成投资建议。",
    ]

    zone = None
    if zones:
        zone = min(zones, key=lambda z: abs(z["center"] - entry))
    if zone is None and breakout_level is not None:
        zone = {
            "center": float(breakout_level),
            "low": float(breakout_level - 0.15 * atr),
            "high": float(breakout_level + 0.15 * atr),
            "type": "突破位",
            "label": "突破位",
            "score": 0,
            "strength": 0,
            "sources": "前高/前低",
            "flipped": False,
            "dist_atr": 0.0,
        }

    return {
        "i": int(i),
        "d": d["date"].iloc[i].strftime("%Y-%m-%d" if period == "1d" else "%Y-%m-%d %H:%M"),
        "dir": direction,
        "type": code,
        "label": label,
        "quality": grade,
        "grade": grade,
        "executable": bool(executable),
        "watch_reason": "" if executable else watch_reason,
        "quality_ok": bool(quality_ok),
        "quality_note": quality_note,
        "overhead_r": None if overhead_r is None else round(float(overhead_r), 2),
        "ext_ma20_atr": None if ext_atr is None else round(float(ext_atr), 2),
        "position": "—",
        "entry": round(float(entry), 6),
        "signal_close": round(float(c[i]), 6),
        "exec_note": exec_note,
        "entry_zone": [round(entry - 0.1 * atr, 6), round(entry + 0.1 * atr, 6)],
        "max_chase": round(MAX_CHASE_ATR * atr, 6),
        "stop": round(float(stop), 6),
        "tp1": round(float(tp1), 6),
        "tp2": round(float(tp2), 6),
        "risk": round(float(risk), 6),
        "risk_pct": round(float(risk / entry * 100.0), 2) if entry else None,
        "rr1": round(float(rr1), 2),
        "rr2": round(float(rr2), 2),
        "atr": round(float(atr), 6),
        "trend_score": trend_score,
        "mid_score": None if mid_score is None else int(mid_score),
        "entry_score": None if entry_score is None else int(entry_score),
        "trend_label": daily_state.get("label", ""),
        "regime": regime,
        "daily_state": daily_state,
        "mid_state": mid_state,
        "entry_state": entry_state,
        "tp1_basis": "2R",
        "tp2_basis": "3R",
        "zone": zone,
        "trigger": {"name": trigger["name"], "key": trigger["key"], **vol},
        "sr": _sr_list(zones),
        "reasons": reasons,
        "strategy": STRATEGY_ID,
        "period": period,
        "gross_r": 0.0,
        "cost_r": 0.0,
        "net_r": 0.0,
    }


def compute(df: pd.DataFrame, period: str = "1d",
            daily_df: Optional[pd.DataFrame] = None,
            h60_df: Optional[pd.DataFrame] = None,
            tick: Optional[float] = None,
            spec: Optional[dict] = None) -> dict:
    """计算趋势突破策略 v2.1；返回 {signals, context, note}。"""
    period = (period or "1d").strip()
    if period not in SUPPORTED_PERIODS:
        return {
            "signals": [],
            "context": None,
            "note": f"趋势突破策略只支持日线 / 60分钟 / 15分钟；当前为 {period}。",
        }

    d = base._prep(df)
    daily = base._prep(daily_df) if daily_df is not None else d
    if d is None or daily is None or len(d) < 80 or len(daily) < 80:
        return {
            "signals": [],
            "context": None,
            "note": "数据不足：趋势突破策略至少需要 80 根日线和 80 根当前周期 K 线。",
        }

    o, h, l, c = (base._arr(d, x) for x in ("open", "high", "low", "close"))
    v, oi = base._arr(d, "volume"), base._arr(d, "open_interest")
    atr = base._atr(h, l, c)
    ma20 = base._sma(c, 20)
    ma60 = base._sma(c, 60)
    n = len(d)

    do, dh, dl, dc = (base._arr(daily, x) for x in ("open", "high", "low", "close"))
    dv, doi = base._arr(daily, "volume"), base._arr(daily, "open_interest")
    datr = base._atr(dh, dl, dc)
    dma20, dma60 = base._sma(dc, 20), base._sma(dc, 60)
    dsh, dsl, _ = base._state_series(dh, dl, dc, datr)
    ddates = daily["date"].to_numpy(dtype="datetime64[ns]")

    # 60m 作为 15m 的中间级别；60m 周期自身也用它。
    mid = None
    if period == "60m":
        mid = d
    elif period == "15m":
        mid = base._prep(h60_df)
    if mid is not None and len(mid) >= 60:
        mo, mh, ml, mc = (base._arr(mid, x) for x in ("open", "high", "low", "close"))
        mv, moi = base._arr(mid, "volume"), base._arr(mid, "open_interest")
        matr = base._atr(mh, ml, mc)
        mma20, mma60 = base._sma(mc, 20), base._sma(mc, 60)
        msh, msl, _ = base._state_series(mh, ml, mc, matr)
        mdates = mid["date"].to_numpy(dtype="datetime64[ns]")
    else:
        mid = None
        mo = mh = ml = mc = mv = moi = matr = mma20 = mma60 = None
        msh, msl, mdates = [], [], None

    hh = _rolling_high(h, BREAKOUT_N.get(period, 20))
    ll = _rolling_low(l, BREAKOUT_N.get(period, 20))

    signals: list[dict] = []
    last_exec: dict[str, int] = {}
    last_watch: dict[str, int] = {}
    cooldown = COOLDOWN.get(period, 6)
    min_vol = MIN_VOL.get(period, 1.2)
    warmup = 70 if period == "1d" else 80
    chase_skipped = 0

    for i in range(warmup, n):
        t = d["date"].iloc[i]
        if period == "1d":
            di, mi = i, None
        else:
            di = base._map_daily(ddates, t)
            if di < 70:
                continue
            mi = base._map_h60(mdates, t) if mdates is not None else None
            if mi is not None and mi < 60:
                continue

        atr_i = float(atr[i])
        if not math.isfinite(atr_i) or atr_i <= 0:
            continue

        dbull, dbear = _align(dc, dma20, dma60, di)
        mbull = mbear = False
        if period == "1d":
            if not (dbull or dbear):
                continue
            direction = "long" if dbull else "short"
            level = float(hh[i]) if direction == "long" else float(ll[i])
            if not math.isfinite(level):
                continue
            if direction == "long" and not (c[i] > level):
                continue
            if direction == "short" and not (c[i] < level):
                continue
            trig_name = f"突破前{BREAKOUT_N['1d']}根{'高' if direction == 'long' else '低'}"
            trig_key = "breakout55"
        else:
            if mi is None or mid is None:
                continue
            mbull, mbear = _align(mc, mma20, mma60, mi)
            if period == "60m" and not REQUIRE_DAILY_FOR_60M:
                if not (mbull or mbear):
                    continue
                direction = "long" if mbull else "short"
            else:
                if not ((dbull and mbull) or (dbear and mbear)):
                    continue
                direction = "long" if (dbull and mbull) else "short"
            if period == "60m":
                level = float(hh[i]) if direction == "long" else float(ll[i])
                if not math.isfinite(level):
                    continue
                if direction == "long" and not (c[i] > level):
                    continue
                if direction == "short" and not (c[i] < level):
                    continue
                trig_name = f"突破前{BREAKOUT_N['60m']}根{'高' if direction == 'long' else '低'}"
                trig_key = "breakout20"
            else:
                # 15m 只做日线 + 60m 同向时的回踩确认，不单独做 15m 突破。
                ma20_i = ma20[i]
                if not math.isfinite(ma20_i):
                    continue
                if direction == "long":
                    ok = (l[i] <= ma20_i + 0.25 * atr_i
                          and c[i] >= ma20_i
                          and c[i] > o[i]
                          and c[i] > h[i - 1])
                else:
                    ok = (h[i] >= ma20_i - 0.25 * atr_i
                          and c[i] <= ma20_i
                          and c[i] < o[i]
                          and c[i] < l[i - 1])
                if not ok:
                    continue
                level = float(ma20_i)
                trig_name = "回踩MA20确认" if direction == "long" else "反抽MA20确认"
                trig_key = "pullback_ma20"

        vol = _vol_oi(v, oi, i)
        # 日线/60m 的放量减仓多为换手，不追；15m 回踩时的放量减仓
        # 常常是短线止损盘/减仓盘，保留为 B 观察。
        if vol["grade"] == "churn" and period != "15m":
            continue
        ratio = vol.get("ratio")
        if ratio is None or ratio < min_vol:
            continue
        # 观察信号不占用执行信号的冷却，避免 weak/churn 挡住后面的 A 级机会。
        executable = (period in EXECUTION_PERIODS
                      and vol.get("grade") in ("strong", "ok"))
        last = last_exec if executable else last_watch
        if i - last.get(direction, -10**9) < cooldown:
            continue

        daily_score = _score_at(do, dh, dl, dc, dma20, dma60, di, direction, 5, 10)
        mid_score = None
        if mid is not None and mi is not None:
            mid_score = _score_at(mo, mh, ml, mc, mma20, mma60, mi, direction, 3, 10)
        entry_score = None
        if period == "15m":
            entry_score = _score_at(o, h, l, c, ma20, ma60, i, direction, 3, 3)

        daily_state = _state_from_score(dbull, dbear, daily_score)
        mid_state = None
        if mid is not None and mi is not None:
            mid_state = _state_from_score(mbull, mbear, int(mid_score or 0))
        entry_state = None
        if period == "15m":
            entry_state = _state_from_score(
                direction == "long", direction == "short", int(entry_score or 0)
            )

        # 硬过滤按均线排列；评分为方向化强度，不参与方向放行。
        need_daily_align = (period in ("1d", "15m")
                            or (period == "60m" and REQUIRE_DAILY_FOR_60M))
        if need_daily_align:
            if direction == "long" and not dbull:
                continue
            if direction == "short" and not dbear:
                continue
        if mid is not None and mi is not None:
            if direction == "long" and not mbull:
                continue
            if direction == "short" and not mbear:
                continue

        daily_snap = base._snapshot(
            daily, dh, dl, dc, datr, dma20, dma60, dsh, dsl, di
        )
        mid_snap = None
        if mid is not None and mi is not None:
            mid_snap = base._snapshot(
                mid, mh, ml, mc, matr, mma20, mma60, msh, msl, mi
            )
        if period == "1d":
            prof = base._profile(dh, dl, dc, dv, i)
        elif mid is not None and mi is not None:
            prof = base._profile(mh, ml, mc, mv, mi)
        else:
            prof = base._profile(h, l, c, v, i)
        zones = _zones_for_context(daily_snap, mid_snap, prof, float(c[i]), atr_i, tick)

        # 追价辅助：当前周期收盘相对 MA20 的方向化偏离（ATR 倍数）。
        # 只用于 15m 质量闸门；日线仍以目标空间和最大追价硬规则为主。
        ext_atr = None
        if period == "15m" and math.isfinite(ma20[i]) and atr_i > 0:
            ext_atr = (
                ((c[i] - ma20[i]) if direction == "long" else (ma20[i] - c[i])) / atr_i
            )

        trig = {"name": trig_name, "key": trig_key}
        sig = _make_signal(
            i=i, d=d, o=o, h=h, l=l, c=c,
            direction=direction, daily_state=daily_state, mid_state=mid_state,
            entry_state=entry_state, daily_score=daily_score, mid_score=mid_score,
            entry_score=entry_score, breakout_level=level, trigger=trig,
            vol=vol, zones=zones, atr=atr_i, tick=tick, period=period,
            executable=executable, watch_reason="", ext_atr=ext_atr,
        )
        if sig is None:
            continue

        # 最大追价硬规则：下一根开盘相对信号收盘的不利偏移 > 0.3 ATR，放弃。
        if sig.get("exec_note", "").startswith("下一根开盘"):
            adverse = ((sig["entry"] - sig["signal_close"]) if direction == "long"
                       else (sig["signal_close"] - sig["entry"]))
            if adverse > MAX_CHASE_ATR * atr_i:
                chase_skipped += 1
                continue

        _attach_outcome(sig, h, l, c, bars=40 if period != "15m" else 30, spec=spec)
        signals.append(sig)
        if sig.get("executable"):
            last_exec[direction] = i
        else:
            last_watch[direction] = i

    signals = signals[-500:]

    # 右侧卡片：当前状态 + 最近支撑阻力
    last_i = n - 1
    if period == "1d":
        di, mi = last_i, None
    else:
        di = base._map_daily(ddates, d["date"].iloc[last_i])
        mi = base._map_h60(mdates, d["date"].iloc[last_i]) if mdates is not None else None
    ctx = None
    if 0 <= di < len(daily):
        dbull, dbear = _align(dc, dma20, dma60, di)
        d_long = _score_at(do, dh, dl, dc, dma20, dma60, di, "long", 5, 10)
        d_short = _score_at(do, dh, dl, dc, dma20, dma60, di, "short", 5, 10)
        d_score = d_long if dbull else (d_short if dbear else 0)
        daily_state = _state_from_score(dbull, dbear, d_score)

        mid_state = None
        mbull = mbear = False
        if mid is not None and mi is not None and mi >= 0:
            mbull, mbear = _align(mc, mma20, mma60, mi)
            h_long = _score_at(mo, mh, ml, mc, mma20, mma60, mi, "long", 3, 10)
            h_short = _score_at(mo, mh, ml, mc, mma20, mma60, mi, "short", 3, 10)
            h_score = h_long if mbull else (h_short if mbear else 0)
            mid_state = _state_from_score(mbull, mbear, h_score)

        entry_state = None
        if period == "15m":
            m_long = _score_at(o, h, l, c, ma20, ma60, last_i, "long", 3, 3)
            m_short = _score_at(o, h, l, c, ma20, ma60, last_i, "short", 3, 3)
            m_score = m_long if dbull else (m_short if dbear else 0)
            entry_state = _state_from_score(dbull, dbear, m_score)

        daily_snap = base._snapshot(
            daily, dh, dl, dc, datr, dma20, dma60, dsh, dsl, di
        )
        mid_snap = None
        if mid is not None and mi is not None and mi >= 0:
            mid_snap = base._snapshot(
                mid, mh, ml, mc, matr, mma20, mma60, msh, msl, mi
            )
        close_last = float(c[last_i])
        atr_last = float(atr[last_i]) if math.isfinite(atr[last_i]) else (daily_snap.get("atr") or 0)
        if period == "1d":
            prof = base._profile(dh, dl, dc, dv, last_i)
        elif mid is not None and mi is not None and mi >= 0:
            prof = base._profile(mh, ml, mc, mv, mi)
        else:
            prof = base._profile(h, l, c, v, last_i)
        zones = _zones_for_context(daily_snap, mid_snap, prof, close_last, atr_last, tick) if atr_last else []
        last_sig = signals[-1] if signals else None
        exec_mode = ("60m 观察周期" if period == "60m" else "可执行周期")
        ctx = {
            "strategy": STRATEGY_ID,
            "period": period,
            "period_label": PERIOD_LABEL.get(period, period),
            "execution_mode": exec_mode,
            "daily_state": {
                "key": daily_state["state"],
                "label": daily_state["label"],
                "score": daily_state["score"],
                "regime": daily_state["regime"],
                "allowed": daily_state.get("allowed", []),
            },
            "daily_note": daily_state["note"],
            "mid_state": ({
                "key": mid_state["state"],
                "label": mid_state["label"],
                "score": mid_state["score"],
                "regime": mid_state["regime"],
            } if mid_state else None),
            "entry_state": ({
                "key": entry_state["state"],
                "label": entry_state["label"],
                "score": entry_state["score"],
            } if entry_state else None),
            "zone": (next((z for z in zones if z["score"] >= 2), zones[0])
                     if zones else (last_sig.get("zone") if last_sig else None)),
            "sr": _sr_list(zones) if zones else (last_sig.get("sr") if last_sig else []),
            "last_signal": last_sig,
            "chase_skipped": chase_skipped,
            "note": (
                "v2.1：固定 D/H/M 评分；TP1=2R、TP2=3R；"
                "日线要求近端反向位>=2R且最近关键位评分<=2，15m 要求 D=6/H>=4/偏离MA20<=2ATR；"
                "日线/15m 可执行，60m 默认观察；weak/churn 只观察；"
                "最大追价 0.3 ATR；回放扣手续费/滑点/换月。"
            ),
            "disclaimer": "按趋势/量仓/突破规则回放，不构成投资建议。",
        }

    return {
        "signals": signals,
        "context": ctx,
        "note": (
            "趋势突破 v2.1：日线/60m 同向 + 放量 + 突破；15m 只做顺势回踩确认；"
            "质量闸门：日线近端反向位>=2R且最近关键位评分<=2，15m D=6/H>=4 且偏离MA20<=2ATR；"
            "TP1=2R、TP2=3R；日线/15m 可执行，60m 观察；"
            "只做已收盘K线，规则回放不构成投资建议。"
        ),
    }

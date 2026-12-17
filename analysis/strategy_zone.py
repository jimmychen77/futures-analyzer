"""结构 · 量仓 · 触发：独立交易机会策略（analysis 内）。

口径来自用户修订后的操作手册：
- 日线结构定方向；
- 60m/120m 找支撑/阻力区域（首版用 60m + 日线结构，120m 由数据层按需合成）；
- 当前周期（日线 / 60m / 15m）等收盘 K 线触发；
- 只输出方向、区域、入场、止损、止盈、支撑阻力，不输出仓位/资金建议。

设计约束：
- 不修改 analysis/signals.py 的主程序日线逻辑；
- 只读行情，不写数据；
- 所有判断只用已经收盘的 K 线，避免未来函数；
- 结果用于规则回放，不构成投资建议。
"""

from __future__ import annotations

import math
from bisect import bisect_right
from typing import Optional

import numpy as np
import pandas as pd

STRATEGY_ID = "zone"
SUPPORTED_PERIODS = ("1d", "60m", "15m")

STATE_LABEL = {
    "up": "多头",
    "down": "空头",
    "range": "震荡",
    "transition": "转换",
    "unknown": "数据不足",
}

PERIOD_LABEL = {"1d": "日线", "60m": "60分钟", "15m": "15分钟"}

# 结构止损允许的最大宽度。手册初版是 1.5 ATR；实盘区域通常有 0.3 ATR 宽度，
# 加上缓冲后 1.5 ATR 会过滤掉过多正常回踩，因此首版放宽到 2.5 ATR。
MIN_STOP_ATR = 0.3
MAX_STOP_ATR = 2.5


# ------------------------------------------------------------------ 基础工具

def _prep(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if df is None or len(df) == 0:
        return None
    d = df.copy()
    if "date" not in d.columns:
        return None
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    if "open_interest" not in d.columns:
        d["open_interest"] = 0.0
    for c in ("open", "high", "low", "close", "volume", "open_interest"):
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce")
        else:
            d[c] = np.nan
    d = (
        d.dropna(subset=["date"])
        .drop_duplicates(subset=["date"], keep="last")
        .sort_values("date")
        .reset_index(drop=True)
    )
    return d if len(d) else None


def _arr(d: pd.DataFrame, name: str) -> np.ndarray:
    return pd.to_numeric(d[name], errors="coerce").to_numpy(dtype=float)


def _sma(a: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(a).rolling(n, min_periods=n).mean().to_numpy(dtype=float)


def _atr(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    prev = np.roll(c, 1)
    prev[0] = np.nan
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev), np.abs(l - prev)]), axis=0)
    return pd.Series(tr).rolling(n, min_periods=n).mean().to_numpy(dtype=float)


def _round_tick(v: float, tick: Optional[float], mode: str = "nearest") -> float:
    if v is None or not math.isfinite(float(v)):
        return float(v)
    t = float(tick or 0)
    if t <= 0:
        return round(float(v), 6)
    x = float(v) / t
    if mode == "floor":
        x = math.floor(x + 1e-9)
    elif mode == "ceil":
        x = math.ceil(x - 1e-9)
    else:
        x = round(x)
    return round(x * t, 10)


def _safe(v) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ 摆动点 / 状态

def _swings(h: np.ndarray, l: np.ndarray, left: int = 2, right: int = 2):
    """返回已确认的摆动高/低点索引。

    右侧 right 根走完才确认；这样历史回放不会使用未来数据。
    """
    n = len(h)
    sh: list[int] = []
    sl: list[int] = []
    for i in range(left, n - right):
        wh = h[i - left:i + right + 1]
        wl = l[i - left:i + right + 1]
        if not np.all(np.isfinite(wh)) or not np.all(np.isfinite(wl)):
            continue
        if h[i] == np.max(wh) and int(np.sum(wh == h[i])) == 1:
            sh.append(i)
        if l[i] == np.min(wl) and int(np.sum(wl == l[i])) == 1:
            sl.append(i)
    return sh, sl


def _state_from(hs: np.ndarray, ls: np.ndarray, hs_i: list[int], ls_i: list[int],
                i: int, atr: float) -> str:
    if len(hs) < 2 or len(ls) < 2 or atr is None or not math.isfinite(atr) or atr <= 0:
        return "unknown"
    hh = hs[-1] > hs[-2]
    hl = ls[-1] > ls[-2]
    lh = hs[-1] < hs[-2]
    ll = ls[-1] < ls[-2]
    if hh and hl:
        return "up"
    if lh and ll:
        return "down"
    if len(hs) >= 3 and len(ls) >= 3:
        h_range = float(np.max(hs[-3:]) - np.min(hs[-3:]))
        l_range = float(np.max(ls[-3:]) - np.min(ls[-3:]))
        last_idx = min(hs_i[-3], ls_i[-3])
        if h_range <= 3.0 * atr and l_range <= 3.0 * atr and i - last_idx >= 10:
            return "range"
    return "transition"


def _state_series(h: np.ndarray, l: np.ndarray, c: np.ndarray, atr: np.ndarray):
    sh, sl = _swings(h, l)
    sh_p = h[sh] if sh else np.array([], dtype=float)
    sl_p = l[sl] if sl else np.array([], dtype=float)
    states: list[str] = []
    for i in range(len(h)):
        nh = bisect_right(sh, i - 2)
        nl = bisect_right(sl, i - 2)
        hs = sh_p[max(0, nh - 5):nh]
        ls = sl_p[max(0, nl - 5):nl]
        hs_i = sh[max(0, nh - 5):nh]
        ls_i = sl[max(0, nl - 5):nl]
        states.append(_state_from(hs, ls, hs_i, ls_i, i, atr[i]))
    return sh, sl, states


def _snapshot(d: pd.DataFrame, h: np.ndarray, l: np.ndarray, c: np.ndarray,
              atr: np.ndarray, ma20: np.ndarray, ma60: np.ndarray,
              sh: list[int], sl: list[int], i: int) -> dict:
    i = max(0, min(int(i), len(d) - 1))
    nh = bisect_right(sh, i - 2)
    nl = bisect_right(sl, i - 2)
    shs = [(k, float(h[k])) for k in sh[max(0, nh - 5):nh]]
    sls = [(k, float(l[k])) for k in sl[max(0, nl - 5):nl]]
    ma20v = float(ma20[i]) if math.isfinite(ma20[i]) else None
    ma60v = float(ma60[i]) if math.isfinite(ma60[i]) else None
    ma20_prev = float(ma20[i - 5]) if i >= 5 and math.isfinite(ma20[i - 5]) else None
    ma60_prev = float(ma60[i - 10]) if i >= 10 and math.isfinite(ma60[i - 10]) else None
    slope20 = (ma20v - ma20_prev) if (ma20v is not None and ma20_prev is not None) else None
    slope60 = (ma60v - ma60_prev) if (ma60v is not None and ma60_prev is not None) else None
    prev20_high = float(np.max(h[max(0, i - 20):i])) if i > 0 else None
    prev20_low = float(np.min(l[max(0, i - 20):i])) if i > 0 else None
    swing_state = _state_from(
        np.array([p for _, p in shs], dtype=float),
        np.array([p for _, p in sls], dtype=float),
        [k for k, _ in shs],
        [k for k, _ in sls],
        i, float(atr[i]) if math.isfinite(atr[i]) else 0.0,
    )
    out = {
        "i": i,
        "date": d["date"].iloc[i],
        "close": float(c[i]) if math.isfinite(c[i]) else None,
        "atr": float(atr[i]) if math.isfinite(atr[i]) else None,
        "ma20": ma20v,
        "ma60": ma60v,
        "ma20_slope": slope20,
        "ma60_slope": slope60,
        "prev20_high": prev20_high,
        "prev20_low": prev20_low,
        "swing_highs": shs,
        "swing_lows": sls,
        "last_high": shs[-1][1] if shs else None,
        "last_low": sls[-1][1] if sls else None,
        "swing_state": swing_state,
    }
    return out


def _trend_from_snapshot(snap: Optional[dict]) -> dict:
    """多因子趋势判断：均线位置、均线斜率、20 日突破、摆动结构。

    只用收盘价和已经算好的均线，避免用未来数据。返回的 allowed 直接决定
    当前周期只允许做多、只允许做空，还是区间两端都可以做。
    """
    if not snap:
        return {"state": "unknown", "regime": "mixed", "score": 0,
                "label": "数据不足", "allowed": [], "note": "数据不足"}
    close = snap.get("close")
    ma20 = snap.get("ma20")
    ma60 = snap.get("ma60")
    atr = snap.get("atr")
    if close is None or ma20 is None or ma60 is None or not atr or atr <= 0:
        return {"state": "unknown", "regime": "mixed", "score": 0,
                "label": "数据不足", "allowed": [], "note": "均线数据不足"}

    slope20 = snap.get("ma20_slope") or 0.0
    slope60 = snap.get("ma60_slope") or 0.0
    prev20_high = snap.get("prev20_high")
    prev20_low = snap.get("prev20_low")
    swing = snap.get("swing_state") or "unknown"

    score = 0
    if close > ma20:
        score += 1
    elif close < ma20:
        score -= 1
    if ma20 > ma60:
        score += 1
    elif ma20 < ma60:
        score -= 1
    if close > ma60:
        score += 1
    elif close < ma60:
        score -= 1
    if slope20 > 0.02 * atr:
        score += 1
    elif slope20 < -0.02 * atr:
        score -= 1
    if slope60 > 0.02 * atr:
        score += 1
    elif slope60 < -0.02 * atr:
        score -= 1
    if prev20_high is not None and close > prev20_high:
        score += 1
    elif prev20_low is not None and close < prev20_low:
        score -= 1
    if swing == "up":
        score += 1
    elif swing == "down":
        score -= 1

    if score >= 3:
        state = "up"
    elif score <= -3:
        state = "down"
    else:
        state = "range"

    # 均线排列优先：只要收盘在 MA60 之上且 MA20>MA60，就不再允许做空；
    # 反之不再允许做多。斜率只用于判断强度，不能把明显多头排列翻成空头。
    bull = close > ma60 and ma20 > ma60
    bear = close < ma60 and ma20 < ma60
    if bull:
        regime = "bull"
        # 均线仍多头排列，但评分已经转负：说明在回踩/转弱，先观望，
        # 不硬把“只多”显示成趋势结论。评分非负才允许顺势多。
        allowed = ["long"] if score >= 0 else []
    elif bear:
        regime = "bear"
        allowed = ["short"] if score <= 0 else []
    else:
        regime = "mixed"
        # 过渡区不硬做反向：评分偏多只做多，偏空只做空，真正 0 分才允许两端。
        if score >= 1:
            allowed = ["long"]
        elif score <= -1:
            allowed = ["short"]
        else:
            allowed = ["long", "short"]

    if score >= 6:
        label = "强多"
    elif score >= 3:
        label = "偏多"
    elif score <= -6:
        label = "强空"
    elif score <= -3:
        label = "偏空"
    else:
        label = "震荡"
    note = (
        f"{label}（评分 {score}）：收盘 {close:.2f}，"
        f"MA20 {ma20:.2f}，MA60 {ma60:.2f}，"
        f"MA20 斜率 {slope20:+.2f}，MA60 斜率 {slope60:+.2f}"
    )
    return {"state": state, "regime": regime, "score": int(score),
            "label": label, "allowed": allowed, "note": note}


def _fib_levels(snap: dict) -> list[tuple[float, str]]:
    hi, lo, atr = snap.get("last_high"), snap.get("last_low"), snap.get("atr")
    if hi is None or lo is None or atr is None or hi <= lo or (hi - lo) < atr:
        return []
    rng = hi - lo
    return [(hi - 0.5 * rng, "Fib 0.5"), (hi - 0.618 * rng, "Fib 0.618")]


# ------------------------------------------------------------------ 支撑/阻力

def _profile(h: np.ndarray, l: np.ndarray, c: np.ndarray, v: np.ndarray,
             end: int, lookback: int = 120, bins: int = 24) -> list[tuple[float, str]]:
    start = max(0, end - lookback + 1)
    hh, ll, cc, vv = h[start:end + 1], l[start:end + 1], c[start:end + 1], v[start:end + 1]
    ok = np.isfinite(hh) & np.isfinite(ll) & np.isfinite(cc) & np.isfinite(vv) & (vv > 0)
    if int(ok.sum()) < 10:
        return []
    hh, ll, cc, vv = hh[ok], ll[ok], cc[ok], vv[ok]
    lo, hi = float(np.min(ll)), float(np.max(hh))
    if hi <= lo:
        return []
    typ = (hh + ll + cc) / 3.0
    hist, edges = np.histogram(typ, bins=bins, range=(lo, hi), weights=vv)
    if not np.any(hist > 0):
        return []
    k = int(np.argmax(hist))
    poc = float((edges[k] + edges[k + 1]) / 2.0)
    order = np.argsort(hist)[::-1]
    total = float(np.sum(hist))
    acc = 0.0
    chosen: list[int] = []
    for idx in order:
        chosen.append(int(idx))
        acc += float(hist[idx])
        if acc >= total * 0.70:
            break
    vah = float(edges[max(chosen) + 1])
    val = float(edges[min(chosen)])
    out = [(poc, "成交量POC"), (vah, "价值区上沿"), (val, "价值区下沿")]
    # 去重，避免同一价位重复计分
    seen: set[float] = set()
    uniq = []
    for p, s in out:
        key = round(p, 6)
        if key not in seen:
            seen.add(key)
            uniq.append((p, s))
    return uniq


def _candidate_levels(daily: Optional[dict], mid: Optional[dict],
                      prof: list[tuple[float, str]], close: float, atr: float,
                      tick: Optional[float]) -> list[dict]:
    out: list[dict] = []
    lim = 6.0 * atr
    min_tick = max(float(tick or 0), 1e-9)

    def add(price, source, category, kind):
        p = _safe(price)
        if p is None or abs(p - close) > lim:
            return
        out.append({"p": p, "source": source, "cat": category, "kind": kind})

    if daily:
        for _, p in daily.get("swing_highs") or []:
            add(p, "日线摆动高", "日线结构", "high")
        for _, p in daily.get("swing_lows") or []:
            add(p, "日线摆动低", "日线结构", "low")
        add(daily.get("ma20"), "日线MA20", "均线", "ma")
        add(daily.get("ma60"), "日线MA60", "均线", "ma")
        for p, s in _fib_levels(daily):
            add(p, s, "斐波", "fib")

    if mid:
        for _, p in mid.get("swing_highs") or []:
            add(p, "60m摆动高", "60m结构", "high")
        for _, p in mid.get("swing_lows") or []:
            add(p, "60m摆动低", "60m结构", "low")
        add(mid.get("ma20"), "60mMA20", "均线", "ma")
        add(mid.get("ma60"), "60mMA60", "均线", "ma")

    for p, s in prof:
        add(p, s, "成交量", "poc")

    # 最小变动价位过滤：同一 tick 内只保留一个来源，避免假共振
    out.sort(key=lambda x: x["p"])
    dedup: list[dict] = []
    for it in out:
        if dedup and abs(it["p"] - dedup[-1]["p"]) < min_tick * 0.5:
            # 保留分类不同的来源；同一分类只留第一个
            if it["cat"] not in {d["cat"] for d in dedup}:
                dedup.append(it)
        else:
            dedup.append(it)
    return dedup


def _build_zones(levels: list[dict], close: float, atr: float,
                 tick: Optional[float]) -> list[dict]:
    if not levels or atr is None or not math.isfinite(atr) or atr <= 0:
        return []
    levels = sorted(levels, key=lambda x: x["p"])
    tol = 0.5 * atr
    clusters: list[list[dict]] = []
    for it in levels:
        if not clusters or it["p"] - clusters[-1][-1]["p"] > tol:
            clusters.append([it])
        else:
            clusters[-1].append(it)

    zones: list[dict] = []
    for cl in clusters:
        prices = np.array([x["p"] for x in cl], dtype=float)
        center = float(np.mean(prices))
        cats = sorted({x["cat"] for x in cl})
        score = len(cats)
        # 单来源区域不用于入场，但可以用于止盈目标；因此这里保留，
        # 由 _select_zone 再要求 score >= 2。
        width = max(0.3 * atr, 2.0 * float(tick or 0))
        width = min(width, 1.0 * atr)
        spread = float(np.max(prices) - np.min(prices))
        if spread > width:
            width = min(1.0 * atr, spread + 0.2 * atr)
        low, high = float(center - width / 2.0), float(center + width / 2.0)
        flipped = False
        for x in cl:
            if x["kind"] == "high" and x["p"] < close - 0.1 * atr:
                flipped = True
            if x["kind"] == "low" and x["p"] > close + 0.1 * atr:
                flipped = True
        ztype = "support" if center <= close else "resistance"
        strength = min(5, score + (1 if "日线结构" in cats else 0))
        zones.append({
            "center": round(center, 6),
            "low": round(low, 6),
            "high": round(high, 6),
            "type": ztype,
            "label": ("翻转支撑" if flipped and ztype == "support"
                      else "翻转阻力" if flipped and ztype == "resistance"
                      else "支撑" if ztype == "support" else "阻力"),
            "score": int(score),
            "strength": int(strength),
            "sources": "、".join(cats),
            "flipped": bool(flipped),
            "dist_atr": float(round(abs(center - close) / atr, 3)),
        })
    zones.sort(key=lambda z: (z["dist_atr"], -z["score"]))
    return zones


def _select_zone(zones: list[dict], direction: str, close: float, atr: float,
                 min_score: int = 2) -> Optional[dict]:
    if direction == "long":
        cands = [
            z for z in zones
            if z["type"] == "support" and z["score"] >= min_score
            and z["low"] <= close + 0.15 * atr
            and z["high"] >= close - 1.2 * atr
        ]
    else:
        cands = [
            z for z in zones
            if z["type"] == "resistance" and z["score"] >= min_score
            and z["high"] >= close - 0.15 * atr
            and z["low"] <= close + 1.2 * atr
        ]
    if not cands:
        return None
    cands.sort(key=lambda z: (-z["score"], z["dist_atr"]))
    return cands[0]


def _zone_touched(z: dict, o: float, h: float, l: float, c: float,
                  direction: str, atr: float) -> bool:
    tol = 0.15 * atr
    if direction == "long":
        return (l <= z["high"] + tol and h >= z["low"] - tol
                and c >= z["low"] - 0.05 * atr)
    return (h >= z["low"] - tol and l <= z["high"] + tol
            and c <= z["high"] + 0.05 * atr)


# ------------------------------------------------------------------ 触发 / 量仓

def _detect_trigger(o, h, l, c, i: int, atr: float) -> list[dict]:
    if i < 3 or atr is None or not math.isfinite(atr) or atr <= 0:
        return []
    out: list[dict] = []
    body = abs(c[i] - o[i])
    rng = h[i] - l[i]
    if rng <= 0:
        return out
    pos = (c[i] - l[i]) / rng
    pbody = abs(c[i - 1] - o[i - 1])
    lower = min(o[i], c[i]) - l[i]
    upper = h[i] - max(o[i], c[i])
    long = None
    short = None

    # 多：按“吞没 > 外包 > 三根新高 > 长下影 > 强势阳线”取第一个。
    if (c[i] > o[i] and c[i - 1] < o[i - 1]
            and o[i] <= c[i - 1] and c[i] >= o[i - 1]
            and body >= pbody * 0.8 and pos >= 0.55):
        long = ("阳包阴", "bull_engulf")
    elif c[i] > o[i] and c[i] > h[i - 1] and pos >= 0.55:
        long = ("外包阳线", "bull_outside")
    elif c[i] > o[i] and c[i] > float(np.max(h[i - 3:i])) and pos >= 0.55:
        long = ("三根新高", "bull_break3")
    elif lower >= max(0.3 * atr, 1.5 * body) and pos >= 0.55:
        long = ("长下影", "bull_shadow")
    elif c[i] > o[i] and body >= 0.25 * atr and pos >= 0.60:
        long = ("强势阳线", "bull_close")

    # 空：对称。
    if (c[i] < o[i] and c[i - 1] > o[i - 1]
            and o[i] >= c[i - 1] and c[i] <= o[i - 1]
            and body >= pbody * 0.8 and pos <= 0.45):
        short = ("阴包阳", "bear_engulf")
    elif c[i] < o[i] and c[i] < l[i - 1] and pos <= 0.45:
        short = ("外包阴线", "bear_outside")
    elif c[i] < o[i] and c[i] < float(np.min(l[i - 3:i])) and pos <= 0.45:
        short = ("三根新低", "bear_break3")
    elif upper >= max(0.3 * atr, 1.5 * body) and pos <= 0.45:
        short = ("长上影", "bear_shadow")
    elif c[i] < o[i] and body >= 0.25 * atr and pos <= 0.40:
        short = ("强势阴线", "bear_close")

    if long:
        out.append({"dir": "long", "name": long[0], "key": long[1]})
    if short:
        out.append({"dir": "short", "name": short[0], "key": short[1]})
    return out


def _vol_oi(v: np.ndarray, oi: np.ndarray, i: int) -> dict:
    if i < 20:
        return {"ratio": None, "oi5": None, "grade": "none", "text": "数据不足"}
    base = float(np.nanmean(v[i - 20:i]))
    ratio = float(v[i] / base) if base > 0 and math.isfinite(v[i]) else None
    oi5 = None
    if i >= 5 and math.isfinite(oi[i]) and math.isfinite(oi[i - 5]) and oi[i - 5] > 0:
        oi5 = (float(oi[i]) / float(oi[i - 5]) - 1.0) * 100.0
    if ratio is None or ratio < 1.0:
        return {"ratio": ratio, "oi5": oi5, "grade": "none", "text": "量能不足"}
    if ratio >= 1.8 and oi5 is not None and oi5 < -1.0:
        return {"ratio": ratio, "oi5": oi5, "grade": "churn", "text": "放量减仓/换手，不追"}
    if ratio >= 1.5 and oi5 is not None and oi5 > 0.2:
        return {"ratio": ratio, "oi5": oi5, "grade": "strong",
                "text": f"量能 {ratio:.2f}×，5期持仓 {oi5:+.2f}%"}
    return {"ratio": ratio, "oi5": oi5, "grade": "weak",
            "text": f"量能 {ratio:.2f}×，5期持仓 " + ("—" if oi5 is None else f"{oi5:+.2f}%")}


# ------------------------------------------------------------------ 目标 / 信号

def _targets(zones: list[dict], entry: float, risk: float,
             direction: str, atr: float) -> dict:
    """优先用结构位，找不到足够空间时用测量目标补足。

    结构目标仍然要求至少 1R / 2R；测量目标只是避免“方向对但没有止盈位”
    导致完全不出信号，会在 reasons 和 tp_basis 里明确标注。
    """
    if direction == "long":
        cands = sorted(
            [z for z in zones if z["type"] == "resistance" and z["center"] > entry + 0.25 * atr],
            key=lambda z: z["center"],
        )
        tp1z = next((z for z in cands if z["center"] - entry >= risk), None)
        tp2z = next(
            (z for z in cands
             if z["center"] - entry >= 2.0 * risk
             and (tp1z is None or z["center"] >= tp1z["center"] + 0.4 * atr)),
            None,
        )
        tp1 = tp1z["center"] if tp1z else entry + 1.5 * risk
        tp2 = tp2z["center"] if tp2z else max(entry + 2.5 * risk, tp1 + 0.5 * atr)
        return {
            "tp1": tp1, "tp2": tp2,
            "tp1_zone": tp1z, "tp2_zone": tp2z,
            "tp1_basis": "结构位" if tp1z else "测量目标",
            "tp2_basis": "结构位" if tp2z else "测量目标",
        }
    cands = sorted(
        [z for z in zones if z["type"] == "support" and z["center"] < entry - 0.25 * atr],
        key=lambda z: -z["center"],
    )
    tp1z = next((z for z in cands if entry - z["center"] >= risk), None)
    tp2z = next(
        (z for z in cands
         if entry - z["center"] >= 2.0 * risk
         and (tp1z is None or z["center"] <= tp1z["center"] - 0.4 * atr)),
        None,
    )
    tp1 = tp1z["center"] if tp1z else entry - 1.5 * risk
    tp2 = tp2z["center"] if tp2z else min(entry - 2.5 * risk, tp1 - 0.5 * atr)
    return {
        "tp1": tp1, "tp2": tp2,
        "tp1_zone": tp1z, "tp2_zone": tp2z,
        "tp1_basis": "结构位" if tp1z else "测量目标",
        "tp2_basis": "结构位" if tp2z else "测量目标",
    }


def _make_signal(*, i: int, d: pd.DataFrame, o, h, l, c, v, oi,
                 direction: str, trend: dict, mid_trend: Optional[dict],
                 zone: dict, trigger: dict, vol: dict, zones: list[dict],
                 atr: float, tick: Optional[float], period: str) -> Optional[dict]:
    entry = float(c[i])
    if not math.isfinite(entry) or entry <= 0:
        return None
    buf = max(0.15 * atr, 2.0 * float(tick or 0))
    if direction == "long":
        struct_stop = min(float(l[i]), zone["low"]) - buf
        stop = min(struct_stop, entry - MIN_STOP_ATR * atr)
        risk = entry - stop
        if risk <= 0 or risk > MAX_STOP_ATR * atr:
            return None
        entry = _round_tick(entry, tick)
        stop = _round_tick(stop, tick, "floor")
        risk = entry - stop
        if risk <= 0:
            return None
        tg = _targets(zones, entry, risk, direction, atr)
        tp1 = _round_tick(tg["tp1"], tick, "floor")
        tp2 = _round_tick(tg["tp2"], tick, "floor")
        if tp1 <= entry or tp2 <= tp1:
            return None
        rr1 = (tp1 - entry) / risk
        rr2 = (tp2 - entry) / risk
    else:
        struct_stop = max(float(h[i]), zone["high"]) + buf
        stop = max(struct_stop, entry + MIN_STOP_ATR * atr)
        risk = stop - entry
        if risk <= 0 or risk > MAX_STOP_ATR * atr:
            return None
        entry = _round_tick(entry, tick)
        stop = _round_tick(stop, tick, "ceil")
        risk = stop - entry
        if risk <= 0:
            return None
        tg = _targets(zones, entry, risk, direction, atr)
        tp1 = _round_tick(tg["tp1"], tick, "ceil")
        tp2 = _round_tick(tg["tp2"], tick, "ceil")
        if tp1 >= entry or tp2 >= tp1:
            return None
        rr1 = (entry - tp1) / risk
        rr2 = (entry - tp2) / risk

    if rr1 < 1.0 - 1e-6 or rr2 < 2.0 - 1e-6:
        return None

    regime = trend.get("regime", "mixed")
    trend_score = int(trend.get("score", 0))
    if regime == "bull":
        code, label = "Z1", "顺势回踩多"
    elif regime == "bear":
        code, label = "Z2", "顺势反弹空"
    elif direction == "long":
        code, label = "Z3", "区间下沿试多"
    else:
        code, label = "Z4", "区间上沿试空"

    grade = "A" if (trend_score >= 4 and zone["score"] >= 3
                    and vol["grade"] == "strong") else "B"
    reasons = [
        f"日线趋势：{trend.get('label', '—')}（评分 {trend_score}）",
        trend.get("note", ""),
    ]
    if mid_trend:
        reasons.append(f"中级别：{mid_trend.get('label', '—')}（评分 {mid_trend.get('score', 0)}）")
    reasons += [
        f"价格进入{zone['label']} {zone['low']:.2f}～{zone['high']:.2f}"
        f"（{zone['sources']}，{zone['score']}分，强度{zone['strength']}）",
        f"{PERIOD_LABEL.get(period, period)}触发：{trigger['name']}；{vol['text']}",
        f"止损 {stop:.2f}（结构外），TP1 {tp1:.2f}（{rr1:.2f}R，{tg.get('tp1_basis', '结构位')}），"
        f"TP2 {tp2:.2f}（{rr2:.2f}R，{tg.get('tp2_basis', '结构位')}）",
        "只做已收盘 K 线；规则回放，不构成投资建议。",
    ]
    sr = [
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
    return {
        "i": int(i),
        "d": d["date"].iloc[i].strftime("%Y-%m-%d" if period == "1d" else "%Y-%m-%d %H:%M"),
        "dir": direction,
        "type": code,
        "label": label,
        "quality": grade,
        "grade": grade,
        "position": "—",
        "entry": round(float(entry), 6),
        "entry_zone": [round(entry - 0.1 * atr, 6), round(entry + 0.1 * atr, 6)],
        "max_chase": round(0.2 * atr, 6),
        "stop": round(float(stop), 6),
        "tp1": round(float(tp1), 6),
        "tp2": round(float(tp2), 6),
        "risk": round(float(risk), 6),
        "risk_pct": round(float(risk / entry * 100.0), 2) if entry else None,
        "rr1": round(float(rr1), 2),
        "rr2": round(float(rr2), 2),
        "atr": round(float(atr), 6),
        "trend_score": trend_score,
        "trend_label": trend.get("label", ""),
        "regime": regime,
        "mid_trend": mid_trend,
        "tp1_basis": tg.get("tp1_basis", "结构位"),
        "tp2_basis": tg.get("tp2_basis", "结构位"),
        "zone": zone,
        "trigger": {"name": trigger["name"], "key": trigger["key"], **vol},
        "sr": sr,
        "reasons": reasons,
        "strategy": STRATEGY_ID,
        "period": period,
    }


def _attach_outcome(sig: dict, h: np.ndarray, l: np.ndarray, c: np.ndarray,
                    bars: int = 30) -> None:
    i = sig["i"]
    n = len(c)
    entry, stop, tp1, tp2, risk = sig["entry"], sig["stop"], sig["tp1"], sig["tp2"], sig["risk"]
    long = sig["dir"] == "long"
    end = min(n, i + 1 + bars)
    for j in range(i + 1, end):
        if long:
            if l[j] <= stop:
                sig.update(result="止损", result_i=j - i, result_r=-1.0)
                return
            if h[j] >= tp2:
                sig.update(result="止盈2", result_i=j - i,
                           result_r=round((tp2 - entry) / risk, 2))
                return
            if h[j] >= tp1:
                sig.update(result="止盈1", result_i=j - i,
                           result_r=round((tp1 - entry) / risk, 2))
                return
        else:
            if h[j] >= stop:
                sig.update(result="止损", result_i=j - i, result_r=-1.0)
                return
            if l[j] <= tp2:
                sig.update(result="止盈2", result_i=j - i,
                           result_r=round((entry - tp2) / risk, 2))
                return
            if l[j] <= tp1:
                sig.update(result="止盈1", result_i=j - i,
                           result_r=round((entry - tp1) / risk, 2))
                return
    last = c[end - 1] if end > 0 else entry
    r = ((last - entry) / risk) if long else ((entry - last) / risk)
    sig.update(result=("待触发" if i >= n - 1 else "未决"), result_i=end - 1 - i,
               result_r=round(float(r), 2))


# ------------------------------------------------------------------ 周期映射

def _map_daily(dates: np.ndarray, t) -> int:
    day = np.datetime64(pd.Timestamp(t).normalize())
    return int(np.searchsorted(dates, day, side="left")) - 1


def _map_h60(dates: np.ndarray, t) -> int:
    return int(np.searchsorted(dates, np.datetime64(pd.Timestamp(t)), side="right")) - 1


def _state_note(snap: dict, state: str) -> str:
    hi, lo = snap.get("last_high"), snap.get("last_low")
    bits = [STATE_LABEL.get(state, state)]
    if hi is not None and lo is not None:
        bits.append(f"最近摆动高 {hi:.2f} / 低 {lo:.2f}")
    return "；".join(bits)


# ------------------------------------------------------------------ 对外入口

def compute(df: pd.DataFrame, period: str = "1d",
            daily_df: Optional[pd.DataFrame] = None,
            h60_df: Optional[pd.DataFrame] = None,
            tick: Optional[float] = None) -> dict:
    """计算结构触发策略。

    返回 {signals, context, note}；signals 的 i 是传入 df 的全局索引。
    """
    period = (period or "1d").strip()
    if period not in SUPPORTED_PERIODS:
        return {
            "signals": [],
            "context": None,
            "note": f"结构触发策略只支持日线 / 60分钟 / 15分钟；当前为 {period}。",
        }

    d = _prep(df)
    daily = _prep(daily_df) if daily_df is not None else d
    if d is None or daily is None or len(d) < 80 or len(daily) < 80:
        return {
            "signals": [],
            "context": None,
            "note": "数据不足：结构触发策略至少需要 80 根日线和 80 根当前周期 K 线。",
        }

    o, h, l, c = (_arr(d, x) for x in ("open", "high", "low", "close"))
    v, oi = _arr(d, "volume"), _arr(d, "open_interest")
    atr = _atr(h, l, c)
    n = len(d)

    do, dh, dl, dc = (_arr(daily, x) for x in ("open", "high", "low", "close"))
    dv, doi = _arr(daily, "volume"), _arr(daily, "open_interest")
    datr = _atr(dh, dl, dc)
    dma20, dma60 = _sma(dc, 20), _sma(dc, 60)
    dsh, dsl, dstates = _state_series(dh, dl, dc, datr)
    ddates = daily["date"].to_numpy(dtype="datetime64[ns]")

    mid = None
    if period in ("60m", "15m"):
        if period == "60m":
            mid = d
        else:
            mid = _prep(h60_df)
        if mid is not None and len(mid) >= 60:
            mo, mh, ml, mc = (_arr(mid, x) for x in ("open", "high", "low", "close"))
            mv, moi = _arr(mid, "volume"), _arr(mid, "open_interest")
            matr = _atr(mh, ml, mc)
            mma20, mma60 = _sma(mc, 20), _sma(mc, 60)
            msh, msl, mstates = _state_series(mh, ml, mc, matr)
            mdates = mid["date"].to_numpy(dtype="datetime64[ns]")
        else:
            mid = None
    if mid is None:
        mh = ml = mc = mv = moi = matr = mma20 = mma60 = None
        msh, msl, mstates, mdates = [], [], [], None

    signals: list[dict] = []
    last_dir: dict[str, int] = {}
    cooldown = 3 if period == "1d" else 5

    for i in range(60, n):
        t = d["date"].iloc[i]
        if period == "1d":
            di = i
            hj = None
        else:
            di = _map_daily(ddates, t)
            if di < 60:
                continue
            hj = _map_h60(mdates, t) if mdates is not None else None
            if hj is not None and hj < 60:
                continue

        # 先用日线多因子趋势决定“只能做多 / 只能做空 / 区间两端”。
        daily_snap = _snapshot(daily, dh, dl, dc, datr, dma20, dma60, dsh, dsl, di)
        trend = _trend_from_snapshot(daily_snap)
        allowed = trend["allowed"]
        if not allowed:
            continue
        # 15 分钟噪音最大：日线只有弱震荡（-2～2 分）时不出手，
        # 避免在 15 分钟图上频繁做双向、看起来“趋势乱”。
        if period == "15m" and trend["regime"] == "mixed" and abs(trend["score"]) < 3:
            continue

        atr_i = atr[i]
        if not math.isfinite(atr_i) or atr_i <= 0:
            continue
        vol = _vol_oi(v, oi, i)
        if vol["grade"] in ("none", "churn"):
            continue
        triggers = _detect_trigger(o, h, l, c, i, atr_i)
        if not triggers:
            continue

        mid_snap = None
        mid_trend = None
        if period == "1d":
            prof = _profile(dh, dl, dc, dv, i)
        else:
            if mid is not None and hj is not None and hj >= 0:
                mid_snap = _snapshot(mid, mh, ml, mc, matr, mma20, mma60, msh, msl, hj)
                mid_trend = _trend_from_snapshot(mid_snap)
                prof = _profile(mh, ml, mc, mv, hj)
            else:
                prof = _profile(h, l, c, v, i)
        levels = _candidate_levels(daily_snap, mid_snap, prof, float(c[i]), atr_i, tick)
        zones = _build_zones(levels, float(c[i]), atr_i, tick)
        if not zones:
            continue
        min_zone = 1 if (trend["score"] >= 4 and vol["grade"] == "strong") else 2

        for trig in triggers:
            direction = trig["dir"]
            if direction not in allowed:
                continue
            if i - last_dir.get(direction, -999) < cooldown:
                continue
            zone = _select_zone(zones, direction, float(c[i]), atr_i, min_score=min_zone)
            if zone is None or not _zone_touched(zone, o[i], h[i], l[i], c[i], direction, atr_i):
                continue
            sig = _make_signal(
                i=i, d=d, o=o, h=h, l=l, c=c, v=v, oi=oi,
                direction=direction, trend=trend, mid_trend=mid_trend,
                zone=zone, trigger=trig, vol=vol, zones=zones,
                atr=atr_i, tick=tick, period=period,
            )
            if sig is None:
                continue
            _attach_outcome(sig, h, l, c)
            signals.append(sig)
            last_dir[direction] = i

    signals = signals[-500:]

    # 当前状态 / 最近区域（用于右侧卡片，即使当前窗口没有信号也显示）
    last_i = n - 1
    if period == "1d":
        di = last_i
        hj = None
    else:
        di = _map_daily(ddates, d["date"].iloc[last_i])
        hj = _map_h60(mdates, d["date"].iloc[last_i]) if mdates is not None else None
    ctx = None
    if 0 <= di < len(daily):
        daily_snap = _snapshot(daily, dh, dl, dc, datr, dma20, dma60, dsh, dsl, di)
        trend = _trend_from_snapshot(daily_snap)
        if period == "1d":
            mid_snap = None
            mid_trend = None
            prof = _profile(dh, dl, dc, dv, last_i)
        else:
            mid_snap = (_snapshot(mid, mh, ml, mc, matr, mma20, mma60, msh, msl, hj)
                        if (mid is not None and hj is not None and hj >= 0) else None)
            mid_trend = _trend_from_snapshot(mid_snap) if mid_snap else None
            prof = (_profile(mh, ml, mc, mv, hj)
                    if (mid is not None and hj is not None and hj >= 0)
                    else _profile(h, l, c, v, last_i))
        atr_last = atr[last_i] if math.isfinite(atr[last_i]) else (daily_snap.get("atr") or 0)
        levels = _candidate_levels(daily_snap, mid_snap, prof, float(c[last_i]), atr_last, tick) if atr_last else []
        zones = _build_zones(levels, float(c[last_i]), atr_last, tick) if atr_last else []
        last_sig = signals[-1] if signals else None
        ctx = {
            "strategy": STRATEGY_ID,
            "period": period,
            "period_label": PERIOD_LABEL.get(period, period),
            "daily_state": {
                "key": trend["state"],
                "label": trend["label"],
                "score": trend["score"],
                "regime": trend["regime"],
                "allowed": trend["allowed"],
            },
            "daily_note": trend["note"],
            "mid_state": ({
                "key": mid_trend["state"],
                "label": mid_trend["label"],
                "score": mid_trend["score"],
                "regime": mid_trend["regime"],
            } if mid_trend else None),
            "zone": (next((z for z in zones if z["score"] >= 2), zones[0])
                     if zones else (last_sig.get("zone") if last_sig else None)),
            "sr": [
                {"type": z["label"], "center": z["center"], "low": z["low"], "high": z["high"],
                 "score": z["score"], "sources": z["sources"], "dist_atr": z["dist_atr"]}
                for z in zones[:8]
            ] if zones else (last_sig.get("sr") if last_sig else []),
            "last_signal": last_sig,
            "note": "日线趋势定方向（均线位置+斜率+摆动结构+20日突破）；60m/15m 找区域；当前周期等收盘触发。",
            "disclaimer": "按结构/量仓/触发规则回放，不构成投资建议。",
        }

    return {
        "signals": signals,
        "context": ctx,
        "note": "结构触发策略：多因子日线趋势定方向 · 60m/15m 找区域 · 当前周期触发；只做已收盘 K 线，规则回放不构成投资建议。",
    }

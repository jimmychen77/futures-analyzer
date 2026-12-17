"""AI 辅助画线与结构分析。

只读取本地行情，不写行情；所有锚点都来自已经收盘的 K 线：
- 摆动点由 strategy_zone._swings 确认（右侧 2 根走完才算）；
- 支撑/阻力来自 strategy_zone 的区域聚类；
- AI 只允许在候选线里选择，避免模型凭空编日期/价格。

输出同时包含：
- AI/规则给出的方向、结构、事实/推断；
- 可交给前端绘制的趋势线、支撑线、阻力线；
- 交易计划（入场区、触发、失效、目标、盈亏比），不包含仓位/资金/手数。

如果 AI 未配置或调用失败，会退回纯规则结果，并明确标记 ai_used=false。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

import numpy as np
import pandas as pd

from . import datahub
from . import strategy_zone as base

DISCLAIMER = "规则回放，不构成投资建议。"
SUPPORTED_PERIODS = ("1d", "60m", "15m")
PERIOD_LABEL = {"1d": "日线", "60m": "60分钟", "15m": "15分钟"}

SYSTEM_PROMPT = """你是期货图表结构分析师，严格按《职业期货主观交易操作手册 V5.1》工作：
1. 日线定方向，60 分钟画关键区域，15 分钟只做触发；高级别结构优先，低级别不能推翻未经证实的高级结构。
2. 只用已收盘 K 线。只根据用户给出的行情、摆动点和候选线做判断；不得编造日期、价格或成交量。
3. 结构：HH/HL 为上涨，LH/LL 为下跌，其余为震荡/转换。趋势线必须连接两个已确认摆动低点（上涨）或两个已确认摆动高点（下跌）；支撑/阻力画在候选区域中心，不要画太多线。
4. 只建议两类机会：A=顺势回调到支撑/阻力后出现触发；B=突破后回踩确认。不要追突破，不要在区间中间开仓。没有触发就明确等待。
5. 止损放在结构极值外侧；目标用最近反向区域。若目标空间不足 2R、止损距离超过 2.5 ATR、或价格离入场区太远，必须输出 wait。
6. 只输出方向、区域、入场、触发、失效、目标、盈亏比；不输出仓位、手数、资金管理。
7. 区分事实（数据）与推断（可能路径）；没有优势时明确 no_trade。
8. 只输出 JSON，不要 Markdown、不要代码块、不要解释 JSON 之外的内容。"""

OUTPUT_SCHEMA = """{
  "bias": "long|short|neutral",
  "structure": "up|down|range|transition",
  "confidence": 0,
  "summary": "一句话结论",
  "facts": ["只写数据事实"],
  "inferences": ["条件式推断"],
  "lines": [{"candidate_id": "trend_up", "label": "上升趋势线"}],
  "trade": {
    "side": "long|short|wait",
    "entry_low": 0,
    "entry_high": 0,
    "trigger": "触发条件",
    "stop": 0,
    "target1": 0,
    "target2": 0,
    "why": "为什么做/不做",
    "cancel": ["取消条件"]
  },
  "no_trade": ["没有交易的理由"]
}"""

_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 300


# ------------------------------------------------------------------ 基础格式化

def _finite(v) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _r(v, n: int = 6) -> Optional[float]:
    x = _finite(v)
    return round(x, n) if x is not None else None


def _price(v) -> Optional[float]:
    """价格必须是正数；AI 常用 0 表示“没有”，不能当成有效价位。"""
    x = _finite(v)
    return x if x is not None and x > 0 else None


def _t(ts, period: str) -> str:
    try:
        x = pd.Timestamp(ts)
    except Exception:
        return str(ts)
    return x.strftime("%Y-%m-%d" if period == "1d" else "%Y-%m-%d %H:%M")


def _arr(d: pd.DataFrame, name: str) -> np.ndarray:
    return pd.to_numeric(d[name], errors="coerce").to_numpy(dtype=float)


def _ctx_from_df(df: Optional[pd.DataFrame], period: str) -> Optional[dict]:
    d = base._prep(df)
    if d is None or len(d) < 25:
        return None
    o, h, l, c = (_arr(d, "open"), _arr(d, "high"), _arr(d, "low"), _arr(d, "close"))
    v, oi = _arr(d, "volume"), _arr(d, "open_interest")
    atr = base._atr(h, l, c)
    ma20, ma60 = base._sma(c, 20), base._sma(c, 60)
    sh, sl = base._swings(h, l)
    i = len(d) - 1
    snap = base._snapshot(d, h, l, c, atr, ma20, ma60, sh, sl, i)
    trend = base._trend_from_snapshot(snap)
    if snap.get("atr") is None or not math.isfinite(float(snap["atr"])):
        # 极端情况下用最近 20 根振幅兜底，保证画线/区域仍有尺度。
        hi = np.nanmax(h[max(0, i - 19):i + 1])
        lo = np.nanmin(l[max(0, i - 19):i + 1])
        snap["atr"] = float((hi - lo) / 4.0) if math.isfinite(hi - lo) else 0.0
    return {
        "df": d, "period": period, "o": o, "h": h, "l": l, "c": c, "v": v, "oi": oi,
        "atr": atr, "ma20": ma20, "ma60": ma60, "sh": sh, "sl": sl,
        "snap": snap, "trend": trend, "last_i": i,
    }


def _public_snap(ctx: Optional[dict]) -> Optional[dict]:
    if not ctx:
        return None
    s = ctx["snap"]
    tr = ctx["trend"]
    d = ctx["df"]
    period = ctx["period"]
    swings = lambda arr: [
        {"i": int(k), "t": _t(d["date"].iloc[k], period), "p": _r(p)}
        for k, p in (arr or [])
    ]
    return {
        "period": period,
        "as_of": _t(s.get("date"), period),
        "close": _r(s.get("close")),
        "atr": _r(s.get("atr")),
        "ma20": _r(s.get("ma20")),
        "ma60": _r(s.get("ma60")),
        "prev20_high": _r(s.get("prev20_high")),
        "prev20_low": _r(s.get("prev20_low")),
        "swing_highs": swings(s.get("swing_highs")),
        "swing_lows": swings(s.get("swing_lows")),
        "swing_state": s.get("swing_state"),
        "state": tr.get("state"),
        "label": tr.get("label"),
        "score": tr.get("score"),
        "allowed": tr.get("allowed") or [],
        "note": tr.get("note"),
    }


def _rows(df: pd.DataFrame, n: int, period: str) -> list[list]:
    out = []
    for _, r in df.tail(max(1, n)).iterrows():
        out.append([
            _t(r.get("date"), period),
            _r(r.get("open")), _r(r.get("high")), _r(r.get("low")), _r(r.get("close")),
            int(float(r.get("volume") or 0)), int(float(r.get("open_interest") or 0)),
        ])
    return out


# ------------------------------------------------------------------ 区域 / 候选线

def _zones(cur: dict, daily: Optional[dict], mid: Optional[dict], tick: Optional[float]) -> list[dict]:
    s = cur["snap"]
    close, atr = s.get("close"), s.get("atr")
    if close is None or atr is None or atr <= 0:
        return []
    if cur["period"] == "1d":
        prof_src = cur
    else:
        prof_src = mid or cur
    p = prof_src["snap"]
    prof = base._profile(
        prof_src["h"], prof_src["l"], prof_src["c"], prof_src["v"], prof_src["last_i"]
    )
    levels = base._candidate_levels(
        daily["snap"] if daily else None,
        mid["snap"] if mid else None,
        prof, float(close), float(atr), tick,
    )
    zones = base._build_zones(levels, float(close), float(atr), tick)
    return zones


def _zone_candidates(zones: list[dict], close: float) -> list[dict]:
    out: list[dict] = []
    sup = [z for z in zones if z.get("type") == "support" and float(z.get("center", 0)) < close]
    res = [z for z in zones if z.get("type") == "resistance" and float(z.get("center", 0)) > close]
    for typ, arr in (("support", sup[:3]), ("resistance", res[:3])):
        for k, z in enumerate(arr):
            out.append({
                "id": f"{typ}_{k}",
                "kind": typ,
                "label": f"{z.get('label') or ('支撑' if typ == 'support' else '阻力')} {_r(z.get('center'))}",
                "p1": {"t": None, "p": _r(z.get("center"))},
                "zone": {
                    "low": _r(z.get("low")), "high": _r(z.get("high")),
                    "center": _r(z.get("center")), "score": z.get("score"),
                    "strength": z.get("strength"), "sources": z.get("sources"),
                    "dist_atr": z.get("dist_atr"),
                },
            })
    return out


def _trend_candidates(cur: dict) -> list[dict]:
    s, d = cur["snap"], cur["df"]
    last_i = cur["last_i"]
    atr = float(s.get("atr") or 0)
    close = float(s.get("close") or 0)
    out: list[dict] = []

    def add(kind: str, pts: list[tuple[int, float]], up: bool):
        if len(pts) < 2:
            return
        for j in range(len(pts) - 1, 0, -1):
            i1, p1 = pts[j - 1]
            i2, p2 = pts[j]
            if i2 - i1 < 2:
                continue
            if up and p2 <= p1:
                continue
            if (not up) and p2 >= p1:
                continue
            slope = (p2 - p1) / float(i2 - i1)
            pe = p2 + slope * (last_i - i2) if last_i > i2 else p2
            if not all(math.isfinite(float(x)) for x in (p1, p2, pe)):
                continue
            if atr > 0 and abs(pe - close) > 10 * atr:
                continue
            out.append({
                "id": "trend_up" if up else "trend_down",
                "kind": "trend",
                "label": "上升趋势线（低点连线）" if up else "下降趋势线（高点连线）",
                "p1": {"t": _t(d["date"].iloc[i1], cur["period"]), "p": _r(p1)},
                "p2": {"t": _t(d["date"].iloc[last_i], cur["period"]), "p": _r(pe)},
                "why": f"连接已确认摆动{'低' if up else '高'}点 {i1}→{i2} 并延伸到最新 K 线。",
            })
            return

    add("trend_up", s.get("swing_lows") or [], True)
    add("trend_down", s.get("swing_highs") or [], False)

    # 区间边界：没有趋势线时，至少给 AI 两条可画的水平边界。
    # 注意“20 根低点”在价格已经跌破后会变成反压，不能一律标成支撑。
    for key, base_label in (
        ("prev20_high", "20 根区间上沿"),
        ("prev20_low", "20 根区间下沿"),
    ):
        p = _finite(s.get(key))
        if p is None or atr <= 0 or abs(p - close) > 8 * atr:
            continue
        if key == "prev20_high":
            kind = "resistance" if p > close else "support"
            label = base_label if p > close else "20 根上沿（突破后支撑）"
        else:
            kind = "support" if p < close else "resistance"
            label = base_label if p < close else "20 根下沿（跌破后反压）"
        out.append({
            "id": "range_high" if key == "prev20_high" else "range_low",
            "kind": kind,
            "label": f"{label} {_r(p)}",
            "p1": {"t": _t(d["date"].iloc[last_i], cur["period"]), "p": _r(p)},
        })
    return out


def _dedupe_candidates(cands: list[dict], atr: float) -> list[dict]:
    out: list[dict] = []
    tol = max(0.15 * atr, 1e-9)
    for c in cands:
        p = _finite((c.get("p1") or {}).get("p"))
        if p is None:
            continue
        dup_at = -1
        for k, old in enumerate(out):
            if old.get("kind") == "trend" or c.get("kind") == "trend":
                continue
            op = _finite((old.get("p1") or {}).get("p"))
            if op is not None and abs(op - p) <= tol:
                dup_at = k
                break
        if dup_at < 0:
            out.append(c)
        elif c.get("zone") and not out[dup_at].get("zone"):
            # 同一价位优先保留有来源/评分的区域，而不是普通区间边界。
            out[dup_at] = c
    # 趋势线在前，水平线按离现价从近到远；最多 10 条候选，够 AI 选。
    return out[:10]


def _candidate_lines(cur: dict, daily: Optional[dict], mid: Optional[dict], tick: Optional[float]):
    s = cur["snap"]
    close = float(s.get("close") or 0)
    atr = float(s.get("atr") or 0)
    zones = _zones(cur, daily, mid, tick)
    zc = _zone_candidates(zones, close)
    # 把最新 K 线时间补到水平线锚点
    latest_t = _t(s.get("date"), cur["period"])
    for c in zc:
        c["p1"]["t"] = latest_t
    cands = _trend_candidates(cur) + zc
    cands = _dedupe_candidates(cands, atr)
    return cands, zones


# ------------------------------------------------------------------ 兜底：纯规则结果

def _line_from_candidate(c: dict, label: Optional[str] = None) -> dict:
    kind = c.get("kind") or "support"
    color = {
        "trend": "#38bdf8",
        "support": "#22c55e",
        "resistance": "#ef4444",
    }.get(kind, "#facc15")
    width = 2.0 if kind == "trend" else 1.5
    out = {
        "kind": kind,
        "label": (label or c.get("label") or kind)[:40],
        "p1": dict(c.get("p1") or {}),
        "color": color,
        "width": width,
    }
    if c.get("p2"):
        out["p2"] = dict(c["p2"])
    if c.get("why"):
        out["why"] = c["why"]
    return out


def _default_lines(cands: list[dict], bias: str) -> list[dict]:
    trends = [c for c in cands if c.get("kind") == "trend"]
    chosen = None
    if bias == "long":
        chosen = next((c for c in trends if c.get("id") == "trend_up"), None)
    elif bias == "short":
        chosen = next((c for c in trends if c.get("id") == "trend_down"), None)
    if chosen is None and trends:
        chosen = trends[0]
    out = [_line_from_candidate(chosen)] if chosen else []
    sup = [c for c in cands if c.get("kind") == "support"]
    res = [c for c in cands if c.get("kind") == "resistance"]
    out += [_line_from_candidate(c) for c in sup[:2]]
    out += [_line_from_candidate(c) for c in res[:2]]
    return out[:5]


def _find_zone(zones: list[dict], typ: str, close: float, above: bool) -> Optional[dict]:
    arr = [
        z for z in zones
        if z.get("type") == typ and (
            float(z.get("center", 0)) > close if above else float(z.get("center", 0)) < close
        )
    ]
    arr.sort(key=lambda z: abs(float(z.get("center", 0)) - close))
    return arr[0] if arr else None


def _fallback(cur: dict, daily: Optional[dict], cands: list[dict], zones: list[dict]) -> dict:
    s = cur["snap"]
    close = float(s.get("close") or 0)
    atr = float(s.get("atr") or 0)
    d_tr = (daily or cur)["trend"]
    c_tr = cur["trend"]
    bias = "long" if d_tr.get("state") == "up" else "short" if d_tr.get("state") == "down" else "neutral"
    if bias == "neutral" and c_tr.get("state") == "up":
        bias = "long"
    elif bias == "neutral" and c_tr.get("state") == "down":
        bias = "short"

    sup = _find_zone(zones, "support", close, above=False)
    res = _find_zone(zones, "resistance", close, above=True)
    side = "wait"
    entry_low = entry_high = stop = tp1 = tp2 = None
    trigger = "等待价格到达关键区域并出现收盘触发。"
    why = "当前没有满足 A/B 结构、目标空间或触发条件的组合。"
    cancel = ["价格直接远离关键区域", "出现反向结构破坏", "目标空间不足 2R"]

    if bias == "long" and sup and res and atr > 0:
        entry_low, entry_high = _finite(sup.get("low")), _finite(sup.get("high"))
        center = (_finite(sup.get("center")) or close)
        stop_c = min(
            (_finite(sup.get("low")) or center) - 0.3 * atr,
            (_finite(s.get("last_low")) or center) - 0.2 * atr,
        )
        tp1_c = _finite(res.get("center"))
        risk = max(center - stop_c, 1e-9)
        rr = (tp1_c - center) / risk if tp1_c is not None else 0
        near = abs(center - close) <= 1.2 * atr
        if (entry_low is not None and entry_high is not None and tp1_c is not None
                and tp1_c > entry_high and rr >= 2 and center > stop_c):
            stop, tp1, tp2 = stop_c, tp1_c, tp1_c + risk
            side = "long" if near else "wait"
            trigger = (
                "回踩支撑区后，当前周期收阳并重新站上区域上沿；未出现前不追。"
                if near else f"等待回踩 {entry_low:.2f}～{entry_high:.2f}，出现止跌/收阳后再考虑。"
            )
            why = f"日线偏多；支撑区 {entry_low:.2f}～{entry_high:.2f}，最近阻力 {tp1_c:.2f}，目标空间约 {rr:.2f}R。"
        else:
            why = "支撑到最近阻力的空间不足 2R，或价格已在区域外，放弃追单。"
    elif bias == "short" and res and sup and atr > 0:
        entry_low, entry_high = _finite(res.get("low")), _finite(res.get("high"))
        center = (_finite(res.get("center")) or close)
        stop_c = max(
            (_finite(res.get("high")) or center) + 0.3 * atr,
            (_finite(s.get("last_high")) or center) + 0.2 * atr,
        )
        tp1_c = _finite(sup.get("center"))
        risk = max(stop_c - center, 1e-9)
        rr = (center - tp1_c) / risk if tp1_c is not None else 0
        near = abs(center - close) <= 1.2 * atr
        if (entry_low is not None and entry_high is not None and tp1_c is not None
                and tp1_c < entry_low and rr >= 2 and center < stop_c):
            stop, tp1, tp2 = stop_c, tp1_c, tp1_c - risk
            side = "short" if near else "wait"
            trigger = (
                "反弹到阻力区后，当前周期收阴并跌回区域下沿；未出现前不追。"
                if near else f"等待反弹 {entry_low:.2f}～{entry_high:.2f}，出现滞涨/收阴后再考虑。"
            )
            why = f"日线偏空；阻力区 {entry_low:.2f}～{entry_high:.2f}，最近支撑 {tp1_c:.2f}，目标空间约 {rr:.2f}R。"
        else:
            why = "阻力到最近支撑的空间不足 2R，或价格已在区域外，放弃追单。"

    rr_out = None
    if side in ("long", "short") and stop is not None and tp1 is not None and entry_low is not None and entry_high is not None:
        entry = (entry_low + entry_high) / 2.0
        risk = abs(entry - stop)
        rr_out = abs(tp1 - entry) / risk if risk > 0 else None
    lines = _default_lines(cands, bias)
    sup_p = _finite(sup.get("center")) if sup else None
    res_p = _finite(res.get("center")) if res else None
    facts = [
        f"日线 {d_tr.get('label', '—')}（评分 {d_tr.get('score', '—')}），当前周期 {c_tr.get('label', '—')}。",
        f"收盘 {close:.2f}，ATR {atr:.2f}；最近支撑 {('—' if sup_p is None else f'{sup_p:.2f}')}，"
        f"最近阻力 {('—' if res_p is None else f'{res_p:.2f}')}。",
    ]
    inferences = [
        "只有价格到达支撑/阻力并出现当前周期收盘触发，A 级机会才成立。",
        "若突破后回踩不破关键位，才按 B 级机会观察；不回踩就放弃，不补追。",
    ]
    no_trade = [why]
    if not zones:
        no_trade.append("关键区域不足，无法定义失效点。")
    return {
        "bias": bias,
        "structure": c_tr.get("state") or "transition",
        "confidence": 35,
        "summary": f"{'偏多' if bias == 'long' else '偏空' if bias == 'short' else '中性'}，{('等待触发' if side == 'wait' else '有条件的计划')}。",
        "facts": facts,
        "inferences": inferences,
        "lines": lines,
        "trade": {
            "side": side,
            "bias": bias,
            "entry_low": _r(entry_low),
            "entry_high": _r(entry_high),
            "trigger": trigger,
            "stop": _r(stop),
            "target1": _r(tp1),
            "target2": _r(tp2),
            "rr": _r(rr_out, 2),
            "why": why,
            "cancel": cancel,
        },
        "no_trade": no_trade,
    }


# ------------------------------------------------------------------ AI 输出解析

def _json_from_text(text: str) -> Optional[dict]:
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
    s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    a, b = s.find("{"), s.rfind("}")
    if a >= 0 and b > a:
        try:
            obj = json.loads(s[a:b + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _str_list(v, limit: int = 5) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [str(x).strip()[:220] for x in v if str(x).strip()][:limit]


def _side(v) -> str:
    s = str(v or "").strip().lower()
    if s in ("long", "buy", "做多", "多"):
        return "long"
    if s in ("short", "sell", "做空", "空"):
        return "short"
    return "wait"


def _bias(v) -> str:
    s = str(v or "").strip().lower()
    if s in ("long", "bull", "bullish", "多", "偏多", "上涨", "up"):
        return "long"
    if s in ("short", "bear", "bearish", "空", "偏空", "下跌", "down"):
        return "short"
    return "neutral"


def _structure(v, cur: dict) -> str:
    s = str(v or "").strip().lower()
    if s in ("up", "bull", "bullish", "上涨", "多"):
        return "up"
    if s in ("down", "bear", "bearish", "下跌", "空"):
        return "down"
    if s in ("range", "震荡", "盘整"):
        return "range"
    return cur["trend"].get("state") or "transition"


def _parse_ai(text: str, cur: dict, cands: list[dict], zones: list[dict]) -> Optional[dict]:
    obj = _json_from_text(text)
    if not obj:
        return None
    by_id = {c.get("id"): c for c in cands if c.get("id")}
    raw_lines = obj.get("lines")
    if isinstance(raw_lines, dict):
        raw_lines = [raw_lines]
    selected: list[dict] = []
    seen: set[tuple] = set()
    for item in raw_lines or []:
        cid = item if isinstance(item, str) else (
            item.get("candidate_id") or item.get("id") if isinstance(item, dict) else None
        )
        c = by_id.get(str(cid)) if cid else None
        if not c:
            continue
        label = item.get("label") if isinstance(item, dict) else None
        line = _line_from_candidate(c, str(label)[:40] if label else None)
        key = (
            line.get("kind"), line.get("p1", {}).get("t"), line.get("p1", {}).get("p"),
            (line.get("p2") or {}).get("p"),
        )
        if key not in seen:
            seen.add(key)
            selected.append(line)
    bias = _bias(obj.get("bias"))
    t = obj.get("trade") if isinstance(obj.get("trade"), dict) else {}
    side = _side(t.get("side") or t.get("action"))
    if bias == "neutral" and side in ("long", "short"):
        bias = side
    if not selected:
        selected = _default_lines(cands, bias)
    entry_low = _price(t.get("entry_low"))
    entry_high = _price(t.get("entry_high"))
    if entry_low is None and entry_high is None:
        entry = _price(t.get("entry"))
        if entry is not None:
            entry_low = entry_high = entry
    if entry_low is None or entry_high is None:
        entry_low = entry_high = None
    elif entry_low > entry_high:
        entry_low, entry_high = entry_high, entry_low
    stop, tp1 = _price(t.get("stop")), _price(t.get("target1"))
    tp2 = _price(t.get("target2"))
    if tp1 is None and isinstance(t.get("targets"), list) and t["targets"]:
        tp1 = _price(t["targets"][0])
        if len(t["targets"]) > 1:
            tp2 = _price(t["targets"][1])
    atr = float(cur["snap"].get("atr") or 0)
    no_trade = _str_list(obj.get("no_trade"))
    reasons = _str_list(t.get("cancel"))
    rr = None
    if side in ("long", "short") and entry_low is not None and entry_high is not None and stop is not None and tp1 is not None:
        entry = (entry_low + entry_high) / 2.0
        risk = abs(entry - stop)
        rr = abs(tp1 - entry) / risk if risk > 0 else None
        ok = rr is not None and rr >= 2.0
        if atr > 0:
            ok = ok and risk <= 2.5 * atr
        if side == "long":
            ok = ok and stop < entry_low and tp1 > entry_high
        else:
            ok = ok and stop > entry_high and tp1 < entry_low
        if not ok:
            side = "wait"
            no_trade.append("止损/目标空间不满足结构或 2R 条件。")
    if side in ("long", "short") and (entry_low is None or stop is None or tp1 is None):
        side = "wait"
        no_trade.append("入场区、止损或目标不完整。")
    if not no_trade:
        no_trade = ["AI 未给出明确交易条件，按观望处理。"]

    conf = _finite(obj.get("confidence"))
    if conf is None:
        conf = 40.0
    elif 0 < conf <= 10:
        # 部分模型会按 0-10 打分；统一换算成百分比，避免 UI 出现“置信 4%”。
        conf *= 10.0
    return {
        "bias": bias,
        "structure": _structure(obj.get("structure"), cur),
        "confidence": max(0, min(100, int(conf))),
        "summary": str(obj.get("summary") or "")[:500],
        "facts": _str_list(obj.get("facts")),
        "inferences": _str_list(obj.get("inferences")),
        "lines": selected[:6],
        "trade": {
            "side": side,
            "bias": bias,
            "entry_low": _r(entry_low),
            "entry_high": _r(entry_high),
            "trigger": str(t.get("trigger") or "")[:500],
            "stop": _r(stop),
            "target1": _r(tp1),
            "target2": _r(tp2),
            "rr": _r(rr, 2),
            "why": str(t.get("why") or "")[:500],
            "cancel": reasons[:5],
        },
        "no_trade": no_trade[:6],
    }


# ------------------------------------------------------------------ 提示词

def _snap_line(label: str, s: Optional[dict]) -> str:
    if not s:
        return f"{label}: 数据不足"
    sh = s.get("swing_highs") or []
    sl = s.get("swing_lows") or []
    return (
        f"{label}: {s.get('label')}（评分 {s.get('score')}，结构 {s.get('state')}）；"
        f"收盘 {s.get('close')}，ATR {s.get('atr')}，MA20 {s.get('ma20')}，MA60 {s.get('ma60')}；"
        f"最近摆动高 {sh[-1].get('p') if sh else '—'}，"
        f"最近摆动低 {sl[-1].get('p') if sl else '—'}。"
    )


def _build_prompt(symbol: str, cur: dict, daily: Optional[dict], mid: Optional[dict],
                  trig: Optional[dict], cands: list[dict], zones: list[dict]) -> str:
    cs, ds, ms, ts = _public_snap(cur), _public_snap(daily), _public_snap(mid), _public_snap(trig)
    rows = _rows(cur["df"], 60, cur["period"])
    rows15 = _rows(trig["df"], 24, "15m") if trig and cur["period"] != "15m" else []
    block15 = ""
    if rows15:
        block15 = (
            "【15分钟最近 24 根已收盘 K 线（用于触发判断）】\n"
            "列：日期,开,高,低,收,量,持仓\n"
            + json.dumps(rows15, ensure_ascii=False)
            + "\n\n"
        )
    zrows = [
        {k: z.get(k) for k in ("type", "label", "low", "high", "center", "score", "strength", "sources", "dist_atr")}
        for z in zones[:8]
    ]
    cand_rows = []
    for c in cands:
        cand_rows.append({
            "id": c.get("id"),
            "kind": c.get("kind"),
            "label": c.get("label"),
            "p1": c.get("p1"),
            "p2": c.get("p2"),
            "zone": c.get("zone"),
        })
    return f"""品种：{symbol}；当前周期：{cur['period']}；数据截止：{cs.get('as_of')}。
当前价：{cs.get('close')}；ATR：{cs.get('atr')}；最小变动：{_r((cur.get('tick') or 0))}。

【三周期结构】
{_snap_line('日线', ds)}
{_snap_line('60分钟', ms)}
{_snap_line('15分钟', ts)}
{_snap_line('当前周期', cs)}

【关键区域（已聚类，按离现价远近）】
{json.dumps(zrows, ensure_ascii=False)}

【可画候选线（只能从这些 id 里选；不要自己编日期/价格）】
{json.dumps(cand_rows, ensure_ascii=False)}

【当前周期最近 60 根已收盘 K 线】
列：日期,开,高,低,收,量,持仓
{json.dumps(rows, ensure_ascii=False)}

{block15}要求：
- `lines` 从候选线 id 中选择 1～5 条：优先 1 条趋势线 + 最近 1～2 条支撑 + 1～2 条阻力。
- 交易只考虑 A（回踩关键区后收盘触发）或 B（突破后回踩确认）；当前价离入场区超过 1.5 ATR 时必须 side=wait。
- 若当前周期不是 15m/60m/日线，说明它只能作为辅助，不要推翻日线结构。
- 目标用最近反向区域；目标空间不足 2R 或止损超过 2.5 ATR 时 side=wait。
- 不输出仓位/手数/资金管理；不把成交量/持仓量当唯一证据。
- 严格按下面的 JSON 结构输出，数字用数字，不要字符串：
{OUTPUT_SCHEMA}"""


# ------------------------------------------------------------------ 主入口

async def analyze(symbol: str, period: str = "1d", limit: int = 240,
                  tick: Optional[float] = None,
                  ai_call: Optional[Callable[[list[dict], int], Awaitable[str]]] = None,
                  force: bool = False) -> dict:
    symbol = (symbol or "").upper().strip()
    period = (period or "1d").strip()
    if period not in datahub.PERIODS:
        raise ValueError(f"period 只支持 {', '.join(datahub.PERIODS)}")
    if period not in SUPPORTED_PERIODS:
        raise ValueError(
            "AI 画线只支持日线 / 60分钟 / 15分钟；"
            f"当前是 {PERIOD_LABEL.get(period, period)}，请切换周期后再试。"
        )
    if not symbol:
        raise ValueError("symbol 不能为空")

    # 读取当前周期 + 日线 + 60m + 15m；三周期约束始终齐全。
    cur_df = await asyncio.to_thread(datahub.read_local, symbol, period)
    if cur_df is None or cur_df.empty:
        raise FileNotFoundError(f"{symbol} 没有 {period} 数据，请先更新数据。")
    daily_df = cur_df if period == "1d" else await asyncio.to_thread(datahub.read_local, symbol, "1d")
    mid_df = cur_df if period == "60m" else await asyncio.to_thread(datahub.read_local, symbol, "60m")
    trig_df = cur_df if period == "15m" else await asyncio.to_thread(datahub.read_local, symbol, "15m")

    cur = await asyncio.to_thread(_ctx_from_df, cur_df.tail(max(120, min(limit, 600))), period)
    daily = await asyncio.to_thread(_ctx_from_df, daily_df.tail(240), "1d") if daily_df is not None and not daily_df.empty else None
    mid = await asyncio.to_thread(_ctx_from_df, mid_df.tail(240), "60m") if mid_df is not None and not mid_df.empty else None
    trig = await asyncio.to_thread(_ctx_from_df, trig_df.tail(240), "15m") if trig_df is not None and not trig_df.empty else None
    if cur is None:
        raise ValueError(f"{symbol} {period} 数据不足（至少 25 根）。")
    if tick is None:
        try:
            tick = _finite((datahub.specs().get(symbol) or {}).get("tick_size"))
        except Exception:
            tick = None
    cur["tick"] = tick

    cands, zones = await asyncio.to_thread(_candidate_lines, cur, daily, mid, tick)
    trig_as_of = (_public_snap(trig) or {}).get("as_of") or "na"
    cache_key = f"{symbol}|{period}|{_public_snap(cur).get('as_of')}|{trig_as_of}|{len(cands)}"
    now = time.time()
    if not force and cache_key in _CACHE and now - _CACHE[cache_key][0] < _CACHE_TTL:
        out = dict(_CACHE[cache_key][1])
        out["cached"] = True
        return out

    ai_error = ""
    parsed = None
    if ai_call is not None:
        prompt = _build_prompt(symbol, cur, daily, mid, trig, cands, zones)
        try:
            text = await asyncio.wait_for(
                ai_call(
                    [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": prompt}],
                    1800,
                ),
                timeout=150,
            )
            parsed = _parse_ai(text or "", cur, cands, zones)
            if parsed is None:
                ai_error = "AI 返回格式无法解析，已使用规则线。"
        except asyncio.TimeoutError:
            ai_error = "AI 超时，已使用规则线。"
        except Exception as e:
            msg = str(e)[:220]
            if "429" in msg:
                ai_error = "AI 服务限流/额度不足（429），已使用规则线；请检查主程序 AI 配置或稍后重试。"
            else:
                ai_error = f"AI 不可用：{msg}"

    if parsed is None:
        parsed = _fallback(cur, daily, cands, zones)
        ai_used = False
    else:
        ai_used = True

    result = {
        "ok": True,
        "symbol": symbol,
        "period": period,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ai_used": ai_used,
        "ai_error": ai_error,
        "cached": False,
        **parsed,
        "context": {
            "current": _public_snap(cur),
            "daily": _public_snap(daily),
            "mid": _public_snap(mid),
            "trigger": _public_snap(trig),
            "zones": zones[:8],
            "candidates": cands,
        },
        "disclaimer": DISCLAIMER,
    }
    _CACHE[cache_key] = (now, result)
    if len(_CACHE) > 80:
        for k in list(_CACHE)[:20]:
            _CACHE.pop(k, None)
    return result

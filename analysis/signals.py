"""交易机会识别：复刻主程序的日线博弈逻辑。

口径来源（只读参照，不修改主程序）：
- psychology.trend_stats / capital_flow / _regime / cycle_stage
- app._bt_features / app._bt_triggers / app._entry_gate 的 G1/G1b/G2/G3/G4

使用范围：
- 只在日线周期输出。分钟周期不把日线的“60 日分位 / 5 日持仓变化”硬套上去。
- 结果是规则回放，不是收益承诺，不构成投资建议。
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np
import pandas as pd

# 主程序 psychology.PLAYBOOKS 的公开结论（只取展示需要的字段）
PLAYBOOKS = {
    "高位加速": {
        "label": "高位加速冲顶",
        "follow": "持仓者用移动止盈让利润奔跑、不主动加仓；空仓者禁止追高，等情绪退潮、缩量回调后再评估。",
        "trap_risk": 85,
    },
    "高位滞涨": {
        "label": "高位增仓滞涨",
        "follow": "不提前埋伏；若持多单收紧止损至平台下沿；等方向用持仓量表决后再跟随。",
        "trap_risk": 75,
    },
    "高位回落": {
        "label": "高位回落",
        "follow": "多头减仓/离场，不接飞刀；想反手做空也要等反弹衰竭信号，不追第一根大阴线。",
        "trap_risk": 65,
    },
    "趋势上行": {
        "label": "趋势上行中段",
        "follow": "顺势持多或回调企稳后做多，止损放在结构位；不做逆势空单。",
        "trap_risk": 40,
    },
    "区间震荡": {
        "label": "区间震荡",
        "follow": "降低频率：要么休息，要么只在区间边缘轻仓做回归；突破确认（持仓+量能双验证）后才顺势。",
        "trap_risk": 35,
    },
    "趋势下行": {
        "label": "趋势下行中段",
        "follow": "顺势持空或反弹衰竭后进空；禁止抄底多单；多单被套者正视止损而非摊平。",
        "trap_risk": 45,
    },
    "低位阴跌": {
        "label": "低位阴跌",
        "follow": "不抄底、不摸顶：空单跟随移动止盈；多仓等出清信号（持仓下降+放量反攻）出现后再谈。",
        "trap_risk": 70,
    },
    "低位恐慌": {
        "label": "低位恐慌加速",
        "follow": "多头不再割在急跌里（等反弹减）、空头不追空（移动止盈锁利）；等巨量出清信号后再定方向。",
        "trap_risk": 85,
    },
    "低位企稳": {
        "label": "低位放量企稳",
        "follow": "小仓试探多单（左侧半仓原则）或等右侧确认（放量增仓突破反弹高点）后顺势加；空头止盈离场。",
        "trap_risk": 40,
    },
}

BEAR_REGIMES = {"低位阴跌", "低位恐慌", "趋势下行", "高位回落"}

# 信号性质（不是胜率评级）：顺势/启动可标准仓，反弹/反转/左侧先半仓
QUALITY = {
    "A": "顺势回踩",
    "B": "反弹衰竭",
    "C": "左侧企稳",
    "D": "高位反转",
    "E": "启动吸筹",
}

LOOKBACK_STOP = 10       # 结构止损回看根数
ATR_MIN_RISK = 1.0       # 止损至少离入场 1 ATR，避免被日内噪音扫掉
ATR_WIDE_RISK = 3.0      # 超过 3 ATR 视为宽止损，降级并提示减仓
OUTCOME_BARS = 30        # 信号后最多回放 30 根判断先触止损还是止盈


# ------------------------------------------------------------------ 小工具

def _f(v) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _round_tick(v: float, tick: Optional[float], mode: str = "near") -> float:
    if not tick or tick <= 0:
        return round(float(v), 4)
    q = float(v) / float(tick)
    if mode == "floor":
        q = math.floor(q + 1e-9)
    elif mode == "ceil":
        q = math.ceil(q - 1e-9)
    else:
        q = round(q)
    return round(q * float(tick), 6)


def _dstr(v) -> str:
    try:
        return pd.Timestamp(v).strftime("%Y-%m-%d")
    except Exception:
        return str(v)[:10]


# ------------------------------------------------------------------ 主程序口径

def _regime(ts: dict, cap: dict) -> str:
    """psychology._regime 的同口径实现"""
    pct, chg5 = ts.get("pct60"), ts.get("chg5")
    oi5 = cap.get("oi_chg5")
    vr = cap.get("vol_ratio")
    bias = ts.get("bias", "flat")
    if pct is None:
        return "区间震荡"
    if pct >= 85 and (chg5 or 0) >= 3:
        return "高位加速"
    if pct >= 78 and abs(chg5 or 0) < 1.5 and (oi5 or 0) >= 2:
        return "高位滞涨"
    if pct >= 70 and (chg5 or 0) <= -2:
        return "高位回落"
    if pct <= 15 and (chg5 or 0) <= -3:
        return "低位恐慌"
    if pct <= 25 and (chg5 or 0) < -1 and (oi5 is None or oi5 > -2):
        return "低位阴跌"
    if pct <= 30 and (vr or 0) >= 1.3 and (chg5 or 0) >= 1:
        return "低位企稳"
    if pct <= 30 and abs(chg5 or 0) < 1.5:
        return "低位阴跌" if bias == "down" else "区间震荡"
    if bias == "up" and (chg5 or 0) > -2:
        return "趋势上行"
    if bias == "down" and (chg5 or 0) < 2:
        return "趋势下行"
    return "区间震荡"


def _cycle(ts: dict, cap: dict) -> dict:
    """psychology.cycle_stage 的同口径实现"""
    oi_pct = cap.get("oi_pct")
    p = ts.get("pct60")
    st = cap.get("state5")
    chg20 = ts.get("chg20") or 0
    if p is None or oi_pct is None or not st:
        return {"stage": "观察期", "desc": "数据不足，周期定位待定"}
    if p >= 65 and oi_pct >= 70 and st in ("减仓上行", "减仓下行"):
        return {"stage": "出货退潮期", "desc": "价格高位 + 持仓从峰值回落：主力兑现进行中，趋势进入倒计时，每一次反弹都是撤退窗口"}
    if p >= 60 and st == "增仓下行":
        return {"stage": "高位转空期", "desc": "高位增仓下行：新空进场 + 高位多头踩踏，反转结构基本成立"}
    if p >= 60 and st == "增仓上行":
        return {"stage": "主升博弈期", "desc": "高位仍有新多进场：趋势未死，但接力棒正从主力传向情绪盘"}
    if oi_pct >= 75 and abs(chg20) < 3:
        return {"stage": "洗盘对峙期", "desc": "持仓高位横盘：多空主力对峙，谁先认输谁就当燃料；突破方向需持仓与量能共同表决"}
    if p <= 35 and oi_pct <= 35:
        if st == "增仓上行":
            return {"stage": "启动吸筹期", "desc": "价格与关注度双低 + 新多开始进场：周期最早的启动信号，可信度取决于增仓的持续性"}
        return {"stage": "冰点吸筹期", "desc": "价格与持仓双低：无人问津，恰是耐心资金建仓的温床（等持仓缓增确认）"}
    if p <= 35 and st == "减仓下行":
        return {"stage": "出清末期", "desc": "低位减仓下跌：多头陆续缴械，筹码在换手；反转要等新资金进场信号，不是「跌够了」"}
    if p <= 35 and st == "增仓下行":
        return {"stage": "空头压制期", "desc": "低位仍在增仓下行：空头还没吃饱，接多 = 挡在新空资金的路上"}
    if st == "增仓上行" and p < 60:
        return {"stage": "趋势展开期", "desc": "中低位增仓上行：新多进攻，趋势展开中，回踩是常态而非反转"}
    return {"stage": "观察期", "desc": "各要素未形成典型周期结构，等资金表态"}


# ------------------------------------------------------------------ 逐日特征

def _features(df: pd.DataFrame) -> list[dict]:
    n = len(df)
    o = pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype=float)
    h = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
    l = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
    c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    v = pd.to_numeric(df.get("volume", pd.Series(np.nan, index=df.index)),
                      errors="coerce").to_numpy(dtype=float)
    oi_col = df["open_interest"] if "open_interest" in df.columns else pd.Series(np.nan, index=df.index)
    oi = pd.to_numeric(oi_col, errors="coerce").to_numpy(dtype=float)
    dates = [_dstr(x) for x in df["date"]] if "date" in df.columns else [str(i) for i in range(n)]

    # ATR14（Wilder），与 indicators.py 同口径
    prev = np.empty(n, dtype=float)
    prev[0] = np.nan
    prev[1:] = c[:-1]
    tr = np.maximum.reduce([h - l, np.abs(h - prev), np.abs(l - prev)])
    atr = np.full(n, np.nan, dtype=float)
    valid = np.where(np.isfinite(tr))[0]
    if len(valid):
        s = int(valid[0])
        atr[s] = tr[s]
        for k in range(s + 1, n):
            if np.isfinite(tr[k]):
                atr[k] = (atr[k - 1] * 13 + tr[k]) / 14 if np.isfinite(atr[k - 1]) else tr[k]
            else:
                atr[k] = atr[k - 1]

    out: list[dict] = []
    for i in range(n):
        f = {
            "i": i, "date": dates[i],
            "open": _f(o[i]), "high": _f(h[i]), "low": _f(l[i]),
            "close": _f(c[i]), "volume": _f(v[i]), "oi": _f(oi[i]),
            "atr": _f(atr[i]),
            "pct60": None, "chg5": None, "chg20": None, "chg1": None,
            "ma20": None, "ma20_prev": None, "ma20_rising": None,
            "above_ma20": None, "bias": "flat", "bear": False,
            "hi60": None, "lo60": None, "day_pos": None,
            "state5": None, "oi_chg5": None, "oi_trend20": None,
            "oi_pct": None, "vol_ratio": None, "score": 0, "cap_bias": "中性",
            "regime": "区间震荡", "cycle": {"stage": "观察期", "desc": ""},
        }
        if i >= 1 and np.isfinite(c[i]) and np.isfinite(c[i - 1]) and c[i - 1]:
            f["chg1"] = (c[i] / c[i - 1] - 1) * 100
        if np.isfinite(h[i]) and np.isfinite(l[i]) and h[i] > l[i] and np.isfinite(c[i]):
            f["day_pos"] = (c[i] - l[i]) / (h[i] - l[i])

        # ---- 趋势与位置（trend_stats）----
        if i >= 25 and np.isfinite(c[i]):
            last = c[i]
            win60 = c[max(0, i - 59):i + 1]
            win60 = win60[np.isfinite(win60)]
            if len(win60):
                f["pct60"] = float((win60 <= last).sum()) / len(win60) * 100
                f["hi60"] = float(np.max(win60))
                f["lo60"] = float(np.min(win60))
            if i >= 5 and np.isfinite(c[i - 5]) and c[i - 5]:
                f["chg5"] = (last / c[i - 5] - 1) * 100
            if i >= 20 and np.isfinite(c[i - 20]) and c[i - 20]:
                f["chg20"] = (last / c[i - 20] - 1) * 100
            ma20 = np.mean(c[i - 19:i + 1])
            f["ma20"] = float(ma20)
            if i >= 22:
                ma20_prev = np.mean(c[i - 22:i - 2])
                f["ma20_prev"] = float(ma20_prev)
                f["ma20_rising"] = bool(ma20 > ma20_prev)
            f["above_ma20"] = bool(last > ma20)
            votes = 0
            if f["above_ma20"]:
                votes += 1
            elif f["above_ma20"] is False:
                votes -= 1
            if f["ma20_rising"]:
                votes += 1
            elif f["ma20_rising"] is False:
                votes -= 1
            if (f["chg20"] or 0) > 1:
                votes += 1
            elif (f["chg20"] or 0) < -1:
                votes -= 1
            f["bias"] = "up" if votes >= 2 else ("down" if votes <= -2 else "flat")
            f["bear"] = (not f["above_ma20"]) and f["ma20_rising"] is False and (f["chg20"] or 0) < -1

        # ---- 资金八状态（capital_flow）----
        if i >= 20:
            r0 = max(0, i - 59)
            holds = oi[r0:i + 1]
            vols = v[r0:i + 1]
            if (len(holds) >= 21 and np.all(np.isfinite(holds))
                    and np.nansum(vols) > 0 and holds[-1] > 0):
                seg_start = 0
                for k in range(len(holds) - 1, 0, -1):
                    a, b = holds[k], holds[k - 1]
                    if a > 0 and b > 0 and abs(a / b - 1) > 0.4:
                        seg_start = k
                        break
                seg = holds[seg_start:]
                if len(seg) >= 6:
                    f["oi_pct"] = float((holds <= seg[-1]).sum()) / len(holds) * 100
                    win5 = seg[-5:]
                    if win5[0]:
                        f["oi_chg5"] = (win5[-1] - win5[0]) / win5[0] * 100
                    if len(seg) >= 21 and seg[-21]:
                        f["oi_trend20"] = (seg[-1] - seg[-21]) / seg[-21] * 100
                    elif seg[0]:
                        f["oi_trend20"] = (seg[-1] - seg[0]) / seg[0] * 100
                    v5 = float(np.nanmean(vols[-5:]))
                    v60 = float(np.nanmean(vols))
                    if v60 > 0:
                        f["vol_ratio"] = v5 / v60
                    p5, o5 = f["chg5"], f["oi_chg5"]
                    if p5 is not None and o5 is not None:
                        up, adding = p5 > 0.3, o5 > 0.3
                        if adding and up:
                            f["state5"] = "增仓上行"
                        elif adding and not up:
                            f["state5"] = "增仓下行"
                        elif not adding and up:
                            f["state5"] = "减仓上行"
                        else:
                            f["state5"] = "减仓下行"
                    score = 0.0
                    if f["state5"] == "增仓上行":
                        score += 40
                    elif f["state5"] == "增仓下行":
                        score -= 40
                    elif f["state5"] == "减仓上行":
                        score += 10
                    elif f["state5"] == "减仓下行":
                        score -= 10
                    if f["oi_trend20"] is not None:
                        score += max(-20, min(20, f["oi_trend20"] * 2))
                    f["score"] = int(max(-100, min(100, round(score))))
                    f["cap_bias"] = (
                        "多头资金主导" if score >= 40 else "偏多" if score >= 15
                        else "空头资金主导" if score <= -40 else "偏空" if score <= -15
                        else "资金分歧/中性"
                    )

        f["regime"] = _regime(f, f)
        f["cycle"] = _cycle(f, f)
        out.append(f)
    return out


# ------------------------------------------------------------------ 闸门（日线近似）

def _gate(f: dict, direction: str) -> list[dict]:
    """app._entry_gate 的 G1/G1b/G2/G3/G4 日线口径。

    主程序实时版用 15 分钟动量；历史回放没有当日分钟数据时用日涨幅近似
    （app._bt_features 就是这么做的）。
    """
    out: list[dict] = []
    regime = f.get("regime") or ""
    state = f.get("state5")
    pct = f.get("pct60")
    chg1 = f.get("chg1") or 0.0
    chg20 = f.get("chg20") or 0.0
    day_pos = f.get("day_pos")
    day_pos = 0.5 if day_pos is None else day_pos

    if direction == "long":
        if (regime in BEAR_REGIMES or state == "增仓下行") and chg1 <= -1.0:
            out.append({
                "code": "G1", "name": "接飞刀",
                "evidence": f"「{PLAYBOOKS.get(regime, {}).get('label', regime)}」、资金「{state or '不明'}」，日线 {chg1:+.1f}% 仍在急跌",
            })
        if (pct if pct is not None else 50) <= 22 and chg20 <= -3:
            out.append({
                "code": "G2", "name": "幻想反弹（深跌抄底）",
                "evidence": f"60 日仅 {(pct or 0):.0f}% 分位、20 日 {chg20:+.1f}%，深跌区做多=赌 V 型反转",
            })
        if state == "增仓下行":
            out.append({
                "code": "G3", "name": "逆资金方向",
                "evidence": "日线资金「增仓下行」——新进场资金在多头对侧",
            })
        if regime in ("高位加速", "趋势上行") and day_pos >= 0.85 and chg1 >= 1.0:
            out.append({
                "code": "G4", "name": "追涨（FOMO）",
                "evidence": f"「{PLAYBOOKS.get(regime, {}).get('label', regime)}」收盘在日内 {day_pos * 100:.0f}% 高位、日线 {chg1:+.1f}%，情绪最热、盈亏比最差",
            })
    else:
        if regime in ("低位恐慌", "低位阴跌") and day_pos <= 0.15 and chg1 <= -1.5:
            out.append({
                "code": "G1b", "name": "恐慌末端追空",
                "evidence": f"价格贴日内低点（{day_pos * 100:.0f}% 分位）且日线 {chg1:+.1f}%——杀跌末端追空易吃 V 型反弹",
            })
        if state == "增仓上行":
            out.append({
                "code": "G3", "name": "逆资金方向",
                "evidence": "日线资金「增仓上行」——新进场资金在空头对侧",
            })
    return out


# ------------------------------------------------------------------ 信号

def _reasons(f: dict, code: str, label: str, half: bool) -> list[str]:
    pct = f.get("pct60")
    vr = f.get("vol_ratio")
    ma20 = f.get("ma20")
    state = f.get("state5") or "不明"
    score = f.get("score") or 0
    ma_txt = f"{ma20:.2f}" if ma20 is not None else "—"
    out = [
        f"行情阶段：{PLAYBOOKS.get(f.get('regime'), {}).get('label', f.get('regime'))}"
        + (f"（60 日分位 {pct:.0f}%）" if pct is not None else ""),
        f"博弈周期：{f.get('cycle', {}).get('stage', '观察期')}",
        f"日线资金：{state}，评分 {score:+d}",
    ]
    if code == "A":
        out.append(f"回踩 MA20（{ma_txt}）后收阳，趋势未破")
    elif code == "B":
        out.append(f"反弹至 MA20（{ma_txt}）后收阴，趋势未改")
    elif code == "C":
        out.append(f"低位放量（{(vr or 0):.2f}× 60 日均量）阳线站上近 5 日高点")
    elif code == "D":
        out.append("高位增仓下行 + 收盘跌破 MA20，反转结构成立")
    elif code == "E":
        out.append("价格/持仓双低后增仓上行，启动吸筹的最早信号")
    if half:
        out.append("左侧/试探信号：建议半仓")
    out.append("主程序闸门：该方向未被 G1/G1b/G2/G3/G4 拦截")
    return out


def _make_signal(f: dict, code: str, direction: str, label: str,
                 half: bool, tick: Optional[float]) -> Optional[dict]:
    i = f["i"]
    entry = f.get("close")
    atr = f.get("atr")
    if entry is None or atr is None or atr <= 0:
        return None
    if i < LOOKBACK_STOP:
        return None

    if direction == "long":
        lows = [x for x in (f.get("_lows") or [])[-LOOKBACK_STOP:] if x is not None]
        if not lows:
            return None
        swing = min(lows)
        stop = min(swing - 0.2 * atr, entry - ATR_MIN_RISK * atr)
        risk = entry - stop
        if risk <= 0:
            return None
        stop = _round_tick(stop, tick, "floor")
        tp1 = _round_tick(entry + 1.5 * risk, tick)
        tp2 = _round_tick(entry + 2.5 * risk, tick)
        risk = entry - stop
        if risk <= 0 or tp1 <= entry or tp2 <= tp1:
            return None
    else:
        highs = [x for x in (f.get("_highs") or [])[-LOOKBACK_STOP:] if x is not None]
        if not highs:
            return None
        swing = max(highs)
        stop = max(swing + 0.2 * atr, entry + ATR_MIN_RISK * atr)
        risk = stop - entry
        if risk <= 0:
            return None
        stop = _round_tick(stop, tick, "ceil")
        tp1 = _round_tick(entry - 1.5 * risk, tick)
        tp2 = _round_tick(entry - 2.5 * risk, tick)
        risk = stop - entry
        if risk <= 0 or tp1 >= entry or tp2 >= tp1:
            return None

    wide = risk > ATR_WIDE_RISK * atr
    if wide:
        grade, position = "C", "观察"
    elif half or code in ("B", "C", "D"):
        grade, position = "B", "半仓"
    else:
        grade, position = "A", "标准"

    return {
        "i": i,
        "d": f.get("date"),
        "dir": direction,
        "type": code,
        "label": label,
        "quality": QUALITY.get(code, label),
        "grade": grade,
        "position": position,
        "half": bool(half),
        "entry": round(float(entry), 6),
        "stop": round(float(stop), 6),
        "tp1": round(float(tp1), 6),
        "tp2": round(float(tp2), 6),
        "risk": round(float(risk), 6),
        "risk_pct": round(float(risk / entry * 100), 2) if entry else None,
        "wide_stop": bool(wide),
        "atr": round(float(atr), 6),
        "regime": f.get("regime"),
        "regime_label": PLAYBOOKS.get(f.get("regime"), {}).get("label", f.get("regime")),
        "cycle": f.get("cycle", {}).get("stage"),
        "cap_state": f.get("state5"),
        "score": f.get("score"),
        "reasons": _reasons(f, code, label, half),
    }


def _attach_outcome(sig: dict, h: np.ndarray, l: np.ndarray, c: np.ndarray) -> None:
    i = sig["i"]
    n = len(c)
    entry, stop, tp1, tp2, risk = sig["entry"], sig["stop"], sig["tp1"], sig["tp2"], sig["risk"]
    long = sig["dir"] == "long"
    end = min(n, i + 1 + OUTCOME_BARS)
    for j in range(i + 1, end):
        if long:
            if l[j] <= stop:
                sig.update(result="止损", result_i=j - i, result_r=-1.0)
                return
            if h[j] >= tp2:
                sig.update(result="止盈2", result_i=j - i, result_r=round((tp2 - entry) / risk, 2))
                return
            if h[j] >= tp1:
                sig.update(result="止盈1", result_i=j - i, result_r=round((tp1 - entry) / risk, 2))
                return
        else:
            if h[j] >= stop:
                sig.update(result="止损", result_i=j - i, result_r=-1.0)
                return
            if l[j] <= tp2:
                sig.update(result="止盈2", result_i=j - i, result_r=round((entry - tp2) / risk, 2))
                return
            if l[j] <= tp1:
                sig.update(result="止盈1", result_i=j - i, result_r=round((entry - tp1) / risk, 2))
                return
    # 未触发时用 30 根窗口末（而不是最新一根）的收盘计浮动 R，口径固定。
    last = c[end - 1] if end > 0 else entry
    r = ((last - entry) / risk) if long else ((entry - last) / risk)
    sig.update(result=("待触发" if i >= n - 1 else "未决"), result_i=end - 1 - i,
               result_r=round(float(r), 2))


# ------------------------------------------------------------------ 对外入口

def compute(df: pd.DataFrame, tick: Optional[float] = None) -> dict:
    """返回 {signals, context}；df 需含 date/open/high/low/close/volume/open_interest。"""
    if df is None or len(df) < 80:
        return {"signals": [], "context": None}

    d = df.sort_values("date").reset_index(drop=True) if "date" in df.columns else df.reset_index(drop=True)
    feats = _features(d)
    o = pd.to_numeric(d["open"], errors="coerce").to_numpy(dtype=float)
    h = pd.to_numeric(d["high"], errors="coerce").to_numpy(dtype=float)
    l = pd.to_numeric(d["low"], errors="coerce").to_numpy(dtype=float)
    c = pd.to_numeric(d["close"], errors="coerce").to_numpy(dtype=float)
    n = len(d)

    signals: list[dict] = []
    last_any = -99
    last_type: dict[str, int] = {}

    for i in range(60, n):
        f = feats[i]
        if not f.get("atr") or not f.get("close"):
            continue
        f["_lows"] = [feats[k]["low"] for k in range(max(0, i - LOOKBACK_STOP + 1), i + 1)]
        f["_highs"] = [feats[k]["high"] for k in range(max(0, i - LOOKBACK_STOP + 1), i + 1)]

        c0, atr, ma20 = f["close"], f["atr"], f.get("ma20")
        regime = f.get("regime")
        cands: list[tuple[str, str, str, bool]] = []

        if (regime == "趋势上行" and f.get("above_ma20") and (f.get("chg5") or 0) > -2
                and ma20 is not None and min(l[i - 2:i + 1]) <= ma20 + 0.35 * atr
                and c0 > o[i] and c0 > c[i - 1] and c0 > h[i - 1]
                and f.get("state5") != "减仓下行"):
            cands.append(("A", "long", "顺势回踩多", False))

        if (regime == "趋势下行" and f.get("above_ma20") is False and (f.get("chg5") or 0) < 2
                and ma20 is not None and max(h[i - 2:i + 1]) >= ma20 - 0.35 * atr
                and c0 < o[i] and c0 < c[i - 1] and c0 < l[i - 1]
                and f.get("state5") == "增仓下行" and (f.get("score") or 0) <= -15
                and (f.get("chg1") or 0) <= -0.8):
            cands.append(("B", "short", "顺势反弹空", False))

        prev_high = max(h[max(0, i - 5):i]) if i > 0 else None
        if (regime == "低位企稳" and prev_high is not None and c0 > o[i] and c0 > prev_high):
            cands.append(("C", "long", "低位企稳试多", True))

        if (regime in ("高位回落", "高位滞涨") and f.get("state5") == "增仓下行"
                and f.get("above_ma20") is False and c0 < o[i]):
            cands.append(("D", "short", "高位转空", False))

        if (f.get("cycle", {}).get("stage") == "启动吸筹期" and f.get("state5") == "增仓上行"
                and c0 > o[i] and (i < 1 or c0 > c[i - 1])):
            cands.append(("E", "long", "启动吸筹试多", True))

        if not cands:
            continue
        code, direction, label, half = cands[0]

        # 主程序闸门：被拦截的方向不标“机会”
        if _gate(f, direction):
            continue
        if i - last_any < 5:
            continue
        if i - last_type.get(code, -99) < 10:
            continue

        sig = _make_signal(f, code, direction, label, half, tick)
        if not sig:
            continue
        _attach_outcome(sig, h, l, c)
        signals.append(sig)
        last_any = i
        last_type[code] = i

    signals = signals[-300:]
    ctx = None
    if feats:
        f = feats[-1]
        play = PLAYBOOKS.get(f.get("regime"), {"label": f.get("regime"), "follow": "", "trap_risk": None})
        ctx = {
            "date": f.get("date"),
            "regime": {"key": f.get("regime"), **play},
            "cycle": f.get("cycle"),
            "trend": {
                "pct60": f.get("pct60"), "chg5": f.get("chg5"), "chg20": f.get("chg20"),
                "ma20": f.get("ma20"), "above_ma20": f.get("above_ma20"), "bias": f.get("bias"),
                "hi60": f.get("hi60"), "lo60": f.get("lo60"),
            },
            "capital": {
                "state5": f.get("state5"), "score": f.get("score"), "bias": f.get("cap_bias"),
                "oi_chg5": f.get("oi_chg5"), "oi_trend20": f.get("oi_trend20"),
                "oi_pct": f.get("oi_pct"), "vol_ratio": f.get("vol_ratio"),
            },
            "gate": {"long": _gate(f, "long"), "short": _gate(f, "short")},
            "atr": f.get("atr"),
            "last_signal": signals[-1] if signals else None,
            "disclaimer": "按主程序日线博弈逻辑回放，不构成投资建议。",
        }

    return {"signals": signals, "context": ctx}

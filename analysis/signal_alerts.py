"""技术分析信号提醒：扫描全市场最新可执行信号并持久化去重。

设计口径：
- 只提醒“最近 N 根 K 线内、尚未走出结果”的趋势突破信号；
- 默认只提醒可执行候选（日线/15m 且通过质量闸门）；
- 按 symbol+period+日期+方向+类型 去重，重复扫描不重复提醒；
- 结果只写入 analysis/cache/signal_alerts.json（运行缓存，不提交）；
- 不改变主程序 alerts.json / 主程序日线提醒链路。
"""

from __future__ import annotations

import json
import math
import os
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from . import datahub, strategy_trend as st

CACHE_DIR = Path(__file__).resolve().parent / "cache"
ALERTS_FILE = CACHE_DIR / "signal_alerts.json"
_STATE_LOCK = threading.RLock()
_SCAN_LOCK = threading.Lock()
_MAX_ALERTS = 120
_MAX_AGE_DAYS = 30
_RECENT_BARS = {"1d": 5, "60m": 12, "15m": 16}
_OPEN_RESULTS = ("待开盘", "未决")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _empty_state() -> dict:
    return {
        "updated_at": None,
        "data_end": None,
        "scanned": 0,
        "found": 0,
        "new": 0,
        "include_watch": False,
        "periods": ["1d", "15m"],
        "alerts": [],
        "new_keys": [],
        "dismissed": [],
        "skipped_stale": 0,
        "errors": [],
    }


def load_state() -> dict:
    with _STATE_LOCK:
        try:
            raw = json.loads(ALERTS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state = _empty_state()
                state.update(raw)
                if not isinstance(state.get("alerts"), list):
                    state["alerts"] = []
                if not isinstance(state.get("errors"), list):
                    state["errors"] = []
                return state
        except Exception:
            pass
        return _empty_state()


def _save_state(state: dict) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = ALERTS_FILE.with_name(ALERTS_FILE.name + f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, ALERTS_FILE)
    except Exception:
        pass


def _fnum(v) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _signal_key(symbol: str, period: str, sig: dict) -> str:
    return "|".join([
        str(symbol).upper(),
        str(period),
        str(sig.get("d") or ""),
        str(sig.get("dir") or ""),
        str(sig.get("type") or ""),
        str(sig.get("grade") or ""),
    ])


def _make_alert(symbol: str, period: str, sig: dict, name: str = "") -> dict:
    vol = sig.get("trigger") or {}
    return {
        "key": _signal_key(symbol, period, sig),
        "symbol": symbol,
        "name": name or "",
        "period": period,
        "period_label": st.PERIOD_LABEL.get(period, period),
        "date": sig.get("d") or "",
        "dir": sig.get("dir") or "",
        "type": sig.get("type") or "",
        "label": sig.get("label") or "",
        "grade": sig.get("grade") or "",
        "executable": bool(sig.get("executable")),
        "watch_reason": sig.get("watch_reason") or "",
        "quality_ok": bool(sig.get("quality_ok", True)),
        "quality_note": sig.get("quality_note") or "",
        "entry": _fnum(sig.get("entry")),
        "stop": _fnum(sig.get("stop")),
        "tp1": _fnum(sig.get("tp1")),
        "tp2": _fnum(sig.get("tp2")),
        "risk": _fnum(sig.get("risk")),
        "risk_pct": _fnum(sig.get("risk_pct")),
        "rr1": _fnum(sig.get("rr1")),
        "rr2": _fnum(sig.get("rr2")),
        "atr": _fnum(sig.get("atr")),
        "signal_close": _fnum(sig.get("signal_close")),
        "exec_note": sig.get("exec_note") or "",
        "max_chase": _fnum(sig.get("max_chase")),
        "trend_score": sig.get("trend_score"),
        "mid_score": sig.get("mid_score"),
        "entry_score": sig.get("entry_score"),
        "trend_label": sig.get("trend_label") or "",
        "regime": sig.get("regime") or "",
        "trigger": vol.get("name") or "",
        "trigger_key": vol.get("key") or "",
        "vol_grade": vol.get("grade") or "",
        "vol_ratio": _fnum(vol.get("ratio")),
        "oi5": _fnum(vol.get("oi5")),
        "overhead_r": _fnum(sig.get("overhead_r")),
        "ext_ma20_atr": _fnum(sig.get("ext_ma20_atr")),
        "reasons": list(sig.get("reasons") or [])[:12],
        "first_seen": _now(),
        "last_seen": _now(),
        "read": False,
    }


def _recent_candidates(sigs: list[dict], period: str, n_bars: int,
                       include_watch: bool) -> list[dict]:
    """在最近 N 根内找仍未走出结果的最新信号（每个方向最多一条）。"""
    limit = _RECENT_BARS.get(period, 10)
    out: dict[str, dict] = {}
    for s in reversed(sigs):
        try:
            i = int(s.get("i", -1))
        except (TypeError, ValueError):
            continue
        age = n_bars - 1 - i
        if age < 0 or age > limit:
            continue
        if s.get("result") not in _OPEN_RESULTS:
            continue
        if not include_watch and not s.get("executable"):
            continue
        direction = str(s.get("dir") or "")
        if direction not in out:
            out[direction] = s
    # 同一方向只保留最新一条（上面是倒序扫描，首次遇到即最新）
    return sorted(out.values(), key=lambda x: int(x.get("i", 0)))


def _prune(alerts: list[dict], now: datetime) -> list[dict]:
    cutoff = now - timedelta(days=_MAX_AGE_DAYS)
    kept = []
    for a in alerts:
        try:
            t = datetime.strptime(str(a.get("first_seen") or ""), "%Y-%m-%d %H:%M:%S")
        except Exception:
            t = now
        if t >= cutoff:
            kept.append(a)
    kept.sort(key=lambda a: (str(a.get("first_seen") or ""), str(a.get("date") or "")), reverse=True)
    return kept[:_MAX_ALERTS]


def scan(names: Optional[dict] = None, include_watch: bool = False) -> dict:
    """扫描全部品种的最新信号并写入去重后的提醒列表。"""
    names = names or {}
    if not _SCAN_LOCK.acquire(timeout=1):
        # 已有扫描在跑：直接返回旧状态，避免前端重复请求堆积。
        return load_state()
    try:
        t0 = datetime.now()
        symbols = datahub.symbols()
        specs = datahub.specs()
        periods = ["1d", "15m"] + (["60m"] if include_watch else [])

        # 先读一次全部日线，得到全市场最新日期，用于跳过明显陈旧品种。
        daily_map: dict[str, object] = {}
        daily_last = {}
        for sym in symbols:
            try:
                d = datahub.read_local(sym, "1d")
            except Exception:
                d = None
            if d is not None and len(d) >= 80:
                daily_map[sym] = d.tail(600).reset_index(drop=True)
                try:
                    daily_last[sym] = d["date"].max()
                except Exception:
                    pass
        global_last = max(daily_last.values()) if daily_last else None

        new_alerts: list[dict] = []
        errors: list[str] = []
        scanned = 0
        skipped_stale = 0

        for sym in symbols:
            daily_df = daily_map.get(sym)
            if daily_df is None:
                continue
            if global_last is not None and sym in daily_last:
                try:
                    gap = (global_last - daily_last[sym]).days
                except Exception:
                    gap = 0
                if gap > 7:
                    skipped_stale += 1
                    continue
            spec = specs.get(sym) or {}
            # 15m 需要先读 60m；60m 仅在 include_watch 时计算。
            try:
                h60_raw = datahub.read_local(sym, "60m")
                h60_tail = (h60_raw.tail(600).reset_index(drop=True)
                            if h60_raw is not None and len(h60_raw) >= 80 else None)
            except Exception:
                h60_tail = None
            try:
                m15_raw = datahub.read_local(sym, "15m")
                m15_tail = (m15_raw.tail(500).reset_index(drop=True)
                            if m15_raw is not None and len(m15_raw) >= 80 else None)
            except Exception:
                m15_tail = None

            jobs: list[tuple[str, object, object]] = []
            if "1d" in periods:
                jobs.append(("1d", daily_df, None))
            if "15m" in periods and m15_tail is not None:
                jobs.append(("15m", m15_tail, h60_tail))
            if "60m" in periods and h60_tail is not None:
                jobs.append(("60m", h60_tail, None))

            for period, df, mid_df in jobs:
                try:
                    if period == "15m":
                        res = st.compute(df, "15m", daily_df, mid_df, spec.get("tick_size"), spec)
                    elif period == "1d":
                        res = st.compute(df, "1d", df, None, spec.get("tick_size"), spec)
                    else:
                        res = st.compute(df, "60m", daily_df, df, spec.get("tick_size"), spec)
                    scanned += 1
                    sigs = res.get("signals") or []
                    if not sigs:
                        continue
                    picked = _recent_candidates(sigs, period, len(df), include_watch)
                    for sig in picked:
                        new_alerts.append(_make_alert(sym, period, sig, names.get(sym, "")))
                except Exception as e:
                    if len(errors) < 12:
                        errors.append(f"{sym}/{period}: {type(e).__name__}: {e}")

        old_state = load_state()
        old_by_key = {
            str(a.get("key")): a for a in old_state.get("alerts", [])
            if isinstance(a, dict) and a.get("key")
        }
        old_dismissed = {
            str(k) for k in (old_state.get("dismissed") or []) if k
        }
        known_keys = set(old_by_key) | old_dismissed
        now_s = _now()
        new_keys = []
        merged: list[dict] = []
        seen = set()
        for a in new_alerts:
            key = a["key"]
            if key in seen or key in old_dismissed:
                continue
            seen.add(key)
            prev = old_by_key.get(key)
            if prev:
                a["first_seen"] = prev.get("first_seen") or a["first_seen"]
                a["read"] = bool(prev.get("read"))
            elif key not in known_keys:
                new_keys.append(key)
            a["last_seen"] = now_s
            merged.append(a)

        # 保留旧提醒（用户还没处理的），避免下一次扫描把历史提醒冲掉。
        for key, prev in old_by_key.items():
            if key in seen or key in old_dismissed:
                continue
            item = dict(prev)
            item["read"] = bool(item.get("read"))
            merged.append(item)

        merged = _prune(merged, t0)
        # 被用户清除的 key 保留一段时间，避免同一根 K 线的旧信号再次弹出。
        dismissed = list(old_dismissed)[-2000:]
        state = {
            "updated_at": now_s,
            "data_end": global_last.strftime("%Y-%m-%d") if global_last is not None else None,
            "scanned": scanned,
            "found": len(new_alerts),
            "new": len(new_keys),
            "include_watch": bool(include_watch),
            "periods": periods,
            "alerts": merged,
            "new_keys": new_keys,
            "dismissed": dismissed,
            "skipped_stale": skipped_stale,
            "errors": errors,
        }
        _save_state(state)
        return state
    finally:
        _SCAN_LOCK.release()


def mark_read(keys: Optional[list[str]] = None) -> dict:
    with _STATE_LOCK:
        state = load_state()
        key_set = set(keys or [])
        changed = False
        for a in state.get("alerts", []):
            if not isinstance(a, dict):
                continue
            if not key_set or str(a.get("key")) in key_set:
                if not a.get("read"):
                    a["read"] = True
                    changed = True
        if changed:
            _save_state(state)
        return state


def clear(read_only: bool = True) -> dict:
    """清除提醒；默认只清已读，read_only=False 清空全部。

    被清除的 key 会进入 dismissed，避免下一次扫描把仍在最近窗口内的
    旧信号又当成新提醒弹出来。
    """
    with _STATE_LOCK:
        state = load_state()
        alerts = [a for a in state.get("alerts", []) if isinstance(a, dict)]
        removed = [a for a in alerts if (not read_only or a.get("read"))]
        kept = [a for a in alerts if (read_only and not a.get("read"))] if read_only else []
        dismissed = [str(k) for k in (state.get("dismissed") or []) if k]
        for a in removed:
            key = str(a.get("key") or "")
            if key and key not in dismissed:
                dismissed.append(key)
        state["alerts"] = kept
        state["dismissed"] = dismissed[-2000:]
        _save_state(state)
        return state

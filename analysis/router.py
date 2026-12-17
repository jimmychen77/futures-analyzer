"""独立技术分析模块的路由。

挂载点：
  GET  /analysis                      独立页面
  GET  /analysis/static/*             前端资源
  GET  /api/analysis/*                数据接口

主程序只需：
    try:
        from analysis.router import router
        app.include_router(router)
    except Exception:
        pass
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

router = APIRouter()

MODULE_DIR = Path(__file__).resolve().parent
STATIC_DIR = MODULE_DIR / "static"
DRAW_DIR = MODULE_DIR / "data" / "drawings"
CACHE_DIR = MODULE_DIR / "cache"
NAMES_FILE = CACHE_DIR / "names.json"
_DRAW_LOCK = threading.Lock()

# 中文名缓存：主程序目录接口偶尔会很慢，不能让它拖住 K 线请求。
# 本地兜底表保证 63 个品种始终有名字；主程序目录可用时以主程序为准。
# 成功时落盘到 analysis/cache/names.json，重启后先用旧表，再按需刷新。
_FALLBACK_NAMES = {
    "A0": "豆一", "AG0": "白银", "AL0": "铝", "AO0": "氧化铝", "AP0": "苹果",
    "AU0": "黄金", "B0": "豆二", "BC0": "国际铜", "BR0": "丁二烯橡胶", "BU0": "沥青",
    "BZ0": "纯苯", "C0": "玉米", "CF0": "棉花", "CJ0": "红枣", "CS0": "淀粉",
    "CU0": "铜", "CY0": "棉纱", "EB0": "苯乙烯", "EC0": "集运欧线", "EG0": "乙二醇",
    "FG0": "玻璃", "FU0": "燃油", "HC0": "热卷", "I0": "铁矿石", "J0": "焦炭",
    "JD0": "鸡蛋", "JM0": "焦煤", "L0": "塑料", "LC0": "碳酸锂", "LG0": "原木",
    "LH0": "生猪", "LU0": "低硫燃油", "M0": "豆粕", "MA0": "甲醇", "NI0": "镍",
    "NR0": "20号胶", "OI0": "菜油", "P0": "棕榈油", "PB0": "铅", "PF0": "短纤",
    "PG0": "液化气", "PK0": "花生", "PP0": "聚丙烯", "PR0": "瓶片", "PX0": "对二甲苯",
    "RB0": "螺纹钢", "RM0": "菜粕", "RU0": "橡胶", "SA0": "纯碱", "SC0": "原油",
    "SF0": "硅铁", "SH0": "烧碱", "SI0": "工业硅", "SM0": "锰硅", "SN0": "锡",
    "SP0": "纸浆", "SR0": "白糖", "SS0": "不锈钢", "TA0": "PTA", "UR0": "尿素",
    "V0": "PVC", "Y0": "豆油", "ZN0": "锌",
}
_NAMES = {"ts": 0.0, "map": dict(_FALLBACK_NAMES), "fail_ts": 0.0, "loaded": False}
_NAME_REFRESH = {"task": None}

_JOB = {
    "id": None,
    "running": False,
    "scope": "",
    "periods": [],
    "total": 0,
    "done": 0,
    "ok": 0,
    "failed": 0,
    "stale": 0,
    "appended": 0,
    "appended_by_period": {},
    "last_by_period": {},
    "errors": [],
    "current": "",
    "started": 0.0,
    "finished": 0.0,
}


def hub():
    from . import datahub
    return datahub


def ind():
    from . import indicators
    return indicators


def sig():
    from . import signals
    return signals


def zone_sig():
    # 交易机会策略二已升级为“趋势突破 · 量仓确认”；
    # 保留 strategy=zone 的 API id，避免旧页面/本地保存的选择失效。
    from . import strategy_trend
    return strategy_trend


def _num(v):
    try:
        f = float(v)
        return round(f, 6) if f == f else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ 前端

@router.get("/analysis", include_in_schema=False)
async def analysis_page():
    f = STATIC_DIR / "index.html"
    if not f.is_file():
        raise HTTPException(status_code=404, detail="analysis 前端未安装")
    return FileResponse(f, headers={
        "Cache-Control": "no-store, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    })


@router.get("/analysis/static/{name:path}", include_in_schema=False)
async def analysis_asset(name: str):
    base = STATIC_DIR.resolve()
    p = (STATIC_DIR / name).resolve()
    try:
        p.relative_to(base)
    except ValueError:
        raise HTTPException(status_code=404)
    if not p.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(p, headers={
        "Cache-Control": "no-store, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    })


# ------------------------------------------------------------------ 基础信息

def _load_names_cache() -> None:
    if _NAMES["loaded"]:
        return
    _NAMES["loaded"] = True
    try:
        data = json.loads(NAMES_FILE.read_text(encoding="utf-8"))
        m = data.get("map") if isinstance(data, dict) else None
        if isinstance(m, dict) and m:
            _NAMES["map"].update({
                str(k).upper(): str(v)
                for k, v in m.items()
                if k and v
            })
    except Exception:
        pass


def _save_names_cache(m: dict) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = NAMES_FILE.with_name(NAMES_FILE.name + f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(
            json.dumps({"updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "map": m},
                       ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        os.replace(tmp, NAMES_FILE)
    except Exception:
        pass


async def _refresh_names() -> dict:
    try:
        import httpx
        async with httpx.AsyncClient(timeout=1.5) as c:
            r = await c.get("http://127.0.0.1:8300/api/main-list")
            data = r.json()
        m = {
            str(it.get("symbol", "")).upper(): str(it.get("name", ""))
            for it in data.get("items", [])
            if it.get("symbol") and it.get("name")
        }
        if m:
            _NAMES["map"] = {**_FALLBACK_NAMES, **m}
            _NAMES["ts"] = time.time()
            _NAMES["fail_ts"] = 0.0
            _save_names_cache(_NAMES["map"])
        else:
            _NAMES["fail_ts"] = time.time()
    except Exception:
        _NAMES["fail_ts"] = time.time()
    return _NAMES["map"]


async def _main_names() -> dict:
    """返回中文名；有本地兜底表，绝不等待主程序目录接口。

    主程序目录只做后台刷新（30 分钟成功缓存 / 60 秒失败退避），
    避免主程序网络慢时拖住 K 线请求。
    """
    _load_names_cache()
    now = time.time()
    if now - _NAMES["ts"] < 1800:
        return _NAMES["map"]
    if now - _NAMES["fail_ts"] >= 60:
        task = _NAME_REFRESH.get("task")
        if task is None or task.done():
            _NAME_REFRESH["task"] = asyncio.create_task(_refresh_names())
    return _NAMES["map"]


@router.get("/api/analysis/meta")
async def meta():
    h = hub()
    names = await _main_names()
    syms = await asyncio.to_thread(h.symbols)
    return {
        "ok": True,
        "version": "0.1.0",
        "data_dir": str(h.DATA_DIR),
        "periods": list(h.PERIODS),
        "fetch_periods": list(h.FETCH_PERIODS),
        "symbol_count": len(syms),
        "name_count": sum(1 for s in syms if names.get(s)),
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_update": await asyncio.to_thread(h.last_update_summary),
    }


@router.get("/api/analysis/strategies")
async def strategies():
    """交易机会策略列表。主程序日线逻辑保持原样，新策略独立选择。"""
    return {
        "ok": True,
        "items": [
            {
                "id": "main",
                "name": "主程序日线博弈",
                "periods": ["1d"],
                "desc": "行情阶段 + 资金八状态 + G1/G1b/G2/G3/G4 闸门；只在日线显示。",
            },
            {
                "id": "zone",
                "name": "趋势突破 · 量仓确认",
                "periods": ["1d", "60m", "15m"],
                "desc": "v2.1：固定 D/H/M 评分 + 量仓分级；日线要求近端反向位>=2R且最近关键位评分<=2，15m 要求 D=6/H>=4 且偏离MA20<=2ATR；60m 观察；TP1=2R、TP2=3R；回放计成本。",
            },
        ],
    }


@router.get("/api/analysis/symbols")
async def symbols():
    h = hub()
    syms = await asyncio.to_thread(h.symbols)
    sp = await asyncio.to_thread(h.specs)
    names = await _main_names()
    items = []
    for s in syms:
        spec = sp.get(s, {}) or {}
        items.append({
            "symbol": s,
            "name": names.get(s, ""),
            "multiplier": spec.get("multiplier"),
            "tick": spec.get("tick_size"),
            "margin": spec.get("margin_rate"),
            "periods": [p for p in h.PERIODS if h.exists(s, p)],
        })
    return {"ok": True, "items": items}


@router.get("/api/analysis/overview")
async def overview():
    h = hub()
    rows = await asyncio.to_thread(h.overview)
    names = await _main_names()
    for r in rows:
        r["name"] = names.get(r["symbol"], "")
    return {"ok": True, "items": rows}


# ------------------------------------------------------------------ 信号提醒（独立于主程序 alerts.json）

class AlertScanReq(BaseModel):
    include_watch: bool = False


class AlertReadReq(BaseModel):
    keys: Optional[list[str]] = None


class AlertClearReq(BaseModel):
    all: bool = False


def _alert_mod():
    from . import signal_alerts
    return signal_alerts


@router.get("/api/analysis/signal-alerts")
async def signal_alerts_state():
    sa = _alert_mod()
    state = await asyncio.to_thread(sa.load_state)
    return {"ok": True, **state}


@router.post("/api/analysis/signal-alerts/scan")
async def signal_alerts_scan(req: AlertScanReq):
    sa = _alert_mod()
    names = await _main_names()
    state = await asyncio.to_thread(sa.scan, names, bool(req.include_watch))
    return {"ok": True, **state}


@router.post("/api/analysis/signal-alerts/read")
async def signal_alerts_read(req: AlertReadReq):
    sa = _alert_mod()
    state = await asyncio.to_thread(sa.mark_read, req.keys)
    return {"ok": True, **state}


@router.post("/api/analysis/signal-alerts/clear")
async def signal_alerts_clear(req: AlertClearReq):
    sa = _alert_mod()
    state = await asyncio.to_thread(sa.clear, not bool(req.all))
    return {"ok": True, **state}


# ------------------------------------------------------------------ 行情 + 指标

def _bar(row, period: str) -> dict:
    fmt = "%Y-%m-%d" if period == "1d" else "%Y-%m-%d %H:%M"
    try:
        d = row["date"].strftime(fmt)
    except Exception:
        d = str(row.get("date", ""))
    return {
        "d": d,
        "o": _num(row.get("open")),
        "h": _num(row.get("high")),
        "l": _num(row.get("low")),
        "c": _num(row.get("close")),
        "v": _num(row.get("volume")),
        "oi": _num(row.get("open_interest")),
        "st": _num(row.get("settle")),
    }


@router.get("/api/analysis/bars/{symbol}")
async def bars(
    symbol: str,
    period: str = "1d",
    limit: int = 600,
    fill: int = 1,
    refresh: int = 0,
    strategy: str = "main",
):
    h = hub()
    symbol = symbol.upper().strip()
    strategy = (strategy or "main").strip().lower()
    if strategy not in ("main", "zone"):
        raise HTTPException(status_code=400, detail="strategy 只支持 main / zone")
    if period not in h.PERIODS:
        raise HTTPException(status_code=400, detail=f"period 只支持 {', '.join(h.PERIODS)}")

    fetch: dict = {"fetched": False}
    if period == "120m":
        if fill:
            try:
                fetch = await h.ensure_fresh(symbol, "60m", persist=True, force=bool(refresh))
            except Exception as e:
                fetch = {"error": f"{type(e).__name__}: {e}"}
        base60 = await asyncio.to_thread(h.read_local, symbol, "60m")
        df = await asyncio.to_thread(h.resample_120, base60)
        if df.empty:
            df = await asyncio.to_thread(h.read_local, symbol, "120m")
    else:
        if fill:
            try:
                fetch = await h.ensure_fresh(symbol, period, persist=True, force=bool(refresh))
            except Exception as e:
                fetch = {"error": f"{type(e).__name__}: {e}"}
        df = await asyncio.to_thread(h.read_local, symbol, period)

    if df is None or df.empty:
        raise HTTPException(
            status_code=404,
            detail=f"{symbol} 没有 {period} 数据（可点“更新数据”抓取）",
        )

    limit = max(20, min(int(limit or 600), 5000))
    tail = df.tail(limit).reset_index(drop=True)
    start = len(df) - len(tail)

    inds = await asyncio.to_thread(ind().compute, df)
    inds = {k: (v[start:] if isinstance(v, list) else v) for k, v in inds.items()}

    # ---- 交易机会：main = 原主程序日线逻辑；zone = 趋势突破 · 量仓确认 ----
    signal_note = ""
    sig_payload: dict = {"signals": [], "context": None}
    tick = None
    spec = {}
    try:
        sp = await asyncio.to_thread(h.specs)
        spec = sp.get(symbol) or {}
        tick = spec.get("tick_size")
    except Exception:
        pass

    if strategy == "zone":
        if period not in zone_sig().SUPPORTED_PERIODS:
            signal_note = (
                f"趋势突破策略只支持日线 / 60分钟 / 15分钟；当前为 {period}。"
                "可切换周期查看对应机会。"
            )
        else:
            try:
                daily_df = df if period == "1d" else await asyncio.to_thread(h.read_local, symbol, "1d")
                h60_df = df if period == "60m" else await asyncio.to_thread(h.read_local, symbol, "60m")
                sig_payload = await asyncio.to_thread(
                    zone_sig().compute, df, period, daily_df, h60_df, tick, spec
                )
                signal_note = sig_payload.get("note", "") or ""
            except Exception as e:
                signal_note = f"趋势突破信号计算失败：{type(e).__name__}: {e}"
    elif period == "1d":
        try:
            # 只对“可见窗口 + 120 根预热”计算，避免每次都为十几年的历史做全量循环
            sub_n = min(len(df), max(limit + 120, 800))
            sub = df.tail(sub_n).reset_index(drop=True)
            offset = len(df) - len(sub)
            sig_payload = await asyncio.to_thread(sig().compute, sub, tick)
            for s in (sig_payload.get("signals") or []):
                try:
                    s["i"] = int(s.get("i", -1)) + offset
                except (TypeError, ValueError):
                    pass
        except Exception as e:
            signal_note = f"信号计算失败：{type(e).__name__}: {e}"
    else:
        signal_note = "主程序日线博弈逻辑只在日线显示；切换到日线查看，或选择“趋势突破 · 量仓确认”策略看 60m/15m。"

    sigs = []
    for s in (sig_payload.get("signals") or []):
        try:
            gi = int(s.get("i", -1))
        except (TypeError, ValueError):
            continue
        if gi >= start:
            item = dict(s)
            item["i"] = gi - start
            sigs.append(item)
    ctx_out = sig_payload.get("context")
    if isinstance(ctx_out, dict):
        ctx_out["last_signal"] = sigs[-1] if sigs else None

    quality = {
        "rows": int(len(df)),
        "dup": int(len(df) - df["date"].nunique()),
        "zero_volume": int((df["volume"].fillna(0) <= 0).sum()),
        "gap_events": int((df["gap_ratio_pct"].abs() >= 2).sum()) if "gap_ratio_pct" in df.columns else 0,
        "outliers": int((df["price_outlier"] == 1).sum()) if "price_outlier" in df.columns else 0,
    }

    last = df["date"].max()
    stale_days = None
    if period == "1d":
        ml = await asyncio.to_thread(h.market_last_date)
        if ml is not None:
            stale_days = int((ml.normalize() - last.normalize()).days)
    else:
        stale_days = max(0, (datetime.now() - last.to_pydatetime()).days)

    names = await _main_names()
    return {
        "ok": True,
        "symbol": symbol,
        "name": names.get(symbol, ""),
        "period": period,
        "strategy": strategy,
        "bars": [_bar(r, period) for _, r in tail.iterrows()],
        "indicators": inds,
        "signals": sigs,
        "context": ctx_out if isinstance(ctx_out, dict) else None,
        "signal_note": signal_note,
        "quality": quality,
        "meta": {
            "total_rows": int(len(df)),
            "start": df["date"].min().strftime("%Y-%m-%d %H:%M" if period != "1d" else "%Y-%m-%d"),
            "end": last.strftime("%Y-%m-%d %H:%M" if period != "1d" else "%Y-%m-%d"),
            "stale_days": stale_days,
            "fetch": fetch,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    }


# ------------------------------------------------------------------ AI 画线 / 结构分析

class AIAnalyzeReq(BaseModel):
    symbol: str
    period: str = "1d"
    limit: int = 240
    force: int = 0


@router.post("/api/analysis/ai/analyze")
async def ai_analyze(req: AIAnalyzeReq):
    """调用主程序已配置的 AI，返回趋势线/支撑阻力线 + 交易计划。

    不在这里保存画线，也不写行情；前端拿到 lines 后自行叠加/保存。
    """
    h = hub()
    symbol = (req.symbol or "").upper().strip()
    period = (req.period or "1d").strip()
    if not symbol:
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    if period not in h.PERIODS:
        raise HTTPException(status_code=400, detail=f"period 只支持 {', '.join(h.PERIODS)}")

    # 延迟导入，避免 analysis 模块在 app.py 末尾 include 时形成循环依赖。
    from . import chart_ai
    ai_call = None
    bridge_error = ""
    try:
        from app import _call_ai_simple  # type: ignore
        ai_call = _call_ai_simple
    except Exception as e:
        bridge_error = f"AI 桥接不可用：{type(e).__name__}: {e}"

    try:
        result = await chart_ai.analyze(
            symbol, period,
            limit=max(120, min(int(req.limit or 240), 600)),
            ai_call=ai_call,
            force=bool(req.force),
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    names = await _main_names()
    result["name"] = names.get(symbol, "")
    if bridge_error and not result.get("ai_used"):
        result["ai_error"] = bridge_error
    return result


# ------------------------------------------------------------------ 画线（品种+周期）

class DrawPoint(BaseModel):
    t: str
    p: float


class DrawItem(BaseModel):
    id: Optional[str] = None
    type: str
    p1: DrawPoint
    p2: Optional[DrawPoint] = None
    color: str = "#facc15"
    width: float = 1.5
    label: str = ""


class DrawReq(BaseModel):
    period: str = "1d"
    items: list[DrawItem] = []


def _draw_file(symbol: str, period: str) -> Path:
    s = re.sub(r"[^A-Za-z0-9_]", "", (symbol or "").upper())[:20] or "UNKNOWN"
    return DRAW_DIR / f"{s}_{period}.json"


@router.get("/api/analysis/drawings/{symbol}")
async def get_drawings(symbol: str, period: str = "1d"):
    h = hub()
    if period not in h.PERIODS:
        raise HTTPException(status_code=400, detail="period 不合法")
    p = _draw_file(symbol, period)
    if not p.is_file():
        return {"ok": True, "items": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        items = data.get("items", []) if isinstance(data, dict) else []
    except Exception:
        items = []
    return {"ok": True, "items": items if isinstance(items, list) else []}


@router.post("/api/analysis/drawings/{symbol}")
async def save_drawings(symbol: str, req: DrawReq):
    h = hub()
    if req.period not in h.PERIODS:
        raise HTTPException(status_code=400, detail="period 不合法")
    if len(req.items) > 2000:
        raise HTTPException(status_code=400, detail="画线数量超过 2000 条")

    items = []
    for it in req.items:
        if it.type not in ("hline", "trend", "rect"):
            continue
        t1 = str(it.p1.t or "").strip()
        if not t1:
            continue
        try:
            p1 = float(it.p1.p)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(p1):
            continue
        p2 = None
        if it.type in ("trend", "rect"):
            if it.p2 is None:
                continue
            t2 = str(it.p2.t or "").strip()
            if not t2:
                continue
            try:
                p2v = float(it.p2.p)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(p2v):
                continue
            p2 = {"t": t2[:32], "p": p2v}
        color = it.color if re.fullmatch(r"#[0-9a-fA-F]{6}", it.color or "") else "#facc15"
        try:
            width = float(it.width or 1.5)
        except (TypeError, ValueError):
            width = 1.5
        if not math.isfinite(width):
            width = 1.5
        items.append({
            "id": str(it.id or uuid.uuid4().hex[:10])[:40],
            "type": it.type,
            "p1": {"t": t1[:32], "p": p1},
            "p2": p2,
            "color": color,
            "width": round(max(1.0, min(4.0, width)), 2),
            "label": str(it.label or "")[:40],
        })

    p = _draw_file(symbol, req.period)
    payload = {
        "symbol": symbol.upper(),
        "period": req.period,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "items": items,
    }

    def _write():
        DRAW_DIR.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        with _DRAW_LOCK:
            os.replace(tmp, p)

    await asyncio.to_thread(_write)
    return {"ok": True, "count": len(items)}


# ------------------------------------------------------------------ 数据体检

@router.get("/api/analysis/health")
async def health(detail: int = 0):
    h = hub()
    data = await asyncio.to_thread(h.health, bool(detail))
    return {"ok": True, **data}


@router.get("/api/analysis/health/{symbol}")
async def health_symbol(symbol: str):
    h = hub()
    data = await asyncio.to_thread(h.symbol_health, symbol)
    return {"ok": bool(data.get("ok")), **data}


# ------------------------------------------------------------------ 更新任务

class UpdateReq(BaseModel):
    scope: str = "current"          # current | all
    symbol: Optional[str] = None
    periods: Optional[list[str]] = None


def _snapshot() -> dict:
    total = _JOB["total"] or 0
    done = _JOB["done"] or 0
    ended = _JOB["finished"] or time.time()
    elapsed = (ended - _JOB["started"]) if _JOB["started"] else 0
    pct = round(done / total * 100, 1) if total else 0
    eta = None
    if done and total and done < total:
        eta = round(elapsed / done * (total - done), 1)
    return {
        **{k: v for k, v in _JOB.items() if k != "errors"},
        "errors": _JOB["errors"][-30:],
        "pct": pct,
        "elapsed": round(elapsed, 1),
        "eta": eta,
    }


async def _run_update(syms: list[str], periods: list[str]) -> None:
    h = hub()
    sem = asyncio.Semaphore(4)

    async def one(sym: str, per: str):
        async with sem:
            err = None
            for attempt in range(2):
                try:
                    r = await h.ensure_fresh(sym, per, persist=True, force=True)
                    err = r.get("error")
                    if not err:
                        _JOB["ok"] += 1
                        added = int(r.get("appended") or 0)
                        _JOB["appended"] += added
                        if r.get("source_stale"):
                            _JOB["stale"] += 1
                        _JOB["appended_by_period"][per] = (
                            _JOB["appended_by_period"].get(per, 0) + added
                        )
                        if r.get("last"):
                            _JOB["last_by_period"][per] = r["last"]
                        # 数据源没有滞后时，允许更新完成后的图表加载立即读取
                        # 本地文件，显示“已是最新”而不是“60 秒内已抓过”。
                        if not r.get("source_stale"):
                            try:
                                h.clear_fetch_throttle(sym, per)
                            except Exception:
                                pass
                        break
                except Exception as e:
                    err = f"{type(e).__name__}: {e}"
                if attempt == 0:
                    await asyncio.sleep(1.0)
            if err:
                _JOB["failed"] += 1
                if len(_JOB["errors"]) < 60:
                    _JOB["errors"].append(f"{sym} {per}: {err}")
            _JOB["done"] += 1
            _JOB["current"] = f"{sym} {per}"
            await asyncio.sleep(0.05)

    await asyncio.gather(*(one(s, p) for s in syms for p in periods))
    _JOB["running"] = False
    _JOB["finished"] = time.time()
    _JOB["current"] = ""


@router.post("/api/analysis/update")
async def start_update(req: UpdateReq):
    h = hub()
    if _JOB["running"]:
        return {"ok": False, "running": True, "job": _snapshot(),
                "message": "已有更新任务在运行，请等待完成"}

    if req.scope == "all":
        syms = await asyncio.to_thread(h.symbols)
        scope = f"全部 {len(syms)} 个品种"
    else:
        if not req.symbol:
            raise HTTPException(status_code=400, detail="scope=current 时必须提供 symbol")
        syms = [req.symbol.upper().strip()]
        scope = syms[0]

    periods = [p for p in (req.periods or list(h.FETCH_PERIODS)) if p in h.FETCH_PERIODS]
    if not periods:
        raise HTTPException(status_code=400, detail="没有可更新的周期")

    _JOB.update({
        "id": uuid.uuid4().hex[:8],
        "running": True,
        "scope": scope,
        "periods": periods,
        "total": len(syms) * len(periods),
        "done": 0,
        "ok": 0,
        "failed": 0,
        "stale": 0,
        "appended": 0,
        "appended_by_period": {},
        "last_by_period": {},
        "errors": [],
        "current": "",
        "started": time.time(),
        "finished": 0.0,
    })
    asyncio.create_task(_run_update(syms, periods))
    return {"ok": True, "running": True, "job": _snapshot()}


@router.get("/api/analysis/update/status")
async def update_status():
    return {"ok": True, "job": _snapshot()}


@router.get("/api/analysis/update/log")
async def update_log(limit: int = 200):
    h = hub()
    items = await asyncio.to_thread(h.read_update_log, limit)
    return {"ok": True, "items": items}

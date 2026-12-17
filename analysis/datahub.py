"""数据访问层。

设计原则
--------
1. 本地 parquet 优先：读 analysis/data，毫秒级出图；
2. 按需补齐：本地落后时，从新浪（akshare）抓最新一段，合并去重后原子写回；
3. 写回保留原文件列结构与 dtype，避免破坏已有数据；
4. 所有写操作串行化（全局 threading.Lock），先写 .tmp 再 os.replace；
5. 1 分钟线靠“每次更新追加”逐步累积（新浪单次上限 1023 根）。

本模块不 import app.py，避免循环依赖。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd

MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data"
CACHE_DIR = MODULE_DIR / "cache"
DAILY_DIR = DATA_DIR / "futures"
INTRADAY_DIR = DATA_DIR / "futures_intraday"
SPEC_FILE = DATA_DIR / "contract_specs.json"
UPDATE_LOG = CACHE_DIR / "update_log.json"

PERIODS = ("1d", "1m", "5m", "15m", "30m", "60m", "120m")
FETCH_PERIODS = ("1d", "1m", "5m", "15m", "30m", "60m")  # 120m 由 60m 合成

CANON = ["date", "open", "high", "low", "close", "volume", "open_interest"]

DEFAULT_DAILY_COLS = [
    "date", "symbol", "open", "high", "low", "close", "volume", "open_interest",
    "gap_ratio_pct", "gap_flag", "contract_month", "return_mad_score", "price_outlier",
    "large_gap_flag", "roll_flag", "quality_version", "dominant_contract",
    "dominant_open_interest", "dominant_volume", "dominant_close", "dominant_settle",
    "roll_old_contract", "roll_old_price", "roll_new_price", "roll_link_ratio",
    "roll_price_field", "reference_ohlc_match", "selection_method",
]

DEFAULT_INTRADAY_COLS = [
    "date", "symbol", "open", "high", "low", "close", "volume", "open_interest",
    "gap_ratio_pct", "large_gap_flag", "gap_flag", "contract_month", "roll_flag",
    "quality_version", "return_mad_score", "price_outlier",
]

_OBJ_COLS = {
    "symbol", "contract_month", "dominant_contract", "roll_old_contract",
    "roll_old_price", "roll_new_price", "roll_link_ratio", "roll_price_field",
    "reference_ohlc_match", "selection_method",
}
_NAN_COLS = {
    "return_mad_score", "dominant_open_interest", "dominant_volume",
    "dominant_close", "dominant_settle", "gap_ratio_pct",
}

_READ_CACHE: dict[tuple, pd.DataFrame] = {}
_CACHE_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()

_MARKET = {"ts": 0.0, "date": None}
_CAL = {"ts": 0.0, "days": set()}
_OVERVIEW = {"ts": 0.0, "rows": []}
_HEALTH = {"ts": 0.0, "key": "", "data": None}
_SPECS = {"ts": 0.0, "data": {}}

_LAST_FETCH: dict[tuple[str, str], float] = {}
_FETCH_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


# ------------------------------------------------------------------ 基础

def ensure_dirs() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (INTRADAY_DIR / "1m").mkdir(parents=True, exist_ok=True)


def path_for(symbol: str, period: str) -> Path:
    symbol = symbol.upper().strip()
    if period == "1d":
        return DAILY_DIR / f"{symbol}.parquet"
    return INTRADAY_DIR / period / f"{symbol}.parquet"


def exists(symbol: str, period: str) -> bool:
    return path_for(symbol, period).is_file()


def symbols() -> list[str]:
    if not DAILY_DIR.is_dir():
        return []
    return sorted(p.stem.upper() for p in DAILY_DIR.glob("*.parquet"))


def specs() -> dict:
    now = time.time()
    if now - _SPECS["ts"] < 3600 and _SPECS["data"]:
        return _SPECS["data"]
    try:
        raw = json.loads(SPEC_FILE.read_text(encoding="utf-8"))
        _SPECS["data"] = raw.get("specs", {}) or {}
        _SPECS["ts"] = now
    except Exception:
        pass
    return _SPECS["data"]


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=CANON + ["settle"])
    df = df.copy()
    if "date" not in df.columns and "datetime" in df.columns:
        df = df.rename(columns={"datetime": "date"})
    if "open_interest" not in df.columns and "hold" in df.columns:
        df = df.rename(columns={"hold": "open_interest"})
    if "date" not in df.columns:
        return pd.DataFrame(columns=CANON + ["settle"])
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    if "open_interest" not in df.columns:
        df["open_interest"] = 0
    if "settle" not in df.columns:
        df["settle"] = pd.NA
    for c in ("open", "high", "low", "close", "volume", "open_interest", "settle"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = (
        df.dropna(subset=["date"])
        .drop_duplicates(subset=["date"], keep="last")
        .sort_values("date")
        .reset_index(drop=True)
    )
    return df


def read_local(symbol: str, period: str) -> pd.DataFrame:
    p = path_for(symbol, period)
    if not p.is_file():
        return pd.DataFrame(columns=CANON + ["settle"])
    try:
        st = p.stat()
    except OSError:
        return pd.DataFrame(columns=CANON + ["settle"])
    key = (str(p), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _READ_CACHE.get(key)
    if hit is not None:
        return hit.copy()
    try:
        raw = pd.read_parquet(p)
    except Exception:
        return pd.DataFrame(columns=CANON + ["settle"])
    df = _normalize(raw)
    with _CACHE_LOCK:
        if len(_READ_CACHE) > 200:
            _READ_CACHE.clear()
        _READ_CACHE[key] = df
    return df.copy()


def _expected_last_date() -> pd.Timestamp:
    """按工作日粗估“市场最近应有数据的日期”（不处理法定节假日，宁可多抓一次）。"""
    now = datetime.now()
    d = now.date()
    if d.weekday() >= 5 or now.time() < dtime(9, 0):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return pd.Timestamp(d)


def market_last_date() -> Optional[pd.Timestamp]:
    now = time.time()
    if now - _MARKET["ts"] < 60 and _MARKET["date"] is not None:
        return _MARKET["date"]
    last = None
    for p in DAILY_DIR.glob("*.parquet"):
        try:
            s = pd.to_datetime(pd.read_parquet(p, columns=["date"])["date"], errors="coerce")
            v = s.max()
            if pd.notna(v) and (last is None or v > last):
                last = v
        except Exception:
            continue
    guess = _expected_last_date()
    if last is None or guess > last.normalize():
        last = guess
    _MARKET.update(ts=now, date=last)
    return last


def trading_days() -> set:
    now = time.time()
    if now - _CAL["ts"] < 600 and _CAL["days"]:
        return _CAL["days"]
    days: set = set()
    for p in DAILY_DIR.glob("*.parquet"):
        try:
            s = pd.to_datetime(pd.read_parquet(p, columns=["date"])["date"], errors="coerce")
            days.update(s.dropna().dt.normalize().tolist())
        except Exception:
            continue
    _CAL.update(ts=now, days=days)
    return days


def _market_open(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.time()
    return (
        dtime(8, 55) <= t <= dtime(11, 35)
        or dtime(13, 25) <= t <= dtime(15, 10)
        or t >= dtime(20, 55)
        or t <= dtime(2, 35)
    )


# ------------------------------------------------------------------ 抓取

def _last_ts(df: pd.DataFrame) -> Optional[pd.Timestamp]:
    if df is None or df.empty or "date" not in df.columns:
        return None
    s = pd.to_datetime(df["date"], errors="coerce").dropna()
    return s.max() if len(s) else None


def _source_lagging(local: pd.DataFrame, tail: pd.DataFrame, period: str) -> bool:
    """判断本次抓取是否只是拿到了滞后的快照。

    新浪的日线接口偶发在连续两次请求间回退到前一交易日；如果本地也还停在
    前一交易日，就值得再抓一次，而不是把“0 根新增”当成已是最新。
    """
    t = _last_ts(tail)
    l = _last_ts(local)
    if t is None:
        return True
    if period == "1d":
        exp = _expected_last_date()
        if l is not None and l.normalize() >= exp.normalize():
            return False
        return t.normalize() < exp.normalize() and (l is None or t.normalize() <= l.normalize())
    if not _is_stale(local, period):
        return False
    return l is not None and t <= l


_SINA_DAILY_URL = (
    "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/"
    "var%20_{symbol}{stamp}=/InnerFuturesNewService.getDailyKLine"
)
_SINA_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_DAILY_COLS = {
    "d": "date", "o": "open", "h": "high", "l": "low", "c": "close",
    "v": "volume", "p": "open_interest", "s": "settle",
}


def _fetch_daily_direct(symbol: str) -> pd.DataFrame:
    """直接请求新浪日线，回调名与行情页一致（按品种+日期命名）。

    akshare 用固定的回调名 `_V21052021_4_12`，实测经常命中前一交易日的
    缓存快照；换成行情页自己的按日期回调，拿到当日行情的概率明显更高。
    """
    import requests

    stamp = datetime.now().strftime("%Y_%m_%d")
    r = requests.get(
        _SINA_DAILY_URL.format(symbol=symbol, stamp=stamp),
        params={"symbol": symbol, "_": stamp},
        headers={
            "User-Agent": _SINA_UA,
            "Referer": f"https://finance.sina.com.cn/futures/quotes/{symbol}.shtml",
        },
        timeout=12,
    )
    r.raise_for_status()
    text = r.text
    if "=(" not in text:
        raise ValueError("日线接口返回格式异常")
    rows = json.loads(text.split("=(", 1)[1].rsplit(");", 1)[0])
    if not rows:
        raise ValueError("日线接口返回空数据")
    df = pd.DataFrame(rows).rename(columns=_DAILY_COLS)
    return df


def _fetch_daily_akshare(symbol: str) -> pd.DataFrame:
    import akshare as ak

    df = ak.futures_zh_daily_sina(symbol=symbol)
    return df.rename(columns={"hold": "open_interest"})


def fetch_tail(symbol: str, period: str, variant: int = 0) -> pd.DataFrame:
    """从新浪抓一份尾部数据（日线为全历史，分钟线最多 1023 根）。

    variant 用于日线重试：在“行情页按日期回调”和 akshare 固定回调之间轮换，
    两个入口的 CDN 缓存状态并不完全同步。
    """
    symbol = symbol.upper().strip()
    if period == "1d":
        fetchers = (_fetch_daily_direct, _fetch_daily_akshare)
        order = (variant % 2, (variant + 1) % 2)
        last_err: Optional[Exception] = None
        df = None
        for i in order:
            try:
                df = fetchers[i](symbol)
                break
            except Exception as e:
                last_err = e
        if df is None:
            raise last_err or RuntimeError("日线抓取失败")
        if "date" not in df.columns:
            raise ValueError("日线接口返回缺少 date 列")
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df["symbol"] = symbol
        return df.dropna(subset=["date"])
    if period == "120m":
        raise ValueError("120m 由 60m 合成，不单独抓取")
    if period not in FETCH_PERIODS:
        raise ValueError(f"不支持的周期：{period}")
    import akshare as ak

    df = ak.futures_zh_minute_sina(symbol=symbol, period=period.rstrip("m"))
    df = df.rename(columns={"datetime": "date", "hold": "open_interest"})
    if "date" not in df.columns:
        raise ValueError("分钟接口返回缺少 datetime 列")
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["symbol"] = symbol
    return df.dropna(subset=["date"])


def _default_value(col: str):
    if col == "quality_version":
        return 100  # 100 = 由分析模块追加，未走原始质量流水线
    if col in _OBJ_COLS:
        return ""
    if col in _NAN_COLS:
        return float("nan")
    return 0


def _cast_like(series: pd.Series, dtype, old_values: Optional[pd.Series] = None) -> pd.Series:
    try:
        if pd.api.types.is_datetime64_any_dtype(dtype):
            return pd.to_datetime(series, errors="coerce")
        if pd.api.types.is_bool_dtype(dtype):
            return series.map(lambda v: False if v is None or v == "" or (isinstance(v, float) and pd.isna(v)) else bool(v)).astype(bool)
        if pd.api.types.is_integer_dtype(dtype):
            vals = pd.to_numeric(series, errors="coerce")
            if vals.notna().all() and ((vals % 1).abs() < 1e-9).all():
                return vals.astype(dtype)
            return vals.astype("float64")
        if pd.api.types.is_float_dtype(dtype):
            return pd.to_numeric(series, errors="coerce").astype(dtype)
        if pd.api.types.is_object_dtype(dtype):
            sample = old_values.dropna() if old_values is not None else series.dropna()
            kinds = set(type(v) for v in sample)
            if not kinds:
                return series.fillna("").astype(str)
            if kinds <= {bool}:
                return series.map(lambda v: False if v is None or v == "" or (isinstance(v, float) and pd.isna(v)) else bool(v)).astype(bool)
            if kinds <= {str}:
                return series.fillna("").astype(str)
            if kinds <= {int, float}:
                return pd.to_numeric(series, errors="coerce")
            return series.map(
                lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)
            ).astype(str)
    except Exception:
        pass
    return series


def merge_and_write(symbol: str, period: str, new_df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """把新数据合并进本地 parquet（去重保新、保留列序与 dtype、原子替换）。"""
    ensure_dirs()
    p = path_for(symbol, period)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK:
        old = pd.read_parquet(p) if p.is_file() else pd.DataFrame()
        old_dtypes = dict(old.dtypes) if len(old.columns) else {}
        target_cols = list(old.columns) if len(old.columns) else (
            DEFAULT_DAILY_COLS if period == "1d" else DEFAULT_INTRADAY_COLS
        )
        new = new_df.copy()
        new["date"] = pd.to_datetime(new["date"], errors="coerce")
        new = new.dropna(subset=["date"])

        # 只追加“本地没有的日期”，并允许刷新最后一根（盘中 bar 会变）。
        # 这样不会用新浪原始行覆盖历史行的质量标记 / 主力合约元数据。
        if len(old.columns) and len(old):
            old_max = pd.to_datetime(old["date"].max())
            keep_from = old_max if period == "1d" else old_max - pd.Timedelta(hours=2)
            new = new[new["date"] >= keep_from]

        for c in target_cols:
            if c not in new.columns:
                new[c] = _default_value(c)
            elif c not in ("date", "symbol"):
                if new[c].dtype == object and c not in _OBJ_COLS:
                    new[c] = pd.to_numeric(new[c], errors="coerce")
        new = new[target_cols]

        if new.empty:
            return old, 0

        before = len(old)
        out = pd.concat([old, new], ignore_index=True) if before else new.copy()
        out = (
            out.drop_duplicates(subset=["date"], keep="last")
            .sort_values("date")
            .reset_index(drop=True)
        )

        # 被“刷新”的最后一根：行情字段用新值，质量标记/主力元数据保留旧值
        if before and len(old.columns) and "date" in old.columns:
            meta_cols = [c for c in target_cols if c not in
                         ("date", "open", "high", "low", "close", "volume", "open_interest")]
            try:
                old_idx = old.copy()
                old_idx["date"] = pd.to_datetime(old_idx["date"])
                old_idx = old_idx.set_index("date")
                out_idx = out.copy()
                out_idx["date"] = pd.to_datetime(out_idx["date"])
                out_idx = out_idx.set_index("date")
                for c in meta_cols:
                    if c in old_idx.columns:
                        mapped = pd.Series(out_idx.index.map(old_idx[c]), index=out_idx.index)
                        out_idx[c] = mapped.where(mapped.notna(), out_idx[c])
                out = out_idx.reset_index()[target_cols]
            except Exception:
                pass

        if "selection_method" in out.columns:
            if before and "date" in old.columns:
                old_dates = set(pd.to_datetime(old["date"]).tolist())
                mask = ~pd.to_datetime(out["date"]).isin(old_dates)
            else:
                mask = pd.Series(True, index=out.index)
            out.loc[mask & (out["selection_method"] == ""), "selection_method"] = "analysis_append"

        # 只给新增/缺失的行补跳空比例，不动原始质量标记
        if "gap_ratio_pct" in out.columns and len(out) > 1:
            miss = out["gap_ratio_pct"].isna()
            if miss.any():
                calc = (out["open"].astype(float) / out["close"].astype(float).shift(1) - 1) * 100
                out.loc[miss, "gap_ratio_pct"] = calc[miss]
            out["gap_ratio_pct"] = pd.to_numeric(out["gap_ratio_pct"], errors="coerce").fillna(0.0)

        for c, dt in old_dtypes.items():
            if c in out.columns:
                out[c] = _cast_like(out[c], dt, old[c] if c in old.columns else None)

        tmp = p.with_name(p.name + ".tmp")
        out.to_parquet(tmp, index=False)
        os.replace(tmp, p)

    # 让汇总类缓存立即失效
    _OVERVIEW["ts"] = 0.0
    _HEALTH["ts"] = 0.0
    _CAL["ts"] = 0.0
    _MARKET["ts"] = 0.0
    return out, len(out) - before


def _is_stale(df: pd.DataFrame, period: str) -> bool:
    if df is None or df.empty:
        return True
    last = pd.to_datetime(df["date"].max())
    if pd.isna(last):
        return True
    if period == "1d":
        ml = market_last_date()
        if ml is None:
            return True
        return last.normalize() < ml.normalize()
    if _market_open():
        return (datetime.now() - last.to_pydatetime()).total_seconds() > 900
    ml = market_last_date()
    return ml is not None and last.normalize() < ml.normalize()


def _log_append(symbol: str, period: str, appended: int, error: Optional[str], duration: float) -> None:
    try:
        ensure_dirs()
        with _LOG_LOCK:
            items = []
            if UPDATE_LOG.is_file():
                try:
                    items = json.loads(UPDATE_LOG.read_text(encoding="utf-8"))
                except Exception:
                    items = []
            items.append({
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": symbol,
                "period": period,
                "appended": int(appended),
                "duration_ms": int(duration * 1000),
                "error": error or "",
            })
            UPDATE_LOG.write_text(
                json.dumps(items[-3000:], ensure_ascii=False, indent=1), encoding="utf-8"
            )
    except Exception:
        pass


def read_update_log(limit: int = 200) -> list[dict]:
    try:
        if not UPDATE_LOG.is_file():
            return []
        items = json.loads(UPDATE_LOG.read_text(encoding="utf-8"))
        return list(items)[-max(1, min(limit, 2000)):][::-1]
    except Exception:
        return []


def clear_fetch_throttle(symbol: str, period: str) -> None:
    """显式更新完成后允许下一次查询立即核对本地文件。

    否则查询会在 60 秒节流窗口内返回“60 秒内已抓过”，即使更新任务刚刚
    写入新数据，界面看起来也像“没有更新”。
    """
    _LAST_FETCH.pop((symbol.upper().strip(), period), None)


async def ensure_fresh(
    symbol: str,
    period: str,
    persist: bool = True,
    force: bool = False,
    timeout: float = 30.0,
) -> dict:
    """确保某品种某周期尽量新；返回补齐结果（不抛异常）。"""
    symbol = symbol.upper().strip()
    if period == "120m":
        return {"symbol": symbol, "period": period, "skipped": True,
                "reason": "120m 由 60m 合成", "appended": 0}
    key = (symbol, period)
    lock = _FETCH_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        local = await asyncio.to_thread(read_local, symbol, period)
        if not force:
            if time.time() - _LAST_FETCH.get(key, 0) < 60:
                return {"symbol": symbol, "period": period, "rows": len(local),
                        "appended": 0, "skipped": True, "reason": "60 秒内已抓过"}
            if not _is_stale(local, period):
                return {"symbol": symbol, "period": period, "rows": len(local),
                        "appended": 0, "skipped": True, "reason": "已是最新"}

        t0 = time.time()
        # 新浪日线接口经常在“前一交易日/当日”两份缓存快照之间摇摆，单次请求
        # 拿到的未必最新。若本地落后就多抓几次、保留日期最新的一份；日线在
        # 两个入口之间轮换（variant），避免一直撞同一个缓存。
        tries = 6 if period == "1d" else 3
        deadline = t0 + (45.0 if period == "1d" else min(timeout * 2, 60.0))
        tail: Optional[pd.DataFrame] = None
        first_err: Optional[str] = None
        for i in range(tries):
            if i and time.time() >= deadline:
                break
            try:
                cand = await asyncio.wait_for(
                    asyncio.to_thread(fetch_tail, symbol, period, i), timeout=timeout
                )
            except Exception as e:
                if first_err is None:
                    first_err = f"{type(e).__name__}: {e}"
                cand = None
            if cand is not None and not cand.empty:
                ct, tt = _last_ts(cand), _last_ts(tail)
                if tt is None or (ct is not None and ct > tt):
                    tail = cand
            if tail is not None and not _source_lagging(local, tail, period):
                break
            if i + 1 < tries:
                await asyncio.sleep(0.25 + 0.1 * i)

        if tail is None:
            msg = first_err or "抓取失败"
            await asyncio.to_thread(_log_append, symbol, period, 0, msg, time.time() - t0)
            return {"symbol": symbol, "period": period, "rows": len(local),
                    "appended": 0, "error": msg}
        source_stale = _source_lagging(local, tail, period)
        _LAST_FETCH[key] = time.time()

        if persist:
            try:
                merged, appended = await asyncio.wait_for(
                    asyncio.to_thread(merge_and_write, symbol, period, tail), timeout=20
                )
            except Exception as e:
                msg = f"写盘失败 {type(e).__name__}: {e}"
                await asyncio.to_thread(_log_append, symbol, period, 0, msg, time.time() - t0)
                return {"symbol": symbol, "period": period, "rows": len(local),
                        "appended": 0, "error": msg}
        else:
            tail_n = _normalize(tail)
            merged = (
                pd.concat([local, tail_n], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
            )
            appended = max(0, len(merged) - len(local))

        await asyncio.to_thread(_log_append, symbol, period, appended, None, time.time() - t0)
        return {
            "symbol": symbol,
            "period": period,
            "rows": len(merged),
            "before": len(local),
            "appended": appended,
            "last": _fmt_dt(merged["date"].max(), period),
            "source_stale": bool(source_stale),
            "duration_ms": int((time.time() - t0) * 1000),
        }


# ------------------------------------------------------------------ 合成 / 统计

def resample_120(df60: pd.DataFrame) -> pd.DataFrame:
    """由 60 分钟线合成 120 分钟线（按连续交易时段分组，避免隔夜拼接）。"""
    if df60 is None or df60.empty:
        return pd.DataFrame(columns=CANON + ["settle"])
    d = df60.copy().set_index("date").sort_index()
    gap = d.index.to_series().diff().dt.total_seconds().fillna(0) > 5400
    grp = gap.cumsum()
    grp.name = "sess"
    agg = d.groupby(grp).resample("120min", origin="start").agg({
        "open": "first", "high": "max", "low": "min", "close": "last",
        "volume": "sum", "open_interest": "last",
    })
    agg = agg.dropna(subset=["open", "close"]).reset_index()
    keep = [c for c in ("date", "open", "high", "low", "close", "volume", "open_interest") if c in agg.columns]
    agg = agg[keep]
    return _normalize(agg)


def overview() -> list[dict]:
    now = time.time()
    if now - _OVERVIEW["ts"] < 60 and _OVERVIEW["rows"]:
        return _OVERVIEW["rows"]
    rows = []
    ml = market_last_date()
    for p in sorted(DAILY_DIR.glob("*.parquet")):
        try:
            df = pd.read_parquet(p, columns=["date", "close", "volume", "open_interest"])
            if df.empty:
                continue
            df = df.dropna(subset=["close"])
            if df.empty:
                continue
            last = df.iloc[-1]
            prev = df.iloc[-2] if len(df) > 1 else last
            chg = (float(last["close"]) / float(prev["close"]) - 1) * 100 if float(prev["close"]) else None
            d = pd.to_datetime(last["date"])
            stale = int((ml.normalize() - d.normalize()).days) if ml is not None and pd.notna(d) else None
            rows.append({
                "symbol": p.stem.upper(),
                "close": _round(last["close"], 4),
                "change_pct": _round(chg, 2),
                "volume": _round(last["volume"], 0),
                "open_interest": _round(last["open_interest"], 0),
                "last_date": d.strftime("%Y-%m-%d") if pd.notna(d) else "",
                "stale_days": stale,
                "rows": int(len(df)),
            })
        except Exception:
            continue
    _OVERVIEW.update(ts=now, rows=rows)
    return rows


def _round(v, n=4):
    try:
        f = float(v)
        return round(f, n) if f == f else None
    except (TypeError, ValueError):
        return None


def _fmt_dt(v, period: str) -> str:
    try:
        t = pd.to_datetime(v)
        if pd.isna(t):
            return ""
        return t.strftime("%Y-%m-%d") if period == "1d" else t.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _scan_dir(dirp: Path, period: str, detail: bool) -> dict:
    files = sorted(dirp.glob("*.parquet")) if dirp.is_dir() else []
    items = []
    for p in files:
        try:
            s = pd.to_datetime(pd.read_parquet(p, columns=["date"])["date"], errors="coerce").dropna()
            items.append({
                "symbol": p.stem.upper(),
                "rows": int(len(s)),
                "start": s.min().strftime("%Y-%m-%d %H:%M") if period != "1d" else s.min().strftime("%Y-%m-%d"),
                "end": s.max().strftime("%Y-%m-%d %H:%M") if period != "1d" else s.max().strftime("%Y-%m-%d"),
                "dup": int(len(s) - s.nunique()),
            })
        except Exception as e:
            items.append({"symbol": p.stem.upper(), "rows": 0, "start": "", "end": "", "dup": 0,
                          "error": f"{type(e).__name__}: {e}"})
    valid = [x for x in items if x.get("end")]
    max_end = max((x["end"] for x in valid), default="")
    for x in valid:
        try:
            x["stale_days"] = max(0, (pd.to_datetime(max_end) - pd.to_datetime(x["end"])).days)
        except Exception:
            x["stale_days"] = None
    items.sort(key=lambda x: (-(x.get("stale_days") or 0), x["symbol"]))
    try:
        exp = _expected_last_date()
        behind = max(0, (exp.normalize() - pd.to_datetime(max_end).normalize()).days) if max_end else None
    except Exception:
        behind = None
    return {
        "period": period,
        "files": len(items),
        "rows": sum(x["rows"] for x in items),
        "start": min((x["start"] for x in valid), default=""),
        "end": max_end,
        "behind_days": behind,
        "stale_files": sum(1 for x in valid if (x.get("stale_days") or 0) > 0),
        "items": items if detail else [],
    }


def health(detail: bool = False) -> dict:
    now = time.time()
    key = "detail" if detail else "summary"
    if now - _HEALTH["ts"] < 120 and _HEALTH["key"] == key and _HEALTH["data"]:
        return _HEALTH["data"]
    data = {
        "data_dir": str(DATA_DIR),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "daily": _scan_dir(DAILY_DIR, "1d", detail),
        "intraday": {
            per: _scan_dir(INTRADAY_DIR / per, per, detail)
            for per in ("1m", "5m", "15m", "30m", "60m", "120m")
        },
    }
    # 120m 不在本地单独更新，由 60m 实时合成
    base60 = data["intraday"].get("60m", {})
    i120 = data["intraday"].get("120m", {})
    if i120 and base60:
        i120["derived_from"] = "60m"
        i120["end"] = base60.get("end", i120.get("end"))
        i120["behind_days"] = base60.get("behind_days")
        i120["stale_files"] = base60.get("stale_files")
    _HEALTH.update(ts=now, key=key, data=data)
    return data


def symbol_health(symbol: str) -> dict:
    symbol = symbol.upper().strip()
    df = read_local(symbol, "1d")
    if df.empty:
        return {"symbol": symbol, "ok": False, "error": "无本地日线数据"}
    days = trading_days()
    start, end = df["date"].min().normalize(), df["date"].max().normalize()
    expected = sorted(d for d in days if start <= d <= end)
    actual = set(df["date"].dt.normalize().tolist())
    missing = [d.strftime("%Y-%m-%d") for d in expected if d not in actual]
    gaps = []
    if "gap_ratio_pct" in df.columns:
        g = df[df["gap_ratio_pct"].abs() >= 2.0]
        gaps = [{"date": d.strftime("%Y-%m-%d"), "gap_pct": _round(v, 2)}
                for d, v in zip(g["date"], g["gap_ratio_pct"])][-40:]
    zero_vol = int((pd.to_numeric(df["volume"], errors="coerce").fillna(0) <= 0).sum())
    nulls = {c: int(df[c].isna().sum()) for c in ("open", "high", "low", "close", "volume", "open_interest")
             if c in df.columns}
    minute = read_local(symbol, "5m")
    bars_per_day = {}
    if not minute.empty:
        s = minute.groupby(minute["date"].dt.strftime("%Y-%m-%d")).size()
        bars_per_day = {k: int(v) for k, v in s.tail(30).items()}
    return {
        "symbol": symbol,
        "ok": True,
        "rows": int(len(df)),
        "start": start.strftime("%Y-%m-%d"),
        "end": end.strftime("%Y-%m-%d"),
        "expected_days": len(expected),
        "missing_days": missing[-60:],
        "missing_count": len(missing),
        "dup": int(len(df) - df["date"].nunique()),
        "zero_volume": zero_vol,
        "nulls": nulls,
        "gaps": gaps,
        "bars_per_day_5m": bars_per_day,
    }


def last_update_summary() -> dict:
    items = read_update_log(3000)
    if not items:
        return {"count": 0, "last": None, "last_success": None}
    ok = next((x for x in items if not x.get("error")), None)
    return {"count": len(items), "last": items[0], "last_success": ok}

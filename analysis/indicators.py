"""技术指标（纯 pandas/numpy，无第三方 TA 依赖）。

统一返回「与输入等长的 list」，NaN 转 None，方便直接 JSON 序列化。
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def _arr(s: pd.Series) -> list:
    return [None if pd.isna(v) else round(float(v), 6) for v in s]


def _ema(s: pd.Series, span: int) -> pd.Series:
    return s.ewm(span=span, adjust=False).mean()


def _wilder(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def compute(df: pd.DataFrame) -> dict:
    if df is None or df.empty:
        return {}
    close = pd.to_numeric(df["close"], errors="coerce").astype(float)
    high = pd.to_numeric(df["high"], errors="coerce").astype(float)
    low = pd.to_numeric(df["low"], errors="coerce").astype(float)
    vol = pd.to_numeric(df["volume"], errors="coerce").fillna(0).astype(float)
    oi = pd.to_numeric(df.get("open_interest", pd.Series(index=df.index, dtype=float)),
                       errors="coerce").astype(float)

    out: dict[str, list] = {}

    # 均线
    for n in (5, 10, 20, 60, 120):
        out[f"ma{n}"] = _arr(close.rolling(n, min_periods=n).mean())
    out["ema12"] = _arr(_ema(close, 12))
    out["ema26"] = _arr(_ema(close, 26))

    # 布林
    mid = close.rolling(20, min_periods=20).mean()
    std = close.rolling(20, min_periods=20).std(ddof=0)
    out["boll_mid"] = _arr(mid)
    out["boll_up"] = _arr(mid + 2 * std)
    out["boll_low"] = _arr(mid - 2 * std)

    # MACD
    dif = _ema(close, 12) - _ema(close, 26)
    dea = _ema(dif, 9)
    out["macd_dif"] = _arr(dif)
    out["macd_dea"] = _arr(dea)
    out["macd_hist"] = _arr((dif - dea) * 2)

    # RSI（Wilder）
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    for n in (6, 12, 24):
        up = _wilder(gain, n)
        dn = _wilder(loss, n)
        rs = up / dn.replace(0, np.nan)
        rsi = 100 - 100 / (1 + rs)
        rsi = rsi.where(dn > 0, 100.0)
        rsi = rsi.where(~((up <= 0) & (dn <= 0)), 50.0)
        out[f"rsi{n}"] = _arr(rsi)

    # KDJ
    llv = low.rolling(9, min_periods=9).min()
    hhv = high.rolling(9, min_periods=9).max()
    rsv = (close - llv) / (hhv - llv).replace(0, np.nan) * 100
    k = _wilder(rsv, 3)
    d = _wilder(k, 3)
    out["kdj_k"] = _arr(k)
    out["kdj_d"] = _arr(d)
    out["kdj_j"] = _arr(3 * k - 2 * d)

    # ATR（Wilder）
    prev = close.shift(1)
    tr = pd.concat([(high - low), (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    out["atr14"] = _arr(_wilder(tr, 14))

    # 量仓
    out["vma5"] = _arr(vol.rolling(5, min_periods=5).mean())
    out["vma10"] = _arr(vol.rolling(10, min_periods=10).mean())
    out["vol"] = _arr(vol)
    out["oi"] = _arr(oi)
    out["oi_chg"] = _arr(oi.diff())

    # OBV
    direction = np.sign(close.diff().fillna(0))
    out["obv"] = _arr((direction * vol).cumsum())

    return out

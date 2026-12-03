"""
Market data with automatic fallbacks, so one source going down doesn't stop the alerts.

  Stocks/ETFs: Alpaca (if ALPACA_API_KEY/ALPACA_SECRET_KEY are set, free IEX feed) -> Yahoo Finance
  Bitcoin:     Coinbase public API (no key needed) -> Yahoo Finance

Every function returns bars indexed by bar OPEN time in US/Eastern, columns open/high/low/close/volume.
The newest bar may still be forming; use closed_bars() before running a strategy.
"""
import logging
import os
from datetime import time as dtime

import numpy as np
import pandas as pd
import requests

log = logging.getLogger("data")
TZ = "America/New_York"
OPEN, CLOSE = dtime(9, 30), dtime(16, 0)
AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
UA = {"User-Agent": "trade-alerts/1.0"}


def tf_delta(tf: str) -> pd.Timedelta:
    return pd.Timedelta(tf.replace("m", "min"))


# ---------------------------------------------------------------- helpers
def session_only(df: pd.DataFrame) -> pd.DataFrame:
    t = df.index.time
    return df[(df.index.dayofweek < 5) & (t >= OPEN) & (t < CLOSE)]


def resample_session(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample regular-session bars into `rule` buckets anchored at 09:30 ET."""
    return df.resample(rule, origin="start_day", offset="9h30min").agg(AGG).dropna()


def to_daily(df: pd.DataFrame) -> pd.DataFrame:
    return df.resample("1D").agg(AGG).dropna()


def close_times(df: pd.DataFrame, tf: str, asset: str) -> pd.Series:
    """When each bar closes. Equity bars never close later than 16:00 that day."""
    c = df.index + tf_delta(tf)
    s = pd.Series(c, index=df.index)
    if asset == "equity":
        cap = pd.Series([pd.Timestamp.combine(d.date(), CLOSE).tz_localize(TZ) for d in df.index], index=df.index)
        s = s.where(s <= cap, cap)
    return s


def closed_bars(df: pd.DataFrame, tf: str, asset: str, now: pd.Timestamp) -> pd.DataFrame:
    if df.empty:
        return df
    return df[close_times(df, tf, asset) <= now]


def _frame(rows, cols=("t", "open", "high", "low", "close", "volume")) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=list(cols))
    df = df.set_index("t").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df.astype(float)


# ---------------------------------------------------------------- Alpaca (stocks)
def _alpaca_keys():
    k, s = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY")
    return (k, s) if k and s else None


def _alpaca_bars(symbol: str, timeframe: str, days: int) -> pd.DataFrame:
    k, s = _alpaca_keys()
    start = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"https://data.alpaca.markets/v2/stocks/{symbol}/bars"
    params = {"timeframe": timeframe, "start": start, "limit": 10000, "feed": "iex", "adjustment": "all"}
    rows, token = [], None
    for _ in range(10):
        if token:
            params["page_token"] = token
        r = requests.get(url, params=params, headers={"APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s}, timeout=15)
        r.raise_for_status()
        j = r.json()
        rows += [(b["t"], b["o"], b["h"], b["l"], b["c"], b["v"]) for b in (j.get("bars") or [])]
        token = j.get("next_page_token")
        if not token:
            break
    if not rows:
        raise RuntimeError(f"Alpaca returned no bars for {symbol}")
    df = _frame(rows)
    df.index = pd.to_datetime(df.index, utc=True).tz_convert(TZ)
    return df


# ---------------------------------------------------------------- Coinbase (bitcoin)
def _coinbase_bars(product: str, granularity: int, n: int = 300) -> pd.DataFrame:
    end = pd.Timestamp.now(tz="UTC")
    start = end - pd.Timedelta(seconds=granularity * n)
    r = requests.get(f"https://api.exchange.coinbase.com/products/{product}/candles",
                     params={"granularity": granularity, "start": start.isoformat(), "end": end.isoformat()},
                     headers=UA, timeout=15)
    r.raise_for_status()
    rows = [(c[0], c[3], c[2], c[1], c[4], c[5]) for c in r.json()]  # [time, low, high, open, close, vol]
    if not rows:
        raise RuntimeError("Coinbase returned no candles")
    df = _frame(rows)
    df.index = pd.to_datetime(df.index, unit="s", utc=True).tz_convert(TZ)
    return df


# ---------------------------------------------------------------- Yahoo (fallback)
def _yahoo(symbol: str, interval: str, period: str) -> pd.DataFrame:
    import yfinance as yf
    df = yf.download(symbol, interval=interval, period=period, progress=False, auto_adjust=False, threads=False)
    if df is None or df.empty:
        raise RuntimeError(f"Yahoo returned no data for {symbol}")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna().astype(float)
    if interval == "1d":
        df.index = pd.DatetimeIndex(df.index.date).tz_localize(TZ)
    else:
        df.index = (df.index.tz_localize("UTC") if df.index.tz is None else df.index).tz_convert(TZ)
    return df


# ---------------------------------------------------------------- public API
def fetch_bars(symbol: str, asset: str, tf: str) -> tuple[pd.DataFrame, str]:
    """Returns (bars, source_name)."""
    errors = []
    if asset == "crypto":
        gran = {"15m": 900, "1h": 3600}.get(tf)
        try:
            if tf == "4h":
                return _coinbase_bars(symbol, 3600, 300).resample("4h").agg(AGG).dropna(), "coinbase"
            return _coinbase_bars(symbol, gran, 300), "coinbase"
        except Exception as e:
            errors.append(f"coinbase: {e}")
        try:
            df = _yahoo(symbol, "1h" if tf != "15m" else "15m", "30d" if tf != "15m" else "5d")
            return (df.resample("4h").agg(AGG).dropna() if tf == "4h" else df), "yahoo"
        except Exception as e:
            errors.append(f"yahoo: {e}")
    else:
        if _alpaca_keys():
            try:
                if tf == "15m":
                    return session_only(_alpaca_bars(symbol, "15Min", 8)), "alpaca"
                if tf == "1h":
                    return resample_session(session_only(_alpaca_bars(symbol, "30Min", 40)), "1h"), "alpaca"
                return resample_session(session_only(_alpaca_bars(symbol, "30Min", 100)), "4h"), "alpaca"
            except Exception as e:
                errors.append(f"alpaca: {e}")
        try:
            if tf == "15m":
                return session_only(_yahoo(symbol, "15m", "5d")), "yahoo"
            df = session_only(_yahoo(symbol, "1h", "100d" if tf == "4h" else "30d"))
            return (resample_session(df, "4h") if tf == "4h" else df), "yahoo"
        except Exception as e:
            errors.append(f"yahoo: {e}")
    raise RuntimeError(f"All data sources failed for {symbol}: " + " | ".join(errors))


def fetch_daily(symbol: str, asset: str, days: int = 120) -> pd.DataFrame:
    errors = []
    if asset == "crypto":
        try:
            df = _coinbase_bars(symbol, 86400, min(days, 300))
            df.index = pd.DatetimeIndex(df.index.tz_convert("UTC").date).tz_localize(TZ)
            return df
        except Exception as e:
            errors.append(f"coinbase: {e}")
    elif _alpaca_keys():
        try:
            df = _alpaca_bars(symbol, "1Day", int(days * 1.5))
            df.index = pd.DatetimeIndex(df.index.date).tz_localize(TZ)
            return df
        except Exception as e:
            errors.append(f"alpaca: {e}")
    try:
        return _yahoo(symbol, "1d", f"{days}d")
    except Exception as e:
        errors.append(f"yahoo: {e}")
    raise RuntimeError(f"Daily data failed for {symbol}: " + " | ".join(errors))


# ---------------------------------------------------------------- synthetic (offline tests only)
def synthetic_universe(days: int = 120, seed: int = 7) -> dict[str, pd.DataFrame]:
    """Fake but realistic-looking bars. Results on this say NOTHING about real profitability."""
    rng = np.random.default_rng(seed)
    start = pd.Timestamp("2026-08-03", tz=TZ)

    def path(n, vol, start_px, shocks):
        r = vol * shocks
        r = r - 0.15 * pd.Series(r).rolling(4, min_periods=1).mean().shift(1).fillna(0).to_numpy()
        return start_px * np.exp(np.cumsum(r))

    def bars(idx, close, vol):
        c = pd.Series(close, index=idx)
        o = c.shift(1).fillna(c.iloc[0])
        h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, vol * 0.6, len(c))))
        lo = np.minimum(o, c) * (1 - np.abs(rng.normal(0, vol * 0.6, len(c))))
        return pd.DataFrame({"open": o, "high": h, "low": lo, "close": c,
                             "volume": rng.lognormal(10, 0.4, len(c))}, index=idx)

    sess = pd.bdate_range(start, periods=days, tz=TZ)
    idx15 = pd.DatetimeIndex([d + pd.Timedelta(hours=9, minutes=30 + 15 * k) for d in sess for k in range(26)])
    n = len(idx15)
    common = rng.standard_normal(n)
    out = {"SPY": bars(idx15, path(n, 0.0018, 680, 0.9 * common + 0.436 * rng.standard_normal(n)), 0.0018),
           "QQQ": bars(idx15, path(n, 0.0023, 610, 0.95 * common + 0.31 * rng.standard_normal(n)), 0.0023)}
    idx30 = pd.DatetimeIndex([d + pd.Timedelta(hours=9, minutes=30 + 30 * k) for d in sess for k in range(13)])
    m = len(idx30)
    tg = np.repeat(rng.normal(0.0003, 0.0006, m // 120 + 1), 120)[:m]
    to = np.repeat(rng.normal(0.0, 0.0012, m // 120 + 1), 120)[:m]
    out["GLD"] = resample_session(bars(idx30, path(m, 0.003, 380, rng.standard_normal(m) + tg / 0.003), 0.003), "4h")
    out["USO"] = resample_session(bars(idx30, path(m, 0.006, 75, rng.standard_normal(m) + to / 0.006), 0.006), "4h")
    idxb = pd.date_range(start, periods=days * 24 * 7 // 5, freq="1h", tz=TZ)
    k = len(idxb)
    tb = np.repeat(rng.normal(0, 0.002, k // 48 + 1), 48)[:k]
    out["BTC-USD"] = bars(idxb, path(k, 0.006, 92000, rng.standard_normal(k) + tb / 0.006), 0.006)
    return out

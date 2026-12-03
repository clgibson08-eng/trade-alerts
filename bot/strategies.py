"""
The three strategies. Each one:
  prepare(df)            -> df with indicator columns added
  wants_entry(df, i)     -> True if bar i (just closed) is a long entry signal
  wants_exit(df, i, pos) -> reason string if the open position should close, else None

All are LONG-ONLY (Robinhood does not allow short selling).
The 1% hard stop is NOT handled here; it lives in risk.py and is enforced
by the engine on every bar/tick regardless of what a strategy says.
"""
from datetime import time
import pandas as pd

from . import indicators as ind


class Strategy:
    name = "base"

    def __init__(self, params: dict):
        self.p = params
        self.timeframe = params["timeframe"]

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        raise NotImplementedError

    def wants_entry(self, df, i) -> bool:
        raise NotImplementedError

    def wants_exit(self, df, i, pos) -> str | None:
        raise NotImplementedError


class MeanReversion(Strategy):
    """S&P 500 / Nasdaq on 15m: buy stretched-down moves, sell the snapback to the mean."""
    name = "mean_reversion"

    def prepare(self, df):
        df = df.copy()
        df["z"] = ind.zscore(df["close"], self.p["lookback"])
        df["rsi"] = ind.rsi(df["close"], self.p["rsi_len"])
        return df

    def _session_ok(self, ts) -> bool:
        t = ts.time()
        open_t, close_t = time(9, 30), time(16, 0)
        start = (pd.Timestamp.combine(ts.date(), open_t) +
                 pd.Timedelta(minutes=self.p["no_entry_first_minutes"])).time()
        end = (pd.Timestamp.combine(ts.date(), close_t) -
               pd.Timedelta(minutes=self.p["no_entry_last_minutes"])).time()
        return start <= t <= end

    def wants_entry(self, df, i):
        r = df.iloc[i]
        # bar index = bar OPEN time; the bar closes 15 min later
        close_ts = df.index[i] + pd.Timedelta(self.timeframe.replace("m", "min"))
        if not self._session_ok(close_ts) or pd.isna(r["z"]):
            return False
        return r["z"] <= self.p["entry_z"] and r["rsi"] <= self.p["rsi_max"]

    def wants_exit(self, df, i, pos):
        r = df.iloc[i]
        close_ts = df.index[i] + pd.Timedelta(self.timeframe.replace("m", "min"))
        flatten_at = (pd.Timestamp.combine(close_ts.date(), time(16, 0)) -
                      pd.Timedelta(minutes=self.p["flatten_minutes_before_close"])).time()
        if close_ts.time() >= flatten_at:
            return "end_of_day"
        if r["z"] >= self.p["exit_z"]:
            return "mean_reached"
        if pos.bars_held >= self.p["max_bars_in_trade"]:
            return "time_stop"
        return None


class MomentumBreakout(Strategy):
    """Bitcoin on 1h: buy closes above the prior N-bar high when volatility & volume expand."""
    name = "momentum_breakout"

    def prepare(self, df):
        df = df.copy()
        df["dc_hi"], _ = ind.donchian(df, self.p["breakout_len"])
        _, df["dc_lo_exit"] = ind.donchian(df, self.p["exit_len"])
        df["atr"] = ind.atr(df, self.p["atr_len"])
        df["atr_avg"] = df["atr"].rolling(50).mean()
        df["vol_avg"] = df["volume"].rolling(20).mean()
        return df

    def wants_entry(self, df, i):
        r = df.iloc[i]
        if pd.isna(r["dc_hi"]) or pd.isna(r["atr_avg"]):
            return False
        breakout = r["close"] > r["dc_hi"]
        vol_expanding = r["atr"] >= r["atr_avg"] * self.p["atr_expansion"]
        volume_ok = (r["vol_avg"] == 0 or pd.isna(r["vol_avg"]) or
                     r["volume"] >= r["vol_avg"] * self.p["volume_mult"])
        return bool(breakout and vol_expanding and volume_ok)

    def wants_exit(self, df, i, pos):
        r = df.iloc[i]
        if not pd.isna(r["dc_lo_exit"]) and r["close"] < r["dc_lo_exit"]:
            return "channel_exit"
        return None


class TrendFollowing(Strategy):
    """Gold / Oil on 4h: ride EMA-cross trends confirmed by ADX."""
    name = "trend_following"

    def prepare(self, df):
        df = df.copy()
        df["ema_f"] = ind.ema(df["close"], self.p["fast_ema"])
        df["ema_s"] = ind.ema(df["close"], self.p["slow_ema"])
        df["adx"] = ind.adx(df, self.p["adx_len"])
        df["up"] = (df["ema_f"] > df["ema_s"]) & (df["close"] > df["ema_f"])
        return df

    def wants_entry(self, df, i):
        if i < self.p["slow_ema"]:
            return False
        r, prev = df.iloc[i], df.iloc[i - 1]
        # enter on the bar the uptrend condition turns on, with a real trend present
        return bool(r["up"] and not prev["up"] and r["adx"] >= self.p["adx_min"])

    def wants_exit(self, df, i, pos):
        r = df.iloc[i]
        if r["ema_f"] < r["ema_s"]:
            return "trend_flip"
        if r["close"] < r["ema_s"]:
            return "below_slow_ema"
        return None


STRATEGIES = {
    "mean_reversion": MeanReversion,
    "momentum_breakout": MomentumBreakout,
    "trend_following": TrendFollowing,
}


def build(name: str, params: dict) -> Strategy:
    return STRATEGIES[name](params)

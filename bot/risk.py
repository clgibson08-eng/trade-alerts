"""
Risk layer: hard 1% stop, volatility-based sizing, correlation filter, daily kill switch.
Every order the engine places goes through RiskManager.size_entry() first.
"""
from dataclasses import dataclass, field
import logging
import numpy as np
import pandas as pd

log = logging.getLogger("risk")


@dataclass
class Position:
    symbol: str
    qty: float
    entry: float
    stop: float
    opened_at: pd.Timestamp
    strategy: str
    bars_held: int = 0
    stop_order_id: str | None = None
    meta: dict = field(default_factory=dict)

    def notional(self, price):
        return self.qty * price


@dataclass
class SizeDecision:
    qty: float
    notional: float
    stop: float
    reason: str


class RiskManager:
    def __init__(self, cfg: dict):
        self.r = cfg["risk"]
        self.c = cfg["correlation"]
        self.day_start_equity = None
        self.current_day = None
        self.halted_today = False
        self.trades_today: dict[str, int] = {}

    # ---------- hard stop ----------
    def stop_price(self, entry: float) -> float:
        """1% below entry for a long. Not configurable per-trade, no exceptions."""
        return round(entry * (1 - self.r["stop_loss_pct"]), 8)

    def stop_hit(self, pos: Position, low: float) -> bool:
        return low <= pos.stop

    # ---------- daily bookkeeping ----------
    def new_bar(self, ts: pd.Timestamp, equity: float):
        d = ts.date()
        if d != self.current_day:
            self.current_day = d
            self.day_start_equity = equity
            self.halted_today = False
            self.trades_today = {}

    def check_daily_loss(self, equity: float) -> bool:
        """Returns True if the kill switch just tripped."""
        if self.halted_today or not self.day_start_equity:
            return False
        dd = 1 - equity / self.day_start_equity
        if dd >= self.r["daily_loss_limit_pct"]:
            self.halted_today = True
            log.warning("DAILY LOSS LIMIT hit (%.2f%%). Flattening and halting for the day.", dd * 100)
            return True
        return False

    # ---------- volatility ----------
    def daily_vol_pct(self, daily: pd.DataFrame, today_range_pct: float | None = None) -> float:
        """
        How volatile is this market today?
        Baseline = average true range of the last N days as % of price.
        If today's range so far is already bigger than that, use today's range instead,
        so a wild day automatically gets smaller positions.
        """
        n = self.r["vol_lookback_days"]
        d = daily.tail(n + 1)
        if len(d) < 3:
            return 0.02  # conservative default until there's history
        pc = d["close"].shift()
        tr = pd.concat([d["high"] - d["low"], (d["high"] - pc).abs(), (d["low"] - pc).abs()], axis=1).max(axis=1)
        atr_pct = float((tr / d["close"]).iloc[1:].mean())
        if self.r.get("intraday_vol_weight") and today_range_pct:
            return max(atr_pct, today_range_pct)
        return atr_pct

    # ---------- correlation ----------
    def correlation_multiplier(self, symbol: str, open_syms: list[str], corr: pd.DataFrame | None):
        others = [s for s in open_syms if s != symbol]
        if not others:
            return 1.0, []
        if corr is None or symbol not in corr.index:
            return 0.5, others  # no correlation history yet -> assume correlated, half size
        worst, cluster = 0.0, []
        for s in others:
            c = corr.loc[symbol, s] if s in corr.columns else np.nan
            if np.isnan(c):
                c = self.c["halve_above"]  # unknown -> treat as correlated
                cluster.append(s)
                worst = max(worst, c)
                continue
            if c >= self.c["halve_above"]:
                cluster.append(s)
            worst = max(worst, c)
        if worst >= self.c["block_above"]:
            return 0.0, cluster
        if worst >= self.c["halve_above"]:
            return 0.5, cluster
        return 1.0, cluster

    # ---------- sizing ----------
    def size_entry(self, *, symbol: str, price: float, equity: float, cash: float,
                   gross_exposure: float, daily: pd.DataFrame, today_range_pct: float | None,
                   corr: pd.DataFrame | None, positions: dict, prices: dict,
                   whole_shares: bool) -> SizeDecision | None:
        if self.halted_today:
            return None
        if self.trades_today.get(symbol, 0) >= self.r["max_trades_per_symbol_per_day"]:
            return None

        vol = max(self.daily_vol_pct(daily, today_range_pct), 1e-4)
        stop = self.stop_price(price)

        # 1) volatility target: calmer market -> bigger position, wilder -> smaller
        notional = equity * self.r["target_daily_vol_pct"] / vol
        # 2) loss at the 1% stop may not exceed risk_per_trade of equity
        notional = min(notional, equity * self.r["risk_per_trade_pct"] / self.r["stop_loss_pct"])
        # 3) per-position cap
        notional = min(notional, equity * self.r["max_position_pct"])

        # 4) correlation filter
        open_syms = list(positions.keys())
        mult, cluster = self.correlation_multiplier(symbol, open_syms, corr)
        if mult == 0:
            log.info("CORR BLOCK %s: too correlated with %s", symbol, cluster)
            return None
        notional *= mult
        cluster_exposure = sum(positions[s].notional(prices[s]) for s in cluster)
        cluster_room = equity * self.c["max_correlated_cluster_pct"] - cluster_exposure
        notional = min(notional, cluster_room)

        # 5) total exposure & cash (cash account, no leverage)
        notional = min(notional, equity * self.r["max_gross_exposure_pct"] - gross_exposure, cash * 0.98)
        if notional <= 0:
            return None

        qty = notional / price
        if whole_shares:
            qty = float(np.floor(qty))
        else:
            qty = float(np.floor(qty * 1e6) / 1e6)
        if qty <= 0 or qty * price < 1.0:
            return None
        reason = f"vol={vol:.2%} corr_mult={mult}"
        return SizeDecision(qty=qty, notional=qty * price, stop=stop, reason=reason)

    def record_trade(self, symbol):
        self.trades_today[symbol] = self.trades_today.get(symbol, 0) + 1


def correlation_matrix(daily_closes: pd.DataFrame, lookback: int) -> pd.DataFrame:
    # per-column so weekend gaps in equities don't wipe out Monday returns
    rets = daily_closes.apply(lambda c: c.dropna().pct_change()).tail(lookback)
    return rets.corr(min_periods=max(10, lookback // 3))

"""
Event-driven backtester that runs all five markets together on one shared account,
so the correlation filter, exposure caps and daily kill switch behave as they would live.

Fills: signal on a bar's close -> filled at the NEXT bar's open (no look-ahead).
Stops: checked on every bar's low. If a bar opens below the stop (a gap), the exit is
at that open, which is worse than -1%. That is reported, not hidden.
"""
import logging
import numpy as np
import pandas as pd

from .risk import RiskManager, Position, correlation_matrix
from .strategies import build
from .data import to_daily

log = logging.getLogger("backtest")


def _tf(tf):
    return pd.Timedelta(tf.replace("m", "min"))


def run_backtest(cfg: dict, bars: dict[str, pd.DataFrame]) -> dict:
    rm = RiskManager(cfg)
    slip = cfg["risk"]["slippage_bps"]
    cash = float(cfg["starting_paper_equity"])
    positions: dict[str, Position] = {}
    last_px: dict[str, float] = {}
    pending: dict[str, bool] = {}
    trades, curve = [], []

    inst = {v["symbol"]: v for v in cfg["instruments"].values()}
    strat, prepared, daily, day_range = {}, {}, {}, {}
    events = []
    for sym, meta in inst.items():
        if sym not in bars:
            log.warning("no bars for %s, skipping", sym)
            continue
        s = build(meta["strategy"], cfg["strategies"][meta["strategy"]])
        strat[sym] = s
        df = s.prepare(bars[sym])
        prepared[sym] = df
        daily[sym] = to_daily(bars[sym])
        dkey = df.index.date
        hi = df.groupby(dkey)["high"].cummax()
        lo = df.groupby(dkey)["low"].cummin()
        op = df.groupby(dkey)["open"].transform("first")
        day_range[sym] = ((hi - lo) / op).to_numpy()
        step = _tf(s.timeframe)
        events += [(ts + step, sym, i) for i, ts in enumerate(df.index)]
    events.sort(key=lambda e: (e[0], e[1]))

    closes_panel = pd.DataFrame({s: d["close"] for s, d in daily.items()})
    corr_cache = {"date": None, "m": None}

    def equity():
        return cash + sum(p.qty * last_px[s] for s, p in positions.items())

    def gross():
        return sum(p.qty * last_px[s] for s, p in positions.items())

    def close_pos(sym, px, ts, reason):
        nonlocal cash
        p = positions.pop(sym)
        b = slip[inst[sym]["asset"]] / 1e4
        fill = px * (1 - b)
        cash += p.qty * fill
        pnl = p.qty * (fill - p.entry)
        trades.append(dict(symbol=sym, strategy=p.strategy, entry_time=p.opened_at, exit_time=ts,
                           entry=p.entry, exit=fill, qty=p.qty, pnl=pnl,
                           pnl_pct=fill / p.entry - 1, reason=reason, bars=p.bars_held))

    for close_ts, sym, i in events:
        df = prepared[sym]
        bar = df.iloc[i]
        bar_open_ts = df.index[i]
        asset = inst[sym]["asset"]
        b = slip[asset] / 1e4

        # 1) pending entry fills at this bar's open
        if pending.pop(sym, False) and sym not in positions:
            px = bar["open"] * (1 + b)
            last_px[sym] = bar["open"]
            d = bar_open_ts.normalize()
            if corr_cache["date"] != d:
                corr_cache["m"] = correlation_matrix(closes_panel[closes_panel.index < d],
                                                     cfg["correlation"]["lookback_days"])
                corr_cache["date"] = d
            dec = rm.size_entry(
                symbol=sym, price=px, equity=equity(), cash=cash, gross_exposure=gross(),
                daily=daily[sym][daily[sym].index < d],
                today_range_pct=day_range[sym][i - 1] if i > 0 and df.index[i - 1].date() == bar_open_ts.date() else None,
                corr=corr_cache["m"], positions=positions, prices=last_px,
                whole_shares=(asset == "equity"))
            if dec:
                cash -= dec.qty * px
                positions[sym] = Position(sym, dec.qty, px, rm.stop_price(px), bar_open_ts, strat[sym].name)
                rm.record_trade(sym)

        last_px[sym] = bar["close"]
        rm.new_bar(close_ts, equity())

        # 2) hard 1% stop - checked before anything else, every bar, no exceptions
        if sym in positions:
            p = positions[sym]
            if bar["open"] <= p.stop and p.opened_at != bar_open_ts:
                close_pos(sym, bar["open"], close_ts, "stop_gap")      # gapped through the stop
            elif rm.stop_hit(p, bar["low"]):
                close_pos(sym, p.stop, close_ts, "stop_1pct")

        # 3) strategy exit
        if sym in positions:
            p = positions[sym]
            p.bars_held += 1
            reason = strat[sym].wants_exit(df, i, p)
            if reason:
                close_pos(sym, bar["close"], close_ts, reason)

        # 4) daily kill switch
        if rm.check_daily_loss(equity()):
            for s in list(positions):
                close_pos(s, last_px[s], close_ts, "daily_loss_limit")

        # 5) new entry signal -> fill next bar
        if sym not in positions and not rm.halted_today and strat[sym].wants_entry(df, i):
            if i + 1 < len(df):
                pending[sym] = True

        curve.append((close_ts, equity()))

    for s in list(positions):
        close_pos(s, last_px[s], events[-1][0], "end_of_test")

    return summarize(pd.DataFrame(trades), pd.Series(dict(curve)).sort_index(),
                     cfg["starting_paper_equity"], cfg["risk"]["stop_loss_pct"])


def summarize(trades: pd.DataFrame, curve: pd.Series, start_eq: float, stop_pct: float) -> dict:
    out = {"trades": trades, "equity_curve": curve}
    if trades.empty:
        out["stats"] = {"trades": 0}
        return out
    curve = curve[~curve.index.duplicated(keep="last")]
    dd = (curve / curve.cummax() - 1).min()
    stops = trades[trades.reason.str.startswith("stop")]
    stats = {
        "start_equity": start_eq,
        "end_equity": round(curve.iloc[-1], 2),
        "total_return_pct": round((curve.iloc[-1] / start_eq - 1) * 100, 2),
        "max_drawdown_pct": round(dd * 100, 2),
        "trades": len(trades),
        "win_rate_pct": round((trades.pnl > 0).mean() * 100, 1),
        "avg_win": round(trades.loc[trades.pnl > 0, "pnl"].mean() or 0, 2),
        "avg_loss": round(trades.loc[trades.pnl <= 0, "pnl"].mean() or 0, 2),
        "profit_factor": round(trades.loc[trades.pnl > 0, "pnl"].sum() /
                               max(1e-9, -trades.loc[trades.pnl < 0, "pnl"].sum()), 2),
        "stop_exits": len(stops),
        "gap_stop_exits": int((trades.reason == "stop_gap").sum()),
        "worst_trade_pct": round(trades.pnl_pct.min() * 100, 3),
    }
    by_sym = trades.groupby("symbol").agg(trades=("pnl", "size"), pnl=("pnl", "sum"),
                                          win_rate=("pnl", lambda x: (x > 0).mean()))
    out["stats"], out["by_symbol"] = stats, by_sym.round(3)
    out["exit_reasons"] = trades.reason.value_counts()
    return out

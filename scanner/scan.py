"""
One scan. GitHub Actions runs this every ~5 minutes.

  python -m scanner.scan --state-dir out            # normal run
  python -m scanner.scan --state-dir out --dry-run  # print emails instead of sending

What one run does:
  1. Loads state.json (open trade ideas, last candles processed, what's been sent).
  2. For each market whose candle just closed, runs its strategy on CLOSED candles only.
  3. Checks every open idea against its 1% stop using every candle since entry.
  4. Sends BUY / SELL / STOP emails, plus morning and evening summaries.
  5. Refreshes the X trader feed (if enabled, at most hourly).
  6. Writes state.json and data.json (what the phone dashboard reads).

The "model portfolio" is the app taking every idea it suggests, on a pretend $10,000 account.
It's what the correlation filter and daily loss limit act on, and it gives the strategy
a live track record on the dashboard. Your real trades go in the dashboard's journal.
"""
import argparse
import json
import logging
import os
import sys
import uuid
from datetime import time as dtime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from bot import data as D
from bot.risk import RiskManager, Position, correlation_matrix
from bot.strategies import build

from . import news, notify, xfeed

log = logging.getLogger("scan")
TZ = D.TZ
MODEL_START = 10_000.0
STRAT_LABEL = {"mean_reversion": "Mean reversion", "momentum_breakout": "Momentum breakout",
               "trend_following": "Trend following"}
TF_LABEL = {"15m": "15-min", "1h": "1-hour", "4h": "4-hour"}
EXIT_TEXT = {
    "mean_reached": "price snapped back to its average, target hit",
    "time_stop": "no snapback within 4 hours, so the idea is stale",
    "end_of_day": "the market closes soon; this is a day trade",
    "channel_exit": "price closed below its 10-hour low, so the breakout failed",
    "trend_flip": "the fast EMA crossed below the slow EMA, so the trend is over",
    "below_slow_ema": "price closed below the 50 EMA, so the trend is weakening",
    "stop_1pct": "the 1% stop was hit",
    "stop_gap": "price gapped through the 1% stop",
    "daily_loss_limit": "the daily loss limit was hit",
}


# ======================================================================== helpers
def money(x: float) -> str:
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "-"
    return f"${x:,.2f}"


def pct(x: float, signed=False) -> str:
    return f"{x * 100:+.2f}%" if signed else f"{x * 100:.1f}%"


def dashboard_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return os.environ.get("DASHBOARD_URL", "")


def account_size() -> float | None:
    try:
        v = float(os.environ.get("ACCOUNT_SIZE", "").replace(",", "").replace("$", ""))
        return v if v > 0 else None
    except ValueError:
        return None


def equity_open(now) -> bool:
    return now.weekday() < 5 and dtime(9, 30) <= now.time() < dtime(16, 0)


def _f(x):
    """JSON-safe float."""
    try:
        x = float(x)
        return None if np.isnan(x) or np.isinf(x) else round(x, 6)
    except (TypeError, ValueError):
        return None


# ======================================================================== scanner
class Scanner:
    def __init__(self, cfg, state, now, fetch_bars=D.fetch_bars, fetch_daily=D.fetch_daily, dry_run=False):
        self.cfg, self.st, self.now = cfg, state, now
        self.fetch_bars, self.fetch_daily, self.dry = fetch_bars, fetch_daily, dry_run
        self.inst = {v["symbol"]: v for v in cfg["instruments"].values()}
        self.strat = {s: build(m["strategy"], cfg["strategies"][m["strategy"]]) for s, m in self.inst.items()}
        self.rm = RiskManager(cfg)
        self.new_alerts: list[dict] = []
        self._daily: dict | None = None
        self._init_state()

    # -------------------------------------------------- state
    def _init_state(self):
        st = self.st
        st.setdefault("model", {"cash": MODEL_START, "positions": {}, "closed": [], "day": None,
                                "day_start_equity": MODEL_START, "halted": False, "trades_today": {}})
        for k in ("last_bar", "last_fetch", "markets", "fails"):
            st.setdefault(k, {})
        st.setdefault("alerts", [])
        st.setdefault("sent", {})
        st.setdefault("daily_info", {})
        st.setdefault("errors", [])
        m = st["model"]
        self.positions = {s: Position(**{**p, "opened_at": pd.Timestamp(p["opened_at"])})
                          for s, p in m["positions"].items()}
        rm = self.rm
        rm.current_day = pd.Timestamp(m["day"]).date() if m.get("day") else None
        rm.day_start_equity = m.get("day_start_equity", MODEL_START)
        rm.halted_today = m.get("halted", False)
        rm.trades_today = m.get("trades_today", {})

    def _save_model(self):
        m = self.st["model"]
        m["positions"] = {s: {**p.__dict__, "opened_at": str(p.opened_at)} for s, p in self.positions.items()}
        m["day"] = str(self.rm.current_day) if self.rm.current_day else None
        m["day_start_equity"] = self.rm.day_start_equity
        m["halted"] = self.rm.halted_today
        m["trades_today"] = self.rm.trades_today

    def price(self, sym):
        return self.st["markets"].get(sym, {}).get("price")

    def model_equity(self):
        m = self.st["model"]
        return m["cash"] + sum(p.qty * (self.price(s) or p.entry) for s, p in self.positions.items())

    def error(self, msg):
        log.warning(msg)
        self.st["errors"] = ([{"time": str(self.now), "msg": msg}] + self.st["errors"])[:30]

    # -------------------------------------------------- daily vol + correlation (once a day)
    def daily_info(self, force=False):
        if self._daily is not None:
            return self._daily
        frames = {}
        for s, m in self.inst.items():
            try:
                d = self.fetch_daily(s, m["asset"])
                frames[s] = d[d.index.date < self.now.date()]  # completed days only
            except Exception as e:
                self.error(f"daily data {s}: {e}")
        closes = pd.DataFrame({s: d["close"] for s, d in frames.items()})
        corr = correlation_matrix(closes, self.cfg["correlation"]["lookback_days"]) if len(frames) > 1 else None
        vol = {s: self.rm.daily_vol_pct(d) for s, d in frames.items()}
        self._daily = {"frames": frames, "corr": corr, "vol": vol}
        r = self.cfg["risk"]
        self.st["daily_info"] = {
            "date": str(self.now.date()),
            "vol": {s: _f(v) for s, v in vol.items()},
            # typical idea size as % of account on a normal day (before correlation adjustments)
            "size": {s: _f(min(r["target_daily_vol_pct"] / max(v, 1e-4),
                               r["risk_per_trade_pct"] / r["stop_loss_pct"], r["max_position_pct"]))
                     for s, v in vol.items()},
            "corr": ({a: {b: _f(corr.loc[a, b]) for b in corr.columns} for a in corr.index}
                     if corr is not None else {}),
        }
        return self._daily

    # -------------------------------------------------- per market
    def should_fetch(self, sym, meta, tf):
        now = self.now
        if meta["asset"] == "equity":
            if not (now.weekday() < 5 and dtime(9, 30) <= now.time() <= dtime(16, 20)):
                return False
        if sym in self.positions:
            return True
        lf = self.st["last_fetch"].get(sym)
        if not lf:
            return True
        gap = min(D.tf_delta(tf), pd.Timedelta(minutes=30))
        if now - pd.Timestamp(lf) >= gap:
            return True
        lb = self.st["last_bar"].get(sym)
        return bool(lb and now >= pd.Timestamp(lb) + 2 * D.tf_delta(tf))

    def scan_market(self, sym):
        meta, s = self.inst[sym], self.strat[sym]
        tf, asset = s.timeframe, meta["asset"]
        if not self.should_fetch(sym, meta, tf):
            return
        try:
            raw, source = self.fetch_bars(sym, asset, tf)
            self.st["fails"][sym] = 0
        except Exception as e:
            self.st["fails"][sym] = self.st["fails"].get(sym, 0) + 1
            self.error(f"{sym}: {e}")
            if self.st["fails"][sym] == 6:
                self.alert("RISK", sym, None, f"Can't get {meta['name']} prices",
                           f"The scanner has failed to get {sym} data 6 times in a row. "
                           f"Alerts for {meta['name']} are paused until data comes back. Last error: {e}")
            return
        self.st["last_fetch"][sym] = str(self.now)
        raw = raw[raw.index <= self.now]
        closed = D.closed_bars(raw, tf, asset, self.now)
        if raw.empty or len(closed) < 30:
            self.error(f"{sym}: not enough bars ({len(closed)})")
            return
        price = float(raw["close"].iloc[-1])
        df = s.prepare(closed)
        i = len(df) - 1
        last_open = df.index[-1]
        prev = self.st["last_bar"].get(sym)
        n_new = len(df) if not prev else int((df.index > pd.Timestamp(prev)).sum())
        self.st["last_bar"][sym] = str(last_open)
        closes = D.close_times(df, tf, asset)
        last_close_time = closes.iloc[-1]
        self.snapshot(sym, raw, df, price, source)

        # ---- open idea: stop first, always
        if sym in self.positions:
            p = self.positions[sym]
            after = raw[raw.index >= p.opened_at]
            for ts, b in after.iterrows():
                if b["open"] <= p.stop:
                    return self.close_idea(sym, float(b["open"]), "stop_gap")
                if b["low"] <= p.stop:
                    return self.close_idea(sym, p.stop, "stop_1pct")
            if n_new > 0:
                p.bars_held += n_new
                reason = s.wants_exit(df, i, p)
                if reason:
                    return self.close_idea(sym, price, reason)
            if meta["strategy"] == "mean_reversion":
                fl = s.p["flatten_minutes_before_close"]
                cutoff = (pd.Timestamp.combine(self.now.date(), dtime(16, 0)) - pd.Timedelta(minutes=fl)).time()
                if self.now.time() >= cutoff or p.opened_at.date() < self.now.date():
                    return self.close_idea(sym, price, "end_of_day")
            return

        # ---- no idea open: look for an entry on the newest closed candle only
        if n_new == 0 or self.rm.halted_today:
            return
        if self.now - last_close_time > D.tf_delta(tf) + pd.Timedelta(minutes=5):
            log.info("%s: signal check skipped, newest candle is stale (closed %s)", sym, last_close_time)
            return
        if s.wants_entry(df, i):
            self.open_idea(sym, df, raw, float(df["close"].iloc[-1]), last_close_time)

    # -------------------------------------------------- dashboard snapshot per market
    def snapshot(self, sym, raw, df, price, source):
        meta, s = self.inst[sym], self.strat[sym]
        r = df.iloc[-1]
        today = raw[raw.index.date == raw.index[-1].date()]
        day_open = float(today["open"].iloc[0]) if len(today) else price
        prev_close = raw[raw.index.date < raw.index[-1].date()]["close"]
        ref = float(prev_close.iloc[-1]) if len(prev_close) else day_open
        info, status, closeness = {}, "", 0.0
        if meta["strategy"] == "mean_reversion":
            mean = closed_mean = df["close"].rolling(s.p["lookback"]).mean().iloc[-1]
            sd = df["close"].rolling(s.p["lookback"]).std().iloc[-1]
            buy_below = mean + s.p["entry_z"] * sd
            info = {"z": _f(r["z"]), "rsi": _f(r["rsi"]), "mean": _f(closed_mean), "buy_below": _f(buy_below)}
            z = r["z"] if not np.isnan(r["z"]) else 0
            closeness = float(np.clip(-z / abs(s.p["entry_z"]), 0, 1))
            status = (f"Buy zone below {money(buy_below)} (z {z:+.2f}, needs {s.p['entry_z']:+.1f}; "
                      f"RSI {r['rsi']:.0f}, needs ≤{s.p['rsi_max']})")
        elif meta["strategy"] == "momentum_breakout":
            lvl = r["dc_hi"]
            dist = (lvl / price - 1) if lvl and price else np.nan
            info = {"breakout_level": _f(lvl), "distance": _f(dist), "exit_level": _f(r["dc_lo_exit"]),
                    "atr_expanding": bool(r["atr"] >= r["atr_avg"] * s.p["atr_expansion"]) if not np.isnan(r["atr_avg"]) else None}
            closeness = float(np.clip(1 - max(dist, 0) / 0.03, 0, 1)) if not np.isnan(dist) else 0
            status = (f"Breakout above {money(lvl)} ({pct(max(dist, 0))} away); "
                      f"volatility {'expanding ✓' if info['atr_expanding'] else 'not expanding yet'}")
        else:
            up = bool(r["up"])
            info = {"ema_fast": _f(r["ema_f"]), "ema_slow": _f(r["ema_s"]), "adx": _f(r["adx"]), "uptrend": up}
            gap = r["ema_f"] / r["ema_s"] - 1
            closeness = 1.0 if up else float(np.clip(1 + gap / 0.02, 0, 1))
            status = (f"{'Uptrend' if up else 'No uptrend'}: 20 EMA {money(r['ema_f'])} vs 50 EMA {money(r['ema_s'])}, "
                      f"ADX {r['adx']:.0f} ({'trend' if r['adx'] >= s.p['adx_min'] else 'weak'}, needs ≥{s.p['adx_min']})")
        tail = raw.tail(120)
        self.st["markets"][sym] = {
            "symbol": sym, "name": meta["name"], "asset": meta["asset"], "strategy": meta["strategy"],
            "strategy_label": STRAT_LABEL[meta["strategy"]], "timeframe": s.timeframe,
            "price": _f(price), "change": _f(price / ref - 1), "updated": str(self.now), "source": source,
            "status": status, "closeness": round(closeness, 3), "info": info,
            "chart": {"t": [str(t) for t in tail.index], "c": [_f(x) for x in tail["close"]]},
        }

    # -------------------------------------------------- ideas
    def open_idea(self, sym, df, raw, px, signal_close):
        meta, s = self.inst[sym], self.strat[sym]
        di = self.daily_info()
        if sym not in di["frames"]:
            self.error(f"{sym}: no daily data, can't size the idea")
            return
        today = raw[raw.index.date == self.now.date()]
        rng = float((today["high"].max() - today["low"].min()) / today["open"].iloc[0]) if len(today) else None
        prices = {k: (self.price(k) or p.entry) for k, p in self.positions.items()}
        prices[sym] = px
        eq = self.model_equity()
        gross = sum(p.qty * prices[k] for k, p in self.positions.items())
        slip = self.cfg["risk"]["slippage_bps"][meta["asset"]] / 1e4
        dec = self.rm.size_entry(symbol=sym, price=px * (1 + slip), equity=eq, cash=self.st["model"]["cash"],
                                 gross_exposure=gross, daily=di["frames"][sym], today_range_pct=rng,
                                 corr=di["corr"], positions=self.positions, prices=prices, whole_shares=False)
        corr_note = self._corr_note(sym, di["corr"])
        if not dec:
            self.alert("SKIP", sym, px, f"{sym} signal skipped",
                       f"{meta['name']} gave a buy signal, but no new idea was opened: "
                       f"{corr_note or 'the risk limits (exposure, daily trade count or loss limit) are full.'}",
                       email=False)
            return
        fill = px * (1 + slip)
        self.st["model"]["cash"] -= dec.qty * fill
        stop = self.rm.stop_price(px)
        self.positions[sym] = Position(sym, dec.qty, fill, stop, signal_close, s.name)
        self.rm.record_trade(sym)
        vol = self.rm.daily_vol_pct(di["frames"][sym], rng)
        size_pct = dec.notional / eq
        r = self.cfg["risk"]
        vol_limited = r["target_daily_vol_pct"] / max(vol, 1e-4) < min(r["risk_per_trade_pct"] / r["stop_loss_pct"],
                                                                       r["max_position_pct"])
        self.alert("BUY", sym, px, None, None, stop=stop, size_pct=size_pct, vol=vol, vol_limited=vol_limited,
                   why=self._why(sym, df), corr_note=corr_note,
                   target=_f(df["close"].rolling(s.p["lookback"]).mean().iloc[-1]) if s.name == "mean_reversion" else None)

    def close_idea(self, sym, px, reason):
        p = self.positions.pop(sym)
        meta = self.inst[sym]
        slip = self.cfg["risk"]["slippage_bps"][meta["asset"]] / 1e4
        fill = px * (1 - slip)
        self.st["model"]["cash"] += p.qty * fill
        ret = fill / p.entry - 1
        self.st["model"]["closed"] = ([{
            "symbol": sym, "strategy": p.strategy, "opened": str(p.opened_at), "closed": str(self.now),
            "entry": _f(p.entry), "exit": _f(fill), "ret": _f(ret), "pnl": _f(p.qty * (fill - p.entry)),
            "reason": reason}] + self.st["model"]["closed"])[:500]
        kind = "STOP" if reason.startswith("stop") else "SELL"
        self.alert(kind, sym, px, None, None, entry=p.entry, ret=ret, reason=reason)

    def _corr_note(self, sym, corr):
        if not self.positions or corr is None or sym not in corr.index:
            return ""
        parts = []
        for o in self.positions:
            if o != sym and o in corr.columns and not np.isnan(corr.loc[sym, o]):
                c = corr.loc[sym, o]
                b = self.cfg["correlation"]
                if c >= b["block_above"]:
                    parts.append(f"{o} idea is open and {c:.2f} correlated, too similar, so it's blocked")
                elif c >= b["halve_above"]:
                    parts.append(f"{o} idea is open and {c:.2f} correlated, so the size is cut in half")
        return "; ".join(parts)

    def _why(self, sym, df):
        meta, s, r = self.inst[sym], self.strat[sym], df.iloc[-1]
        n = meta["name"]
        if s.name == "mean_reversion":
            hrs = s.p["lookback"] * 15 / 60
            return (f"{n} dropped {abs(r['z']):.1f} standard deviations below its {hrs:g}-hour average, and RSI(2) is "
                    f"{r['rsi']:.0f}, so it's deeply stretched. Moves like this usually snap back toward the average.")
        if s.name == "momentum_breakout":
            return (f"{n} closed at {money(r['close'])}, above its {s.p['breakout_len']}-hour high of {money(r['dc_hi'])}, "
                    f"with volatility and volume expanding. Breakouts like this often keep running.")
        return (f"On the 4-hour chart, {n}'s 20 EMA ({money(r['ema_f'])}) just moved above its 50 EMA "
                f"({money(r['ema_s'])}) with price above both, and ADX is {r['adx']:.0f}, so a real trend is forming.")

    # -------------------------------------------------- alerts
    def alert(self, kind, sym, px, subject, text, email=True, **kw):
        meta = self.inst.get(sym, {})
        a = {"id": uuid.uuid4().hex[:10], "time": str(self.now), "type": kind, "symbol": sym,
             "name": meta.get("name"), "price": _f(px), "strategy": meta.get("strategy"),
             "timeframe": self.strat[sym].timeframe if sym in self.strat else None}
        a.update({k: (_f(v) if isinstance(v, (float, np.floating)) else v) for k, v in kw.items()})
        if kind in ("BUY", "SELL", "STOP"):
            subject, text, sms = self._compose(a)
        else:
            sms = subject
        a["title"], a["text"] = subject, text
        self.st["alerts"] = ([a] + self.st["alerts"])[:300]
        self.new_alerts.append(a)
        if email:
            notify.send(subject, text, kind=kind, sms_text=sms, dry_run=self.dry)
        return a

    def _compose(self, a):
        sym, px, acct = a["symbol"], a["price"], account_size()
        meta, s = self.inst[sym], self.strat[sym]
        head = f"{meta['name']} ({sym}) · {STRAT_LABEL[meta['strategy']]} · {TF_LABEL[s.timeframe]} chart"
        url = dashboard_url()
        if a["type"] == "BUY":
            stop, sp = a["stop"], a["size_pct"]
            subj = f"🟢 BUY {sym} ~{money(px)} | stop {money(stop)}"
            lines = [head, "", f"Why: {a['why']}", "", "Plan",
                     f"• Buy near {money(px)}",
                     f"• Stop: {money(stop)}. That's 1% below this price; if your fill is different, "
                     f"set the stop 1% below YOUR fill. Place it as a stop order right away.",
                     ]
            if a.get("target"):
                lines.append(f"• Target: back to the average, about {money(a['target'])}. A SELL alert will follow.")
            else:
                lines.append("• Exit: a SELL alert will tell you when the setup breaks.")
            if meta["strategy"] == "mean_reversion":
                lines.append("• Day trade: close by 3:45 PM ET even if no sell alert arrives.")
            lines.append("")
            if acct:
                dollars = acct * sp
                lines.append(f"Size for your ${acct:,.0f} account: {money(dollars)} "
                             f"({dollars / px:.{5 if meta['asset'] == 'crypto' else 3}f} {'BTC' if meta['asset'] == 'crypto' else 'shares'}) = {pct(sp)} of the account.")
                lines.append(f"If the stop hits, you lose about {money(dollars * 0.01)} ({pct(sp * 0.01)} of the account).")
                if meta["asset"] == "equity" and dollars < px:
                    lines.append("Note: that's less than 1 share. Use fractional shares, or skip this one.")
            else:
                lines.append(f"Size: {pct(sp)} of your account. (Add the ACCOUNT_SIZE secret to see dollars and shares.)")
            lines.append(f"Volatility: {meta['name']} is moving about {pct(a['vol'])} a day, so the size is "
                         + ("cut down to match." if a.get("vol_limited") else "the normal maximum (calm enough)."))
            if a.get("corr_note"):
                lines.append(f"Correlation: {a['corr_note']}.")
            sms = f"BUY {sym} ~{px:,.2f} stop {stop:,.2f} size {pct(sp)}"
        else:
            ret, entry = a["ret"], a["entry"]
            if a["type"] == "STOP":
                subj = f"🔴 STOP HIT {sym} {money(px)} ({pct(ret, True)})"
                lines = [head, "", f"The 1% stop on the {sym} idea from {money(entry)} was hit."]
                if a["reason"] == "stop_gap":
                    lines.append("Price gapped below the stop, so the fill was worse than -1%.")
                lines.append("If your stop order was resting at the broker, you're already out. If not, sell now.")
            else:
                subj = f"🔵 SELL {sym} ~{money(px)} ({pct(ret, True)})"
                lines = [head, "", f"Sell: {EXIT_TEXT.get(a['reason'], a['reason'])}.",
                         f"Idea entry {money(entry)} → now {money(px)} = {pct(ret, True)} (after estimated costs).",
                         "Cancel your stop order after you sell, so it can't fire later."]
            sms = f"{a['type']} {sym} ~{px:,.2f} ({pct(ret, True)})"
        if url:
            lines += ["", f"Dashboard: {url}"]
        return subj, "\n".join(lines), sms

    # -------------------------------------------------- risk: daily loss limit
    def risk_checks(self):
        eq = self.model_equity()
        self.rm.new_bar(self.now, eq)
        if self.rm.check_daily_loss(eq):
            for sym in list(self.positions):
                self.close_idea(sym, self.price(sym) or self.positions[sym].entry, "daily_loss_limit")
            self.alert("RISK", "", None, "⚠️ Daily loss limit hit: no new ideas today",
                       "The model portfolio is down 3% today. All open ideas are closed (sell alerts above), "
                       "and no new buy ideas will be sent until tomorrow.")

    # -------------------------------------------------- summaries
    def summaries(self):
        a, now, sent = self.cfg["alerts"], self.now, self.st["sent"]
        today = str(now.date())
        hm = lambda s: dtime(*map(int, s.split(":")))
        weekday = now.weekday() < 5
        if (sent.get("morning") != today and hm(a["morning_summary"]) <= now.time() < dtime(11, 0)
                and (weekday or a.get("weekend_bitcoin_summary"))):
            sent["morning"] = today
            subj, text = self.morning_text(crypto_only=not weekday)
            self.alert("SUMMARY", "", None, subj, text, email=True)
        if (weekday and sent.get("evening") != today and hm(a["evening_summary"]) <= now.time() < dtime(20, 0)):
            sent["evening"] = today
            subj, text = self.evening_text()
            self.alert("SUMMARY", "", None, subj, text, email=True)

    def morning_text(self, crypto_only=False):
        di = self.daily_info()
        info = self.st["daily_info"]
        lines = [f"{'Weekend Bitcoin check' if crypto_only else 'Good morning'}. Here's the setup for "
                 f"{self.now:%A, %b %-d}.", ""]
        lines.append("OPEN IDEAS")
        if self.positions:
            for s, p in self.positions.items():
                px = self.price(s) or p.entry
                lines.append(f"• {s}: in from {money(p.entry)}, now {money(px)} ({pct(px / p.entry - 1, True)}), "
                             f"stop {money(p.stop)}")
        else:
            lines.append("• None")
        lines += ["", "MARKETS (how volatile · normal idea size · current read)"]
        for s, m in self.inst.items():
            if crypto_only and m["asset"] != "crypto":
                continue
            mk = self.st["markets"].get(s, {})
            v, z = info.get("vol", {}).get(s), info.get("size", {}).get(s)
            lines.append(f"• {m['name']} ({s}): moves {pct(v) if v else '-'}/day · size ~{pct(z) if z else '-'} · "
                         f"{mk.get('status', 'waiting for data')}")
        c = info.get("corr", {})
        pairs = []
        syms = list(c)
        for i, x in enumerate(syms):
            for y in syms[i + 1:]:
                v = c.get(x, {}).get(y)
                if v is not None and v >= self.cfg["correlation"]["halve_above"]:
                    pairs.append(f"{x}/{y} {v:.2f}")
        if pairs:
            lines += ["", "MOVING TOGETHER (only one gets full size): " + ", ".join(pairs)]
        posts = [p for p in self.st.get("x", {}).get("posts", [])
                 if p.get("time") and pd.Timestamp(p["time"]) > self.now - pd.Timedelta(hours=18)]
        if posts:
            lines += ["", f"TRADER FEED: {len(posts)} new posts since yesterday evening"]
            for p in posts[:5]:
                t = p["text"].replace("\n", " ")
                lines.append(f"• @{p['user']}: {t[:140]}{'…' if len(t) > 140 else ''}")
        picks = [i for i in self.st.get("news", {}).get("items", [])
                 if i.get("time") and pd.Timestamp(i["time"]) > self.now - pd.Timedelta(hours=36)]
        if picks:
            lines += ["", "KALSHI PICKS (Action Network)"]
            lines += [f"• {'🎯 ' if i.get('pinned') else ''}{i['title']}\n  {i['url']}" for i in picks[:4]]
        if dashboard_url():
            lines += ["", f"Dashboard: {dashboard_url()}"]
        return (f"☀️ {'Bitcoin weekend' if crypto_only else 'Morning'} summary: "
                f"{len(self.positions)} open idea{'s' if len(self.positions) != 1 else ''}"), "\n".join(lines)

    def evening_text(self):
        today = self.now.date()
        todays = [a for a in self.st["alerts"] if a["type"] in ("BUY", "SELL", "STOP")
                  and pd.Timestamp(a["time"]).date() == today]
        closed = [c for c in self.st["model"]["closed"] if pd.Timestamp(c["closed"]).date() == today]
        eq = self.model_equity()
        day = eq / (self.rm.day_start_equity or eq) - 1
        lines = ["End of day recap.", "", "TODAY'S ALERTS"]
        lines += [f"• {pd.Timestamp(a['time']):%-I:%M %p} {a['title']}" for a in reversed(todays)] or ["• None"]
        if closed:
            wins = sum(1 for c in closed if c["ret"] > 0)
            lines += ["", f"CLOSED IDEAS: {len(closed)} ({wins} winners)"]
            lines += [f"• {c['symbol']}: {pct(c['ret'], True)} ({EXIT_TEXT.get(c['reason'], c['reason'])})" for c in closed]
        lines += ["", "STILL OPEN"]
        lines += [f"• {s}: from {money(p.entry)}, now {money(self.price(s) or p.entry)}, stop {money(p.stop)}"
                  for s, p in self.positions.items()] or ["• None"]
        allc = self.st["model"]["closed"]
        lines += ["", f"MODEL PORTFOLIO (takes every idea, pretend $10k): today {pct(day, True)}, "
                      f"all-time {pct(eq / MODEL_START - 1, True)} over {len(allc)} closed ideas."]
        lines.append("Log your real trades in the dashboard journal to track your own results.")
        if dashboard_url():
            lines += ["", f"Dashboard: {dashboard_url()}"]
        return f"🌙 Day recap: {len(todays)} alert{'s' if len(todays) != 1 else ''}, model {pct(day, True)}", "\n".join(lines)

    # -------------------------------------------------- run
    def run(self):
        self.risk_checks()
        for sym in self.inst:
            try:
                self.scan_market(sym)
            except Exception as e:
                log.exception("scan %s failed", sym)
                self.error(f"{sym}: {type(e).__name__}: {e}")
        self.risk_checks()
        for it in news.refresh(self.cfg, self.st, self.now):
            if it.get("email"):
                self.alert("PICK", "", None, f"🎯 {it['feed']}: {it['title']}",
                           f"{it['feed']} from {it.get('source') or 'Action Network'}:\n\n{it['title']}\n\n"
                           f"Read it: {it['url']}\n\nThis is their pick, not one of this app's signals."
                           + (f"\n\nDashboard: {dashboard_url()}" if dashboard_url() else ""))
        new_posts = xfeed.refresh(self.cfg, self.st, self.now)
        if new_posts:
            log.info("X feed: %d new posts", len(new_posts))
        self.summaries()
        self._save_model()
        self.st["last_run"] = str(self.now)
        return self.st

    # -------------------------------------------------- dashboard file
    def dashboard_data(self):
        eq = self.model_equity()
        closed = self.st["model"]["closed"]
        rets = [c["ret"] for c in closed if c["ret"] is not None]
        xs = self.st.get("x", {})
        return {
            "generated": str(self.now), "stale_after_minutes": self.cfg["alerts"]["stale_after_minutes"],
            "stop_loss_pct": self.cfg["risk"]["stop_loss_pct"],
            "markets": [self.st["markets"].get(s, {"symbol": s, "name": m["name"], "strategy": m["strategy"],
                                                   "strategy_label": STRAT_LABEL[m["strategy"]],
                                                   "timeframe": self.strat[s].timeframe, "status": "Waiting for first scan"})
                        for s, m in self.inst.items()],
            "ideas": [{"symbol": s, "entry": _f(p.entry), "stop": _f(p.stop), "opened": str(p.opened_at),
                       "price": _f(self.price(s)), "strategy": p.strategy,
                       "size_pct": _f(p.qty * p.entry / MODEL_START)} for s, p in self.positions.items()],
            "model": {"equity": _f(eq), "start": MODEL_START, "today": _f(eq / (self.rm.day_start_equity or eq) - 1),
                      "trades": len(rets), "win_rate": _f(np.mean([r > 0 for r in rets])) if rets else None,
                      "avg_ret": _f(np.mean(rets)) if rets else None, "halted": self.rm.halted_today,
                      "closed": closed[:100]},
            "daily": self.st.get("daily_info", {}),
            "alerts": [a for a in self.st["alerts"] if a["type"] != "SUMMARY"][:100],
            "picks_alerts": [a for a in self.st["alerts"] if a["type"] == "PICK"][:20],
            "summaries": [a for a in self.st["alerts"] if a["type"] == "SUMMARY"][:10],
            "feed": {"enabled": xfeed.enabled(), "accounts": self.cfg.get("x_feed", {}).get("accounts", []),
                     "posts": xs.get("posts", [])[:100], "error": xs.get("error"),
                     "read_today": xs.get("read_today", 0),
                     "cap": self.cfg.get("x_feed", {}).get("max_posts_per_day")},
            "news": {"items": self.st.get("news", {}).get("items", [])[:60],
                     "error": self.st.get("news", {}).get("error"),
                     "sources": [s["name"] for s in self.cfg.get("news", {}).get("sources", [])]},
            "social_links": self.cfg.get("social_links", []),
            "errors": self.st["errors"][:10],
            "email_on": notify.enabled(),
        }


# ======================================================================== CLI
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--state-dir", default="out")
    ap.add_argument("--dry-run", action="store_true", help="print emails instead of sending")
    ap.add_argument("--now", help="pretend it's this time (ET), for testing")
    ap.add_argument("--test-email", action="store_true", help="send one test email and stop")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)

    if args.test_email:
        if not notify.enabled():
            sys.exit("Email secrets are missing: need GMAIL_ADDRESS, GMAIL_APP_PASSWORD and ALERT_TO.")
        ok = notify.send("✅ Trade Alerts test email",
                         "Your email alerts are set up correctly.\n\nYou'll get BUY / SELL / STOP alerts, "
                         "a 9:00 AM summary and a 4:15 PM recap here."
                         + (f"\n\nDashboard: {dashboard_url()}" if dashboard_url() else ""),
                         kind="SUMMARY", sms_text="Trade Alerts test: texts work too.")
        if not ok:
            sys.exit("Test email FAILED. Check the error above (usually a wrong app password or Gmail address).")
        print("Test email sent.")
        return

    cfg = yaml.safe_load(open(args.config))
    out = Path(args.state_dir)
    out.mkdir(parents=True, exist_ok=True)
    sp = out / "state.json"
    state = json.loads(sp.read_text()) if sp.exists() else {}
    now = pd.Timestamp(args.now, tz=TZ) if args.now else pd.Timestamp.now(tz=TZ)

    sc = Scanner(cfg, state, now, dry_run=args.dry_run)
    sc.run()
    sp.write_text(json.dumps(sc.st, indent=1, default=str))
    (out / "data.json").write_text(json.dumps(sc.dashboard_data(), default=str))
    log.info("done: %d new alerts, model equity %s", len(sc.new_alerts), money(sc.model_equity()))


if __name__ == "__main__":
    main()

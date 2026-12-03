"""
Test the strategies on past data before trusting the alerts.

  python backtest.py               # real Yahoo Finance data (15-minute data only goes back ~60 days)
  python backtest.py --synthetic   # fake data, only checks that the code runs

Takes every idea on a pretend $10,000 account with the same 1% stop, volatility sizing,
correlation filter and daily loss limit as the live alerts.
"""
import argparse
import logging

import pandas as pd
import yaml

from bot import data as D
from bot.backtest import run_backtest

ap = argparse.ArgumentParser()
ap.add_argument("--config", default="config.yaml")
ap.add_argument("--synthetic", action="store_true")
args = ap.parse_args()
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
cfg = yaml.safe_load(open(args.config))
cfg.setdefault("starting_paper_equity", 10_000)

if args.synthetic:
    bars = D.synthetic_universe()
    print("SYNTHETIC data: results say nothing about real profitability.\n")
else:
    bars = {}
    for m in cfg["instruments"].values():
        sym, tf = m["symbol"], cfg["strategies"][m["strategy"]]["timeframe"]
        if m["asset"] == "crypto":
            df = D._yahoo(sym, "1h", "730d")
        elif tf == "15m":
            df = D.session_only(D._yahoo(sym, "15m", "60d"))
        else:
            df = D.resample_session(D.session_only(D._yahoo(sym, "1h", "730d")), "4h")
        bars[sym] = df
        print(f"{sym:8s} {tf:4s} {len(df):6d} bars  {df.index[0]:%Y-%m-%d} -> {df.index[-1]:%Y-%m-%d}")
    start = max(b.index[0] for b in bars.values())
    bars = {s: b[b.index >= start - pd.Timedelta(days=90)] for s, b in bars.items()}

res = run_backtest(cfg, bars)
print("\n=== RESULTS ===")
for k, v in res["stats"].items():
    print(f"{k:20s} {v}")
if "by_symbol" in res:
    print("\nBy market:\n", res["by_symbol"])
    print("\nExit reasons:\n", res["exit_reasons"])
    res["trades"].to_csv("backtest_trades.csv", index=False)
    print("\nSaved every trade to backtest_trades.csv")

# Trade Alerts

Trading **advice** for 5 markets, sent to your phone. **It never places trades.** You decide and you trade.

| Market | Watched through | Strategy | Candles |
|---|---|---|---|
| S&P 500 | SPY | Mean reversion: buy sharp dips (2 std-devs below average + RSI(2) ≤ 10), sell at the average | 15 min |
| Nasdaq | QQQ | Mean reversion (same) | 15 min |
| Bitcoin | BTC-USD | Momentum breakout: buy a close above the 20-hour high with volatility + volume expanding | 1 hour |
| Gold | GLD | Trend following: 20/50 EMA uptrend confirmed by ADX ≥ 20 | 4 hour |
| Oil | USO | Trend following (same) | 4 hour |

**Every idea comes with:**
- **A 1% stop, always.** Every buy alert tells you the exact stop price to place.
- **A size based on today's volatility.** Calm market means a bigger size; wild market means smaller. Capped so a stop-out costs ≤ 0.5% of your account.
- **A correlation check.** If SPY and QQQ are moving together (usually ~0.9), you won't get two full-size ideas at once.
- **A daily loss limit.** If the ideas lose 3% in a day, no more buy alerts until tomorrow.

**What you get:**
- 📧 **Email alerts** the moment a setup triggers: BUY (with price, stop, size, and why), SELL (when to get out), STOP HIT.
- ☀️ **Morning summary** (9:00 AM ET weekdays, Bitcoin-only on weekends): open ideas, how volatile each market is, how close each is to a signal, and overnight trader posts.
- 🌙 **Evening recap** (4:15 PM ET): the day's alerts and results.
- 📱 **Phone dashboard** with these tabs:
  - **Signals:** open ideas with live P&L and room to the stop, plus every alert.
  - **Markets:** charts, signal closeness and the correlation table.
  - **Journal:** tap "I took this" on an alert and it tracks your real P&L, win rate and equity curve.
  - **Feed:** three sections.
    - **Traders on X:** posts from @j50148620, @userx_kalshi, and anyone you add.
    - **Kalshi picks:** Action Network's *Kalshi Trade of the Day*, plus their other Kalshi articles.
    - **Social apps:** one-tap buttons for Kalshi Social and Robinhood Social.

---

## Setup (about 15 minutes, free)

Everything runs on GitHub's free servers, so your computer can be off.

### 1. Install two tools (one time)
- **Git:** https://git-scm.com/downloads
- **GitHub CLI:** https://cli.github.com. Make a free GitHub account if you don't have one.

### 2. Make a Gmail App Password (for sending alerts)
The app sends alerts *from* a Gmail account *to* your email.
1. **Recommended:** create a new free Gmail just for alerts, e.g. `yourname.alerts@gmail.com`. Alerts then arrive like normal mail, so your phone notifies you. Emails you send to yourself sometimes don't trigger a notification.
2. On that account, turn on **2-Step Verification** (myaccount.google.com → Security).
3. Go to **https://myaccount.google.com/apppasswords**, create one called "Trade Alerts", and copy the 16-character password.
4. On your phone, make sure the Gmail app has notifications on for your main inbox.

### 3. Run the setup script
Unzip this folder, open a terminal in it (Windows: right-click → **Open Git Bash here**), and run:
```bash
bash setup.sh
```
It asks for the Gmail address and app password from step 2, plus where to send alerts. It also offers some optional extras (below). Then it creates the repo, stores everything as encrypted secrets, turns on the dashboard and runs the first scan.

### 4. Put the dashboard on your phone
Open the link it prints (`https://YOUR-USERNAME.github.io/trade-alerts/`) on your phone.
- **iPhone:** Safari → Share → **Add to Home Screen**. This also keeps your journal from being wiped.
- **Android:** Chrome → ⋮ → **Add to Home screen**.

Then tap ⚙️ and enter your account size so sizes show in dollars and shares.

---

## Optional extras

You can add these during setup, or later in **GitHub → your repo → Settings → Secrets and variables → Actions**.

| Secret | What it does |
|---|---|
| `ACCOUNT_SIZE` | Your account size in dollars, e.g. `2000`. Emails then show "$740 = 1.08 shares" instead of just "37%". |
| `ALPACA_API_KEY` + `ALPACA_SECRET_KEY` | More reliable stock data. Free Alpaca **paper** keys work fine. Without them it uses Yahoo Finance, which sometimes blocks cloud servers. |
| `X_BEARER_TOKEN` | Turns on the trader feed (see below). |

### Trader feed (X / Twitter)
X no longer has a free way to read posts. It charges about **$0.005 per post** read.
1. Go to **developer.x.com**, sign in, create a Project + App, and buy a small amount of credits ($5 lasts a long time at these settings).
2. Copy the app's **Bearer Token** into the `X_BEARER_TOKEN` secret.
3. Edit the account list in `config.yaml` under `x_feed: accounts:` (no @). It starts with `j50148620` and `userx_kalshi`; add others the same way.

The feed checks once an hour, only fetches posts it hasn't seen, skips replies and reposts, and stops at **100 posts a day (about $0.50/day max)**. Change `max_posts_per_day` to adjust. Posts that mention your markets (`$SPY`, gold, oil, bitcoin...) get tagged, and the morning email includes the latest ones. Without a token, the Feed tab still shows each account as a one-tap link.

### Kalshi picks (Action Network)
This is free and on by default. About once an hour the app checks Google News for new Action Network Kalshi articles.
- **Kalshi Trade of the Day:** pinned at the top of the Picks tab, and **you get an email each time a new one is posted.** Action Network doesn't post one every day, so some days there's nothing.
- **Other Action Network Kalshi articles** (e.g. "5 Kalshi trades to grab right now") show up underneath. Promo-code and sign-up-bonus ads are filtered out.
- The latest picks are also in your morning summary.

To change what's tracked, edit `news: sources:` in `config.yaml`. Each source is just a Google News search. These are their picks, not this app's signals.

### Kalshi Social and Robinhood Social
Neither one has a public feed or API; both only live inside their own apps. So the dashboard's **Feed → Social apps** tab gives you one-tap buttons that open them. If either one ever adds a public feed, it can be pulled in like the others.

### Text messages
Carriers have mostly shut down email-to-text. AT&T ended it in June 2025, T-Mobile's has stopped working for most people, and Verizon is shutting `vtext.com` down by March 2027. If you're on Verizon you can add `YOURNUMBER@vtext.com` to `ALERT_TO` (comma-separated) for short texts until then. Otherwise, Gmail notifications on your phone are the reliable path.

---

## Using it
- **Changing settings:** edit `config.yaml` on GitHub (click the file → ✏️). For example, change the strategy rules, the summary times or the followed accounts. The next scan uses the change.
- **Running a scan now:** repo → **Actions** → **scan** → **Run workflow**.
- **Pausing alerts:** Actions → scan → ⋯ → **Disable workflow**.
- **Testing the strategies on past data:**
  ```bash
  pip install -r requirements.txt
  python backtest.py
  ```
  This needs Python on your computer.

## Know the limits
- **Alerts can be a few minutes late.** GitHub's free scheduler is "best effort": runs are usually 5–10 minutes apart, sometimes 15+ when GitHub is busy. That matters most for the 15-minute S&P/Nasdaq signals. Always check the live price before you buy; if it's moved well past the alert price, skip it. The dashboard warns you if the scanner hasn't run in 45 minutes.
- **The ideas only buy.** There are no short ideas, so the app only catches snapbacks *up* and breakouts *up*.
- **The 1% stop is a stop order, not a guarantee.** If price gaps overnight or on news, it fills at the next price, which can be worse than -1%.
- **1% is tight for Bitcoin and oil.** They often swing more than that, so expect more stop-outs there.
- **The repo is public.** Strategy code and alert history are visible to anyone with the link. Your email, passwords and account size are encrypted secrets and never appear. Your journal stays on your phone only; use **Export backup** now and then.
- **Model portfolio:** the "Model" numbers on the dashboard are the app taking every idea on a pretend $10,000. That gives the strategy a live track record. Your journal shows *your* results.

*This is software built from simple rules, not financial advice. Past results don't predict future returns. Only trade money you can afford to lose.*

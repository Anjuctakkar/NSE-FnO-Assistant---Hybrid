# nse-fno: F&O framework for NSE stocks

Suggests futures and options trades from technicals and option Greeks, backtests the rules, and grades its own
suggestions. Pure Python, no dependencies (the five indicator functions it needs are bundled).

**Install:** unzip anywhere and run it. Nothing to install. Placed next to the dashboard's `technical.py` it uses that
file's indicators (so both always agree); on its own it uses a bundled copy that a test proves is identical.

```bash
python -m fno serve                          # the web UI: press "Find trades" (no stock needed). "Synthetic demo" works without data
python -m fno bhav sync --data-dir data      # real NSE F&O bhavcopy, then: python -m fno serve --data-dir data
python -m fno demo                           # end to end in the terminal on synthetic data
python tests/run_tests.py                    # offline test suite, no pytest needed
```

The NSE bhavcopy sync downloads published F&O settlement files (end-of-day, not live). Open **Settings** to enter your ICICI Breeze API key, API secret, and session token, then choose **Test connection** to verify authentication. Install the optional SDK with `python -m pip install -r requirements-live.txt`. Credentials entered in Settings are sent only to this F&O server for Breeze requests; this UI does not write them to disk or browser storage. Alternatively, configure `BREEZE_API_KEY`, `BREEZE_API_SECRET`, and `BREEZE_SESSION_TOKEN` in the server environment and leave the fields blank. Keep all credentials private.

The app version and its release date are shown beside the navigation tabs (for example "App version 0.3.1 · 26 Nov 2026") and are kept in `fno/version.py`. The same text ("Version 0.3.2 · 27 Nov 2026") is in the page header: the server fills it into `index.html` (the `__APP_VERSION__` placeholder), and when the module is embedded in a host dashboard, give the host's header an element with `id="shellVersion"` and `fno.js` keeps it current. Change both on every change: `python tools/bump_version.py patch` (or `minor` / `major`) raises the number and stamps today's date in IST.

## Deploy to Render

This repository includes a Render Blueprint at [`render.yaml`](../render.yaml). In Render, choose **New > Blueprint** and
select this repository. Render installs `nse-fno/requirements-live.txt`, starts `nse-fno/render_server.py`, and uses
`/health` for health checks.

The deployed service runs synthetic/demo mode out of the box. For live bhavcopy or Breeze features, add the optional
environment variables in the Render service settings: `BREEZE_API_KEY`, `BREEZE_API_SECRET`, and
`BREEZE_SESSION_TOKEN`. Render provides `PORT` automatically. Data in `nse-fno/data` is ephemeral unless you attach a
Render persistent disk and set `FNO_DATA_DIR` to its mount path.

Use the floating chat button to ask about the Breeze connection, the currently displayed quote, market values, or the latest strategy ideas. **App data only** mode answers deterministically from values already loaded in the page and makes no model request. **AI model** mode is optional and supports OpenAI, Anthropic, and Google Gemini. It sends the recent conversation and a summary of displayed F&O data through this server to the selected provider. The API key is sent transiently to this server and forwarded to the provider, but is not logged or stored; its field clears when you switch mode or provider. Use model mode only if you are comfortable sharing the prompt and displayed context with that provider.

In **One stock**, choose **Refresh live quote** for an on-demand cash quote. For strategies based on current data, choose **ICICI Breeze live (5-minute)**: the app fetches the current cash quote and option chain, recent five-minute cash candles, and historical five-minute ATM option candles to derive IV history. Technical periods are candle counts, not days; IV rank is limited to the option history Breeze returns and is not a one-year daily rank. If Breeze does not return enough required data, the app reports the problem rather than falling back to bhavcopy. Live mode is single-stock only; whole-market scans, backtests, and futures are disabled. The lot size is marked as estimated unless Breeze provides it or it is configured in `MarketConfig`. **Sync latest** checks for new bhavcopy files; **Sync history** backfills the selected range for bhavcopy mode.

## Win probability, calibration and the whole-market live scan

**Win probability.** Each idea now carries a `win` block. The old number (`pop`) is the risk-neutral chance of profit if held to
expiry; it is still shown, relabelled. The win probability answers a different question, whether *this trade as managed* ends
with a net profit, and is built in layers (`fno/probability.py`): skew-aware probability from the IV smile, the same after costs,
a real-world version (own drift, volatility blended from IV and realised), then a Monte-Carlo of the trade with fat-tailed
shocks, mean-reverting stochastic IV, the real exit plan, slippage and charges. The result is shown with a 90% range and a
confidence grade (low / medium / high) that depends on how many past trades the model has been checked against.

```bash
python -m fno calibrate --source bhavcopy --data-dir data --symbols TCS,INFY,RELIANCE,HDFCBANK   # backtest, then fit the record
```

`calibrate` backtests the raw model on your stored history and keeps (predicted probability, outcome) pairs in
`data/calibration-<source>.json`. Later suggestions shrink their probability toward what those past predictions actually
realised and widen or narrow the range accordingly. It also prints an out-of-sample check (calibrated vs raw Brier score), so you
can see whether the calibration helps on your data. Synthetic outcomes are kept in a separate file and never tune real-data
probabilities. On a Render free instance `data/` is ephemeral: attach a disk and set `FNO_DATA_DIR`.

**Hybrid data: bhavcopy EOD base, Breeze live overlay.** Choose *Hybrid: live Breeze + bhavcopy EOD* (source `breeze-live`). The
stored bhavcopy supplies what only history can: the universe, daily price history, a **one-year IV history** (so IV rank is a real
one-year rank) and last session's futures/open-interest build-up. Breeze supplies what only the market can: the current price (today's
candle, with its high and low), daily candles, and the live option chain with bid/ask; the ATM IV that gets ranked is the live one. The
single-stock view and the whole-market scan use the same pipeline (`live_scan.hybrid_inputs`), so both see the same current picture.
With no stored bhavcopy for a stock the single-stock view falls back to live-only 5-minute data and says so.

**Live scan: scope, prices and call cost.** *Scan* has two scopes. **Top most-traded** (the default) takes the N busiest F&O stocks (default 30), ranked by option contracts traded in the last stored bhavcopy, because liquid options have the tightest quotes; it needs about 4 Breeze calls per stock in all, around 2 minutes for 30. **Whole market** ranks every eligible stock. In both, *Stage A* prices the universe live and re-scores it on today's move, then *Stage B* evaluates the best N on live option chains with the same selector as everywhere else (about 3 calls each); each idea shows today's move and its rank change. Stage A reads prices from the **Breeze websocket** when the NSE session is open (tick feed: no REST call per stock) and falls back to REST for any stock without a tick. Nothing from the feed is trusted blindly: the two highest-turnover prices are checked against real REST quotes (2 calls), and a gap above 2% discards the whole feed. No ticks arrive outside market hours, so the feed is skipped then. Switch it off with *Use live websocket prices*. Completed daily candles are fetched once per stock per day and reused by later scans, refreshes and single-stock views.

*Why option calls are not run in parallel:* the limit is on calls per minute, not on latency, so parallel calls would only produce the bursts that Breeze answers with empty pages. What cuts calls instead is the websocket (stage A), the shortlist (stage B), reusing the stage-A quote, and the daily-candle cache. The websocket feed was written against the SDK's source and tested with a fake SDK, not against Breeze's live service: if it disagrees with REST or delivers nothing, REST is used and the result says so.

It runs as a background job (`/api/fno/live-scan/start`, `/status`, `/cancel`; request fields `scope`, `shortlist`, `use_ws`, `max_calls`, `max_seconds`), one at a time, and stops at 15 minutes.

**Refresh.** *Refresh live data* re-pulls the best 8 ideas on screen (about 4 calls each) and merges them into the list. *Auto-refresh*
does this every 5 minutes for a single stock and every 10 for the market ideas, only while the NSE session is open (weekdays 09:15 to
15:30 IST; exchange holidays are not known), only while the tab is visible, and it stops when the day's Breeze allowance runs low.

**When a symbol fails in hybrid mode.** A working *Test connection* only proves the credentials (it asks for TCS). Enter the failing symbol in the Symbol box and choose *Test connection* again: it walks session, symbol mapping, cash quote, daily candles and option chain and shows Breeze's own message (credentials redacted) for the step that fails. The Breeze SDK raises a plain `Exception` for most API errors, so the message, not the type, is what matters. Transient failures (rate limit, timeout) are retried after a pause. If live data still fails for a symbol that has stored bhavcopy, the single-stock view shows an end-of-day suggestion under a red banner with the reason; authentication errors and the daily-limit error are shown as errors and never replaced by end-of-day data.

**Which data are the ideas built on?** *NSE F&O bhavcopy (EOD)*: the end-of-day file only (no intraday high/low, so ATR and swing levels are close-to-close). A live quote fetched with *Refresh live quote* is shown for reference and is **not** used by these ideas; the banner above the ideas states the date of the data and, if you fetched a live price, how far it has moved. *Hybrid: live Breeze + bhavcopy EOD*: the live price, the live option chain with bid/ask and Breeze daily candles (real high/low, today's candle is the live price), with the stored history for IV rank. **Use live data** in the banner switches to Hybrid and re-runs. If Breeze fails for a stock the single-stock view falls back to end-of-day data under a red banner that says so.

**My log: trade details.** The *My log* tab lists the suggestions you added. **Click a row** (or focus it and press Enter or Space) to open the whole trade underneath it: legs with entry and exit prices and the P&L of each leg, how and when it ended, the plan (target, stop, invalidation, time exit) against the result, the day-by-day P&L chart, what drove the P&L, the risk, Greeks and market conditions when it was suggested, why it was suggested, and the model's win probability next to what happened. *Refresh outcomes* replays every logged trade over the data that arrived since. The replay uses the **stored end-of-day bhavcopy**, also for trades you added from the Hybrid (live) source: those are followed from the day after the suggestion, so a trade suggested today shows **Waiting for end-of-day data** until you sync tonight's bhavcopy; rows you had open stay open and fill in. Rows of the *How your suggestions played out* table open into a breakdown by structure, exit, IV rank and P&L driver, with the model's predicted against realised win rate. *Expand all* opens up to the 40 newest. The log lives in your browser, so export a copy now and then. UI test with a real DOM: `npm install jsdom` in `nse-fno/`, then `python tests/run_tests.py` (it skips itself without jsdom).

**Export and restore the stored bhavcopy.** *Settings, Export stored data* downloads the stored data: a **Backup (.zip)** of every stored day with a manifest (size and SHA-256 per file), **Contract rows (.csv)**, or a **Stock summary (.csv)** with one row per stock per day. Leave the dates empty for everything stored. A contract-rows export is limited to 20 days unless you name stocks (and to 2,000,000 rows); the summary only covers days the market scan has already summarised. To restore a backup, choose *Import file* and pick the .zip: it is checked completely (checksums, columns, dates, file names) before a single day is written, and days already stored are replaced. The stock summaries are rebuilt the next time you scan. Where the data lives: `$FNO_DATA_DIR/bhavcopy/fo/<date>.csv.gz` (default `data/`). On Render without a persistent disk that folder is wiped at every deploy or restart, so take a backup before redeploying. API: `GET /api/fno/bhavcopy/export/plan` and `GET /api/fno/bhavcopy/export` with `kind=backup|csv|summary`, `from`, `to`, `symbols`.

**Breeze stock codes.** Breeze identifies instruments by its own codes, not NSE tickers (ICICI Bank is `ICIBAN`, Bank Nifty is `CNXBAN`), and maps an NSE symbol to the code with `get_names`. If that mapping fails or is wrong for a symbol, set `BREEZE_STOCK_CODES` in the server environment (Render: Environment) and restart, for example `BREEZE_STOCK_CODES=FINNIFTY=<code>,ABC=<code>`. An override always wins and skips the lookup; the only built-in fallback is `BANKNIFTY` to `CNXBAN`, used only when the lookup fails. Find a code with the symbol diagnosis (Settings, Test connection with the symbol entered) or Breeze's instrument master file.

**Empty or non-JSON answers ("Expecting value: line 1 column 1").** The Breeze SDK's `get_quotes()` does not look at the HTTP status: whenever Breeze or its gateway sends an empty page, a block page or a 429 where JSON should be, the SDK reports only that JSON parsing failed. The app now records the HTTP status and a short body snippet of the real response and shows it (`[Breeze HTTP 429, body: …]`), honours a `Retry-After` header, retries once or twice, spaces calls evenly (0.8 s apart at the default 75 a minute, set `BREEZE_MIN_INTERVAL` to change it), doubles the gap (up to 4 s) each time Breeze answers badly and eases it back after 25 good calls, and gives stocks that failed this way one more try after the first pass.

**Time limit.** A whole-market scan stops after 900 seconds (send `max_seconds` to change it) and reports what it did not reach. This matters when Breeze throttles: the pace doubles up to 4 s per call, so a full scan can take 5 to 13 minutes instead of 2.5.

**Breeze limits.** Every Breeze call passes a rate limiter (default 75 a minute and 5,000 a day; override with `BREEZE_CALLS_PER_MIN` /
`BREEZE_CALLS_PER_DAY`). The day's count survives restarts and a reserve is kept for single-stock use. Stage A is skipped, with the reason
shown, when the budget cannot cover it. A scan that runs out of budget stops and lists what it did not reach. Needs stored bhavcopy for
the universe and IV history (or name the stocks with `symbols`); no futures; open-interest build-up is last session's.

**Strategy changes.** The trend score now has company: ADX (trend strength), a momentum z-score and range position. A condor is
refused in a strong trend, selling premium is refused when IV is below realised volatility, buying premium is refused when IV is rich
and IV rank is not low, and a trade is refused when its modelled expected value after costs is clearly negative. The invalidation
level is never closer than 2 ATR to the entry price. Option fills now snap to the 0.05 tick against you and assume at least a
two-tick spread when no bid/ask is known. Backtests report a 90% interval on win rate and expectancy and compare against several
random-trend seeds instead of one.

Read `docs/FNO_FRAMEWORK.md` first, especially "Read this before trusting any number": results on synthetic prices
show how the rules behave, not what the market would have paid, and the sign of credit-spread results flips with one
volatility assumption. Information only; not investment advice.

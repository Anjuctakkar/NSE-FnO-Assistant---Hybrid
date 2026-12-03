# Changelog

The version and its date are shown in the app header and returned by `/api/fno/status`. They live in `fno/version.py`; change both on every
change with `python tools/bump_version.py patch|minor|major`.

## 0.5.2 · 3 Dec 2026
- FIXED: **Refresh outcomes: "Could not be checked: ServiceError: Breeze-live strategies require a current request; historical and scan paths cannot use this source."**
  Every trade added to the log from the Hybrid source is stored with source `breeze-live`, and the outcome replay refused that source (live data cannot be replayed), so none of
  them could ever be checked. A trade suggested from live data is now followed on the stored end-of-day bhavcopy, the only history the app keeps: each end-of-day file after the
  suggestion day marks the position, and the same exit rules (invalidation, stop, target, time) apply.
- A trade with no later stored day is no longer a failure: it shows **Waiting for end-of-day data** (detail note, status tooltip, and a count in the message after Refresh
  outcomes, with the date the stored bhavcopy ends). Sync bhavcopy after the close, then refresh again. The API returns `awaiting_data` per row and `data_through`.
- Error text for a trade that truly cannot be checked is now a sentence ("No bhavcopy is stored yet. Use Sync ...") instead of starting with the exception name.
- Tests: the replay of a Hybrid-logged trade matches the same trade logged from the end-of-day source; waiting trades; plain-language errors; the log DOM test covers a waiting trade
  and the refresh message.

## 0.5.1 · 1 Dec 2026
- **Ideas now say which data they were built on.** With the *NSE F&O bhavcopy (EOD)* source the ideas use the end-of-day file, and a live quote fetched with *Refresh live quote* is
  display-only: it never reached the ideas, and nothing on screen said so (the note "No cash-market history was supplied... close-to-close" is the end-of-day path's note).
  Ideas and scans on end-of-day data now carry a banner: the date of the data and how many days old it is, the live price you fetched (if any) and how far it has moved from the
  price the ideas used, and a **Use live data** button that switches to the Hybrid source and re-runs the same stock or the same scan.
- The live-quote line no longer says "Strategy uses Breeze 5-minute data" (not true since the hybrid source): it states whether the ideas use the quote.
- The regime strip no longer says "5-minute bars" for every live source: hybrid ideas are computed on daily candles ("SMA20/50 days", IV rank as live IV against the stored history);
  only the live-only fallback (nothing stored for the stock) still says 5-minute. The response now carries `bar_interval` (`daily` or `5-minute`).
- New DOM test (`tests/ui_ideas_dom.js`) walks this story in the real `fno.js`: banner, live-quote comparison, one-click switch, truthful labels, scan banner.

## 0.5.0 · 30 Nov 2026
- **My log: click any row to see the whole trade.** Rows expand in place (no page reload, your scroll position stays), by mouse or Enter/Space, and open rows stay open
  after *Refresh outcomes*. *Expand all* / *Collapse all* are in the toolbar. An expanded trade shows:
  - the legs with entry price, **exit price and P&L per leg** (they add up to the gross P&L), units and lots;
  - the outcome in words (how and when it ended, days held, gross, costs, net, risk units, stock at entry and now);
  - the plan against the result: target, stop, invalidation and time exit, with a marker where the trade finished between stop and target;
  - the **daily P&L path** against the target and stop (chart, plus a day-by-day table);
  - what drove the P&L (delta, gamma, theta, vega, slippage), the risk and Greeks when suggested, the market when suggested (trend, ADX, RSI, IV rank, IV against
    realised volatility), why it was suggested (reasons, score parts, warnings), and the model's win probability next to what happened.
- The rows of *How your suggestions played out* expand too: win-rate and expectancy ranges, profit factor, drawdown, costs, results by structure, by how the trade ended and by
  IV rank, what drove the P&L, and the model's predicted against realised win rate by bucket.
- The outcome replay now also returns the exit prices, the entry and latest stock price and one [date, stock, mark P&L] per trading day replayed.
- Entries saved by older versions (no win block, Greeks, reasons or regime) open without error.
- New DOM test (`tests/ui_log_dom.js`): mounts the real `fno.js` in jsdom with real suggestions replayed by the real evaluation code and drives the log like a user. It runs when
  jsdom is available (`npm install jsdom`, or set `FNO_JSDOM_PATH`) and skips itself otherwise.

## 0.4.0 · 29 Nov 2026
- NEW: **Export the stored bhavcopy** (Settings, Export stored data). Three formats:
  - *Backup (.zip)*: the stored day files plus a manifest with the size and SHA-256 of every file. **Restore it with the existing Import file button**: a zip with that
    manifest is recognised, every file is verified (checksum, columns, date, safe names) and nothing is written unless all pass.
  - *Contract rows (.csv)*: the stored contracts as one CSV (limited to 20 days unless you name stocks, and to 2,000,000 rows).
  - *Stock summary (.csv)*: one row per stock per day (spot, ATM IV, call/put OI, volumes, futures); small enough for a year.
  The export is checked first (`/api/fno/bhavcopy/export/plan`) and built in a temporary file, so a refusal is explained before any download starts. Both the standalone
  server and the hosted router serve it; the temporary file is always deleted.
- FIXED (hosted router): every upload to `/api/fno/bhavcopy/import` answered 422, because FastAPI could not resolve `request: Request` under postponed annotations.
  Importing, and therefore restoring a backup, now works in the hosted dashboard too. The live-scan routes now have router tests as well.
- Why it matters on Render: without a persistent disk the stored days are wiped at every deploy or restart; take a backup first and restore it afterwards.

## 0.3.9 · 28 Nov 2026
- Faster, lighter live scan. New **Scan** choice: *Top most-traded* (default, 30 stocks by option contracts traded in the last bhavcopy) or *Whole market*.
  The top-30 scan needs about 120 Breeze calls (around 2 minutes) instead of about 280.
- **Websocket prices** (`fno/breeze_feed.py`): stage A reads prices from the Breeze live feed in market hours instead of one REST call per stock, falls back to
  REST for stocks without a tick, checks the two highest-turnover prices against real REST quotes and discards the feed if they disagree by more than 2%.
  Written from the SDK source and tested with a fake SDK; not yet run against Breeze's live service.
- Completed daily candles are fetched once per stock per day and reused (the repeat scan, refresh and single-stock view save that call).
- A refresh prices the named stocks by websocket and reuses those prices instead of one REST quote each.
- Option calls are deliberately not run in parallel: the limit is calls per minute, and bursts are what Breeze answers with empty pages.

## 0.3.8 · 28 Nov 2026
- Whole-market scan has a time limit (default 900 s, `max_seconds` in the request overrides it; pricing may use 60% of it). When Breeze throttles hard the
  pace slows itself down, which in a simulation stretched a 190-stock scan to 13 minutes; the scan now stops gracefully at the limit, ranks the stocks it
  did not price on their stored price, and lists what it did not evaluate.
- Verified in simulation (a gateway that rejects bursts with an empty body): the previous version priced 9 of 190 stocks and failed 181; this one prices all
  190 in about 2.5 minutes, and still completes on gateways that allow only one request per 1.5 s or 3.5 s (5 and 13 minutes).

## 0.3.7 · 27 Nov 2026
- FIXED the cause behind "quote for BEL (Breeze code BHAELE) request failed (Exception: Error in get_quotes(): Expecting value: line 1 column 1 (char 0))".
  Read from the Breeze SDK source: get_quotes() never checks the HTTP status and calls .json() on the reply, so an empty or HTML answer (a 429, a gateway
  error, a block page) always shows as that JSON error. The symbol mapping was fine (BEL is BHAELE). Calls were going out in a burst: the per-minute window
  let 75 through at once. Now:
  - calls are spaced evenly (default 0.8 s apart at 75 a minute; `BREEZE_MIN_INTERVAL` overrides), the gap doubles up to 4 s each time Breeze answers
    badly and eases back after 25 good calls;
  - an empty or non-JSON answer is retried, and a `Retry-After` header sets the pause (capped at 30 s);
  - the real HTTP status and a short body snippet are recorded from the SDK's own request and shown in the message, for example `[Breeze HTTP 429, body: …]`;
  - stocks that failed for a shared reason get one more try after the first pass of the whole-market scan.
- The SDK's symbol lookup (`get_names`) is a local file lookup, not an API call: it is no longer counted or paced (the count of "calls used" was inflated).

## 0.3.6 · 27 Nov 2026
- Whole-market scan: per-symbol problems (Breeze does not know the code, no data) never stop a scan however many come in a row; only shared failures do
  (eight in a row with not one price).
- Every failure is explained: stocks that could not be priced are grouped by reason ("could not map NSE symbol X" x 12, with examples), and any scan
  error or result names the app version, so a report can be matched to a build.
- Symbol-to-Breeze-code lookups are kept across scans, so a repeat scan skips them; the stage-A call estimate now counts the lookups it will make.
- The sidebar no longer says "about 5 calls each" (stale since 0.3.0): a scan prices every eligible stock live, then evaluates the best.

## 0.3.5 · 27 Nov 2026
- FIXED: one stock failing with an ordinary Breeze error ("quote request failed (Exception); check the symbol, session, and API availability") stopped the
  whole-market scan. The scan decided a problem was fatal by searching the error text for the word "session", which also appeared in our own advice at the
  end of that message. Authentication, key, checksum and daily-limit problems are now a separate error class (`BreezeFatalError`) raised where Breeze's
  message is first seen; everything else only skips that stock. The same flaw stopped the single-stock end-of-day fallback from ever triggering.
- Stocks Breeze will not price are listed with the reason, set aside, and the next best stocks are evaluated in their place.
- Rate-limit pauses are shared and capped (20 s each, 120 s per scan) instead of a flat 20 s for every failing stock.

## 0.3.4 · 27 Nov 2026
- Breeze identifies instruments by its own codes (ICICI Bank is ICIBAN, Bank Nifty is CNXBAN), so symbol mapping is the fragile step. New
  `BREEZE_STOCK_CODES="SYMBOL=CODE,…"` setting overrides the lookup for any symbol (an override always wins and skips the lookup); the lookup
  failing for BANKNIFTY falls back to CNXBAN, the one pair Breeze's documentation shows. Nothing else is guessed, and the error says how to set
  an override. The symbol diagnosis now shows where each code came from.

## 0.3.3 · 27 Nov 2026
- Breeze errors now show Breeze's own message (credentials and token-like text redacted) and the step, for example `quote for X (Breeze code Y) request failed (Exception: …)`, instead of only the exception type.
- Transient Breeze failures (rate limit, timeout, gateway) are retried after a pause; authentication and checksum errors are not.
- Settings, Test connection with a symbol in the Symbol box now checks session, symbol mapping, cash quote, daily candles and option chain step by step.
- Hybrid single stock: if live Breeze fails for the symbol (not authentication, not the daily limit), the suggestion falls back to the stored end-of-day bhavcopy with a red banner and the reason; it never does so silently.
- Whole-market scan: stops early with the real reason when the first stocks cannot be priced, and lists stocks that could not be priced.

## 0.3.2 · 27 Nov 2026
- The page header now shows "Version x.y.z · date" (filled in by the server from the first paint, kept current by `fno.js`; a host dashboard
  only needs an element with `id="shellVersion"`).
- Fixed the test that made `run_tests.py` hang (`test_explicit_external_binding_is_an_opt_in`).

## 0.3.1 · 26 Nov 2026
- Release date shown beside the version (toolbar) and in `/api/fno/status` (`app_version_date`); `tools/bump_version.py`.

## 0.3.0 · 26 Nov 2026
- Hybrid data: bhavcopy EOD base (history, one-year IV history, OI build-up) plus Breeze live overlay (price, daily candles, option chain).
- Whole-market scan in two live stages: every eligible stock priced live and re-ranked on today's move, then the best N evaluated on live chains.
- Refresh live data and market-hours auto-refresh; session indicator in status.

## 0.2.0 · 26 Nov 2026
- Win probability: skew-aware and net-of-cost probabilities, managed-trade Monte Carlo, calibration (`python -m fno calibrate`) with 90% range and
  confidence grade.
- Strategy: ADX, momentum and range features; condor, variance-premium and expected-value gates; invalidation floor of 2 ATR; tick-aware fills.
- Backtest: intervals on win rate and expectancy, managed calibration view, walk-forward check, multi-seed random baseline.
- Whole-market live scan on Breeze with a rate limiter, call budget and background job.

## 0.1.0 · 23 Nov 2026
- Baseline: Render deployment configuration and external-access server option.

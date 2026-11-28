# Changelog

The version and its date are shown in the app header and returned by `/api/fno/status`. They live in `fno/version.py`; change both on every
change with `python tools/bump_version.py patch|minor|major`.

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

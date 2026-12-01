"""
Hybrid market data: bhavcopy end-of-day history as the BASE, a live broker as the overlay. One pipeline serves the single-stock
view and the whole-market scan, so both see the same current picture.

    Base (EOD, stored)    the universe, daily price history, one year of daily ATM-IV history (so IV rank is a real one-year rank),
                          futures/open-interest build-up and the put/call tilt from the last bhavcopy.
    Overlay (live)        the current price becomes today's daily candle (its high and low come from the live quote), daily candles
                          for ATR and swing levels, and the live option chain with bid/ask for pricing. The ATM IV that is ranked
                          against the stored history is the LIVE one.

Whole-market scan, in two live stages, because the universe is ~200 stocks and live broker calls are rate-limited:

    Stage A every eligible stock: the live quote. Every stock is re-scored on current prices (scanner.rerank_with_live),
             so a stock that gapped or broke out today is ranked on today's price instead of last night's close.
    Stage B  the best `shortlist` stocks of that LIVE ranking, about 3 more calls each: daily candles and the option chain. The same
             selector as everywhere else (Greeks, costs, skew-aware win probability, managed-trade simulation) runs on live bid/ask.

A refresh re-runs stage B only for the stocks you are looking at (about 4 calls each), by hand or automatically in market hours.

Why not run the old single-stock live mode for every stock: that mode computed trend from 5-minute candles (an SMA50 on 5-minute candles
is about four hours of price) and IV rank from about a week of option candles, for trades held for weeks.

Limits you should know about:
  * Stage A needs about one call per eligible stock (about 2.5 minutes at 75 calls a minute). It is skipped, and the result says so,
    when the day's allowance or this scan's budget cannot cover it, or when the stored bhavcopy already is today's.
  * Without stored bhavcopy there is no universe and no IV history: name the stocks (`symbols`); IV rank is then unknown (neutral).
  * Open-interest build-up is from the last stored bhavcopy (the previous session); the live chain adds the OI snapshot only.
  * Futures are not offered (no live futures quote is fetched).
  * A job stops early, and says so, when its call budget or the day's remaining allowance runs out. Stocks not reached are listed.
  * It does not know NSE holidays: outside market hours a broker may return the last close and the result is only as current as that.
"""
from __future__ import annotations

import datetime as dt
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional, Union

from .breeze_market import GLOBAL_LIMITER, BreezeFatalError, BreezeMarketClient, MarketDataError, is_auth_problem
from .config import StrategyConfig
from .data import StaticProvider, chain_from_records
from .expiry import default_lot_size, monthly_expiries
from .kotak_market import KotakFatalError, KotakMarketClient
from .scanner import Row, ScanConfig, market_context, pass_one, rerank_with_live
from .selector import suggest
from .summary import SummaryIndex

STALE_DAYS = 5


@dataclass(frozen=True)
class LiveScanConfig:
    shortlist: int = 30            # stocks evaluated in full on live data (about 3 calls each after the stage-A quote)
    quote_all: bool = True         # stage A: refresh every eligible stock's price first (1 call each) and re-rank
    top_n: int = 10                # ideas returned
    max_calls: int = 600           # this job never spends more than this many broker calls
    reserve_calls: int = 300       # ... nor dips into the last N of the day's allowance, kept for single-stock use
    history_days: int = 420        # calendar days of daily candles requested
    min_bars: int = 60
    max_seconds: float = 900.0     # a scan never runs longer than this: when Breeze throttles hard the pace slows and a scan could take far longer


@dataclass
class LiveScanJob:
    id: str
    state: str = "queued"          # queued | running | done | cancelled | error
    stage: str = "queued"
    done: int = 0
    total: int = 0
    current: str = ""
    started: float = field(default_factory=time.time)
    finished: Optional[float] = None
    calls: int = 0
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self, with_result: bool = True) -> dict[str, Any]:
        d = {"id": self.id, "state": self.state, "stage": self.stage, "done": self.done, "total": self.total, "current": self.current,
             "elapsed_s": round((self.finished or time.time()) - self.started, 1), "api_calls": self.calls, "error": self.error}
        if with_result and self.result is not None:
            d["result"] = self.result
        return d


class LiveScanManager:
    """Runs one scan at a time in a background thread (a scan takes minutes, longer than an HTTP request may live)."""

    MAX_KEPT = 5

    def __init__(self) -> None:
        self._jobs: dict[str, LiveScanJob] = {}
        self._lock = threading.Lock()

    def running(self) -> Optional[LiveScanJob]:
        with self._lock:
            return next((j for j in self._jobs.values() if j.state in ("queued", "running")), None)

    def start(self, work: Callable[[LiveScanJob], dict[str, Any]]) -> tuple[LiveScanJob, bool]:
        """(job, started). When a scan is already running that job is returned and started is False."""
        with self._lock:
            live = next((j for j in self._jobs.values() if j.state in ("queued", "running")), None)
            if live:
                return live, False
            job = LiveScanJob(uuid.uuid4().hex[:12])
            self._jobs[job.id] = job
            for old in sorted(self._jobs.values(), key=lambda j: j.started)[:-self.MAX_KEPT]:
                self._jobs.pop(old.id, None)

        def run() -> None:
            job.state = "running"
            try:
                job.result = work(job)
                job.state = "cancelled" if job.cancel.is_set() else "done"
            except Exception as exc:                                   # noqa: BLE001 - reported to the page, never raised into a thread
                job.error = str(exc) if isinstance(exc, (MarketDataError, ValueError)) or exc.__class__.__name__.endswith("ServiceError") \
                    else "The scan failed unexpectedly. The details are in the server log."
                if job.error.startswith("The scan failed"):
                    import logging
                    logging.getLogger("fno.live_scan").exception("live scan failed")
                job.state = "error"
            finally:
                job.finished = time.time()

        threading.Thread(target=run, name=f"live-scan-{job.id}", daemon=True).start()
        return job, True

    def get(self, job_id: str) -> Optional[LiveScanJob]:
        with self._lock:
            return self._jobs.get(job_id)


def _fatal(exc: Exception) -> bool:
    """Stop the whole scan? Only for a problem every further call would share. The class is authoritative; the text check
    covers errors that reach us as plain text, and uses specific phrases only: this scan used to look for the bare word "session", which also
    appears in the advice that ends an ordinary one-symbol failure, so a single bad stock stopped the whole market scan."""
    return isinstance(exc, (BreezeFatalError, KotakFatalError)) or is_auth_problem(str(exc))


PER_SYMBOL_HINTS = ("could not map", "could not resolve", "no stock quote", "valid live price", "no data", "no usable option")


def per_symbol_problem(text: str) -> bool:
    """A failure that belongs to THIS symbol (the broker does not know the code, no data for it), as opposed to one every symbol would share (a gateway
    error, a rate limit). Per-symbol problems never stop a scan, however many come in a row."""
    t = str(text).casefold()
    return any(h in t for h in PER_SYMBOL_HINTS)


def summarise_failures(failed: dict[str, str], examples: int = 4) -> list[dict[str, Any]]:
    """Group per-stock failures by their reason (symbol and Breeze code removed): 'could not map NSE symbol X' x 12 reads better than twelve
    long lines and tells at once whether it is one problem or many."""
    groups: dict[str, list[str]] = {}
    for sym, msg in failed.items():
        sig = msg.replace(sym, "X")
        sig = re.sub(r"\(Breeze code [^)]*\)", "", sig)
        sig = re.sub(r"\s+", " ", sig).strip()[:140]
        groups.setdefault(sig, []).append(sym)
    out = []
    for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        g: dict[str, Any] = {"reason": k, "count": len(v), "examples": v[:examples]}
        low = k.casefold()
        provider = "Kotak Neo" if "kotak neo" in low else "Breeze"
        if any(h in low for h in ("expecting value", "extra data", "non-json", "invalid json")):
            g["hint"] = (f"{provider} sent an empty or non-JSON page instead of data: it may be throttling requests. "
                         "The scan has slowed its pace; wait a minute and run it again, or lower the number of stocks.")
        elif "could not map" in low or "could not resolve" in low:
            g["hint"] = ("Breeze has no code for this symbol. Set BREEZE_STOCK_CODES=SYMBOL=CODE if you know it."
                         if provider == "Breeze" else
                         "Kotak Neo has no instrument mapping for this symbol. Verify the NSE symbol and available contract.")
        out.append(g)
    return out


_sleep = time.sleep                  # replaced in tests
_clock = time.time                   # replaced in tests
BACKOFF_STEP = 20.0                  # pause after a rate-limit answer
BACKOFF_BUDGET = 120.0               # ... but never more than this in total per scan: a persistent limit must not turn into an hour of sleeping


def _backoff(state: dict[str, float]) -> None:
    """Pause once after a rate-limit answer, drawing on the scan's shared budget. When the budget is spent the scan carries on without
    pausing (the client has already retried), so the stocks affected are reported as failed instead of the scan stalling."""
    wait = min(BACKOFF_STEP, state.get("left", BACKOFF_BUDGET))
    if wait > 0:
        state["left"] = state.get("left", BACKOFF_BUDGET) - wait
        _sleep(wait)


def _rate_limited(exc: Exception) -> bool:
    text = str(exc).casefold()
    return "429" in text or "too many" in text or "rate limit" in text


def _merge_today(bars: list[dict[str, Any]], quote: dict[str, Any], today: dt.date) -> list[dict[str, Any]]:
    """The daily candles end at the last COMPLETED session (or include a partial one, depending on the hour). Make the last bar
    today's, with the live price as its close, so trend, ATR and the option chain all describe the same moment."""
    out = [b for b in bars if b["date"] < today]
    ltp = quote["ltp"]
    o = quote.get("open") or ltp
    hi = max(x for x in (quote.get("high"), o, ltp) if x)
    lo = min(x for x in (quote.get("low"), o, ltp) if x)
    out.append({"date": today, "timestamp": dt.datetime.combine(today, dt.time(15, 30)), "open": o, "high": hi, "low": lo, "close": ltp})
    return out


def pick_expiry(asof: dt.date, cfg: StrategyConfig, mkt, requested: Optional[dt.date]) -> dt.date:
    if requested is not None:
        if requested <= asof:
            raise ValueError("Select an upcoming expiry.")
        return requested
    e = next((x for x in monthly_expiries(asof, 12, mkt) if cfg.min_dte <= (x - asof).days <= cfg.max_dte), None)
    if e is None:
        raise ValueError(f"No monthly expiry is between {cfg.min_dte} and {cfg.max_dte} days away.")
    return e


@dataclass
class HistoryBase:
    """The stored (EOD) side of a stock: what the live overlay is added to."""
    iv_history: list[float] = field(default_factory=list)       # daily ATM IV, oldest first (up to a year)
    bars: list[dict[str, Any]] = field(default_factory=list)    # daily closes from bhavcopy (close-only bars)
    lot: Optional[int] = None


def shortlist_rows(ctx, asof: dt.date, cfg: StrategyConfig, lcfg: LiveScanConfig, symbols: Optional[list[str]],
                   notes: list[str]) -> tuple[list[Row], dict[str, Any], dict[str, list[dict[str, Any]]], Optional[dt.date], int]:
    """Pass 1 from stored bhavcopy: (rows, market context, summary data by symbol, data day, universe size). Without `symbols` the rows
    are EVERY eligible stock, best first (stage A re-ranks them on live prices before the cut); with `symbols` only the named
    stocks, in the order given, whatever their rank (names the stored ranking cannot use are reported in `notes`)."""
    days = [d for d in ctx.store.dates() if d <= asof]
    if not days:
        if not symbols:
            raise ValueError("The whole-market scan needs a stock universe. Sync NSE bhavcopy once (Settings, free) so the scan can rank every F&O "
                             "stock before spending live-data calls, or name the stocks to scan.")
        return [], {}, {}, None, len(symbols)
    last = days[-1]
    idx = SummaryIndex(ctx.store, ctx.mkt)
    if idx.missing_days():
        idx.build(max_days=120)
    data = idx.load(upto=last, lookback_days=ScanConfig().lookback)
    res = pass_one(data, last, cfg, ctx.mkt, ScanConfig())
    age = (asof - last).days
    if age > STALE_DAYS:
        notes.append(f"The stored bhavcopy ends {last} ({age} days ago): the EOD base (history, IV history, open-interest build-up) is that old. "
                     "Sync bhavcopy for a current base.")
    by_sym = {r.symbol: r for r in res.rows}
    if symbols:
        for s in symbols:
            if s not in by_sym:
                notes.append(f"{s}: not in the stored ranking (no traded options or too little history on {last}); it is skipped.")
        rows = [by_sym[s] for s in symbols if s in by_sym]
    else:
        rows = list(res.rows)
    return rows, res.market, data, last, res.universe


def hybrid_inputs(ctx, client, symbol: str, asof: dt.date, expiry: dt.date, base: HistoryBase, lcfg: LiveScanConfig, service_mod,
                  quote: Optional[dict[str, Any]] = None) -> tuple[StaticProvider, list[dict[str, Any]], dict[str, Any], Any, list[str]]:
    """The one hybrid pipeline. Returns (provider, daily bars, live quote, live chain, notes). Raises MarketDataError when the stock
    cannot be priced. Daily candles come from the selected broker (real high/low); if unavailable the stored closes are used instead."""
    notes: list[str] = []
    quote = quote or client.get_stock_quote(symbol)
    bars: Optional[list[dict[str, Any]]] = None
    source_id = getattr(client, "source_id", "breeze-live")
    provider = getattr(client, "provider", "ICICI Breeze")
    cache = getattr(ctx, "daily_cache", None)
    cache_key = (symbol, asof, source_id)
    cached = cache.get(cache_key) if cache is not None else None
    if cached is not None:                                           # completed daily candles do not change during the day: one fetch per stock
        bars = cached
    elif hasattr(client, "get_daily_bars"):
        now = service_mod._india_now().replace(tzinfo=None)
        start = (now - dt.timedelta(days=lcfg.history_days)).replace(hour=9, minute=15, second=0, microsecond=0)
        try:
            got = service_mod._intraday_bars(client.get_daily_bars(symbol, service_mod._breeze_date_time(start), service_mod._breeze_date_time(now)))
        except MarketDataError as exc:
            if _fatal(exc):
                raise
            got = []
            notes.append(f"{provider} daily candles were unavailable ({str(exc)[:80]}): stored bhavcopy closes were used for the trend.")
        if len(got) >= lcfg.min_bars:
            bars = got
            if source_id == "kotak-live":
                notes.append("Kotak Neo daily candles are limited to 180 calendar days.")
            if cache is not None:
                for k in [k for k in cache if k[2] == source_id and k[1] != asof]:  # yesterday's entries are no longer needed
                    cache.pop(k, None)
                cache[cache_key] = got
    if bars is None:
        bars = [b for b in base.bars]
        if not any("closes were used" in n for n in notes):
            notes.append("Trend, ATR and swing levels use stored bhavcopy closes (no intraday range).")
    if len(bars) < lcfg.min_bars:
        raise MarketDataError(f"only {len(bars)} daily candles for {symbol} (need {lcfg.min_bars})")
    bars = _merge_today(bars, quote, asof)
    records = client.get_option_chain_records(symbol, service_mod._breeze_expiry(expiry))
    lot, estimated = (base.lot, False) if base.lot else service_mod._live_lot_size(ctx, symbol, quote["ltp"], records)
    if estimated:
        notes.append(f"No lot size was available for {symbol}: sizing uses an estimate of {lot} units. Verify the current NSE lot size.")
    chain = chain_from_records(symbol, asof, quote["ltp"], expiry, records, int(lot), ctx.mkt)
    if not chain.quotes:
        raise MarketDataError(f"no usable option quotes for {symbol} expiry {expiry}")
    prov = StaticProvider(symbol, bars, {expiry: chain}, list(base.iv_history), periods_per_year=252, snapshot_asof=asof)
    prov.name = source_id
    return prov, bars, quote, chain, notes


def hybrid_notes(base: HistoryBase, quote: dict[str, Any], provider: str = "ICICI Breeze") -> list[str]:
    out = [f"Hybrid data. Live ({provider}, now): the price (today's candle), the option chain with bid/ask, and the ATM IV that is ranked. "
           "End-of-day (stored bhavcopy): the daily history, the one-year IV history behind IV rank, and futures/open-interest build-up."]
    if not base.iv_history:
        out.append("No stored IV history for this stock: IV rank is unknown and treated as neutral.")
    if quote.get("timestamp"):
        out.append(f"{provider} cash-quote timestamp: {quote['timestamp']}.")
    return out


def _evaluate_stock(ctx, client: Union[BreezeMarketClient, KotakMarketClient], row: Row, hist: list[dict[str, Any]], asof: dt.date, expiry: dt.date,
                    cfg: StrategyConfig, lcfg: LiveScanConfig, service_mod, quote: Optional[dict[str, Any]] = None) -> tuple[Any, float, Optional[str]]:
    """Evaluate one stock on live data. Returns (SuggestResult or None, live spot, problem)."""
    base = HistoryBase(list(row.iv_history), [dict(b) for b in row.bars if b["date"] < asof], int(hist[-1]["lot"]) if hist and hist[-1].get("lot") else None)
    try:
        prov, bars, quote, chain, _ = hybrid_inputs(ctx, client, row.symbol, asof, expiry, base, lcfg, service_mod, quote)
    except MarketDataError as exc:
        if _fatal(exc) or _rate_limited(exc):
            raise
        return None, (quote or {}).get("ltp", 0.0), str(exc)[:160]
    source_id = getattr(client, "source_id", "breeze-live")
    res = suggest(row.symbol, bars, prov, asof, replace(cfg, allow_futures=False), ctx.mkt, ctx.cm, top_n=3, selected_expiry=expiry,
                  calibration=ctx.calibration(source_id))
    return res, quote["ltp"], None


WS_WAIT = 8.0                         # seconds to wait for ticks after subscribing
WS_TOLERANCE = 0.02                   # a websocket price this far from a REST quote taken moments later means the feed is not trusted


def ws_quotes(client, symbols: list[str], req: dict[str, Any], service_mod, wait_s: float = WS_WAIT) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Prices for `symbols` from the Breeze websocket: no REST call per stock. Returns (quotes, info); info["status"] says what happened.
    Nothing is trusted blindly: the feed is skipped outside market hours (there are no ticks), and the highest-turnover prices it returns are
    checked against a real REST quote (2 calls); a disagreement beyond WS_TOLERANCE discards the whole feed. Anything unexpected returns no quotes
    and the caller prices by REST, so a feed problem costs time, never wrong prices."""
    info: dict[str, Any] = {"status": "off"}
    if req.get("use_ws") is False:
        return {}, info
    if not hasattr(client, "feed"):
        info["status"] = "not available"
        return {}, info
    if not req.get("use_ws_after_hours") and not service_mod.market_session()["open"]:
        info["status"] = "skipped: market closed (no ticks outside the session)"
        return {}, info
    feed = client.feed()
    try:
        started = feed.start(symbols)
        feed.wait(symbols, timeout=wait_s)
        ticks = feed.prices(symbols)
    except MarketDataError as exc:
        if _fatal(exc):
            raise
        info["status"] = f"unavailable: {str(exc)[:140]}"
        return {}, info
    finally:
        feed.stop()
    info.update(subscribed=started["subscribed"], not_subscribed=len(started["skipped"]), ticked=len(ticks))
    if not ticks:
        info["status"] = "no ticks arrived in time"
        return {}, info
    worst = 0.0
    for sym in sorted(ticks, key=lambda x: -(ticks[x].get("ttv") or 0))[:2]:      # the most traded stocks tick most often: the best test
        try:
            rest = client.get_stock_quote(sym)
        except MarketDataError as exc:
            if _fatal(exc):
                raise
            info["check"] = "could not be run"
            continue
        diff = abs(ticks[sym]["ltp"] / rest["ltp"] - 1) if rest.get("ltp") else 0.0
        worst = max(worst, diff)
        if diff > WS_TOLERANCE:
            info["status"] = f"discarded: {sym} was {diff:.1%} away from a REST quote taken moments later"
            return {}, info
    info.update(status="ok", check_max_diff_pct=round(100 * worst, 2))
    return ticks, info


def run_live_scan(ctx, req: dict[str, Any], client: Union[BreezeMarketClient, KotakMarketClient], job: LiveScanJob, service_mod,
                  lcfg: Optional[LiveScanConfig] = None) -> dict[str, Any]:
    """The whole scan. `service_mod` is fno.service (passed in to avoid an import cycle). `req` options: shortlist, top_n, max_calls,
    expiry, symbols, quote_all (default true), refresh (true = evaluate only the named symbols, skip stage A)."""
    lcfg = lcfg or LiveScanConfig()
    source_id = getattr(client, "source_id", "breeze-live")
    provider = getattr(client, "provider", "ICICI Breeze")
    t0 = _clock()
    limiter = client.limiter or GLOBAL_LIMITER
    calls0 = limiter.used_today
    asof = service_mod._india_now().date()
    cfg = replace(service_mod.strategy_config(req), allow_futures=False)
    expiry = pick_expiry(asof, cfg, ctx.mkt, service_mod._parse_day(req.get("expiry"), "expiry"))
    symbols = [service_mod._sym({"symbol": s}) for s in req.get("symbols")] if req.get("symbols") else None
    refresh = bool(req.get("refresh")) and bool(symbols)
    notes: list[str] = []
    job.stage = "ranking stocks from stored bhavcopy"
    rows, market, data, data_day, universe = shortlist_rows(ctx, asof, cfg, lcfg, symbols, notes)
    if not rows and symbols:                                       # no stored data at all: fetch the named stocks, IV rank unknown
        rows = [Row(s, None, 0.0, None, None, None, None, None, 0, 0) for s in symbols]       # type: ignore[arg-type]
        notes.append("No stored bhavcopy: there is no IV history, so IV rank is unknown (treated as neutral) for every stock.")
    if hasattr(client, "_stock_codes"):
        client._stock_codes = ctx.kotak_codes if source_id == "kotak-live" else ctx.breeze_codes
    budget = int(req.get("max_calls") or lcfg.max_calls)
    n_full = max(1, min(int(req.get("shortlist") or lcfg.shortlist), 120))
    want_quotes = bool(req.get("quote_all", lcfg.quote_all)) and not symbols and bool(data_day)
    quotes: dict[str, dict[str, Any]] = {}
    backoff: dict[str, float] = {"left": BACKOFF_BUDGET}
    quote_failed: dict[str, str] = {}
    stopped = ""
    unreached: list[str] = []

    def spent() -> int:
        return limiter.used_today - calls0

    deadline = t0 + float(req.get("max_seconds") or lcfg.max_seconds)
    stage_a_deadline = t0 + 0.6 * (deadline - t0)                  # pricing may use at most 60% of the time, the rest is for the full evaluations

    def room(need: int) -> Optional[str]:
        if _clock() > deadline:
            return "this scan's time limit was reached"
        if spent() + need > budget:
            return "this scan's call budget was reached"
        remaining_today = limiter.remaining_today
        if remaining_today is not None and remaining_today <= lcfg.reserve_calls + need:
            return f"the day's {provider} allowance was reached (a reserve is kept for single-stock use)"
        return None

    # ---- universe: the N most traded F&O stocks (default), or the whole market
    scope = str(req.get("scope") or "top_traded")
    if scope not in ("top_traded", "whole_market"):
        scope = "top_traded"
    if scope == "top_traded" and not symbols:
        pool = len(rows)
        rows = sorted(rows, key=lambda r: (-(r.opt_volume or 0), r.symbol))[:n_full]
        notes.append(f"Scope: the {len(rows)} most traded F&O stocks, ranked by option contracts traded in the last stored bhavcopy (of {pool} eligible). "
                     "These have the tightest option quotes. Choose Whole market to scan everything.")

    # ---- stage A: live prices (websocket first, REST for what is missing), then re-rank
    stage_a = "not run"
    price_info: dict[str, Any] = {"websocket": 0, "rest": 0, "websocket_status": "off"}
    if (want_quotes and data_day < asof) or refresh:
        job.stage, job.total, job.done = "reading live prices (websocket)", len(rows), 0
        ticks, wsinfo = ws_quotes(client, [r.symbol for r in rows], req, service_mod)
        quotes.update(ticks)
        price_info.update(websocket=len(ticks), websocket_status=wsinfo.get("status"), websocket_detail=wsinfo)
        if wsinfo.get("status", "").startswith(("discarded", "unavailable", "no ticks", "not available")):
            notes.append(f"Live websocket prices were not used ({wsinfo['status']}); prices were fetched one stock at a time instead.")
    if want_quotes:
        if data_day >= asof:
            stage_a = "skipped: the stored bhavcopy already is today's"
        else:
            todo = [r for r in rows if r.symbol not in quotes]
            if scope == "whole_market" and quotes and len(todo) > 40:          # the feed covered most: REST only fills a few gaps
                notes.append(f"{len(todo) - 40} stock(s) had no websocket tick and were ranked on their stored price; REST priced 40 of the gaps.")
                todo = todo[:40]
            unknown_equity_master = (
                source_id == "kotak-live"
                and "nse_cm" not in getattr(client, "_loaded_masters", set())
                and any(row.symbol not in getattr(client, "_stock_codes", {}) for row in todo)
            )
            unknown_option_master = source_id == "kotak-live" and "nse_fo" not in getattr(client, "_loaded_masters", set())
            evaluation_cost = getattr(client, "estimated_stage_b_calls", 3)
            reserve_estimate = len(todo) + int(unknown_equity_master) + n_full * evaluation_cost + int(unknown_option_master) + 10
            remaining_today = limiter.remaining_today
            if todo and (reserve_estimate > budget - spent()
                         or (remaining_today is not None and remaining_today < reserve_estimate + lcfg.reserve_calls)):
                stage_a = "skipped: the call budget or the day's allowance cannot cover a price for every stock plus the full evaluations"
                notes.append(f"Live prices were not fetched for every stock ({stage_a.split(': ', 1)[1]}); the ranking is the stored end-of-day one, "
                             f"and only the shortlisted stocks are live. Raise the call budget or lower the number of stocks to evaluate.")
            else:
                job.stage, job.total, job.done = "refreshing live prices stock by stock", len(todo), 0
                for i, row in enumerate(todo):
                    job.current, job.calls = row.symbol, spent()
                    if job.cancel.is_set():
                        stopped = "cancelled"
                        break
                    if _clock() > stage_a_deadline:
                        notes.append(f"Pricing stopped after {i} of {len(todo)} stocks because of the time limit ({int(deadline - t0)} s for the whole scan); the rest "
                                     f"were ranked on their stored end-of-day price. {provider} may be throttling: calls are paced to its documented limit.")
                        break
                    try:
                        q = client.get_stock_quote(row.symbol)
                        if q and q.get("ltp"):
                            quotes[row.symbol] = q
                    except MarketDataError as exc:
                        if _fatal(exc):
                            raise
                        if _rate_limited(exc):
                            _backoff(backoff)
                        quote_failed[row.symbol] = str(exc)[:160]
                        systemic = {k: v for k, v in quote_failed.items() if not per_symbol_problem(v)}
                        if not quotes and len(systemic) >= min(8, len(todo)):          # eight shared failures and not one price: stop spending calls, say why
                            first = next(iter(systemic.items()))
                            raise MarketDataError(f"{provider} returned no live price for the first {len(systemic)} stocks, so the scan stopped. "
                                                  f"First error ({first[0]}): {first[1]}")
                    job.done = i + 1
                # second pass: stocks the broker did not answer for a SHARED reason (empty or non-JSON body, gateway error) get one more try after a pause,
                # now that the pace has slowed. Per-symbol problems (unknown code, no data) are not retried.
                again = [r for r in todo if r.symbol in quote_failed and not per_symbol_problem(quote_failed[r.symbol])][:80]
                if again and not stopped and not job.cancel.is_set() and _clock() <= stage_a_deadline:
                    job.stage, job.total, job.done = f"retrying stocks {provider} did not answer", len(again), 0
                    _backoff(backoff)
                    for i, row in enumerate(again):
                        job.current, job.calls = row.symbol, spent()
                        if job.cancel.is_set() or room(2):
                            break
                        try:
                            q = client.get_stock_quote(row.symbol)
                            if q and q.get("ltp"):
                                quotes[row.symbol] = q
                                quote_failed.pop(row.symbol, None)
                        except MarketDataError as exc:
                            if _fatal(exc):
                                raise
                            quote_failed[row.symbol] = str(exc)[:160]
                        job.done = i + 1
                price_info["rest"] = len(quotes) - price_info["websocket"]
                stage_a = f"{len(quotes)} of {len(rows)} stocks priced live" + (
                    f" ({price_info['websocket']} by websocket, {price_info['rest']} by REST)" if price_info["websocket"] else "")
                if quotes and not stopped:
                    rows = rerank_with_live(rows, quotes, asof, cfg)
                    moved = sum(1 for r in rows[:n_full] if r.eod_rank and r.eod_rank > n_full)
                    if moved:
                        notes.append(f"Live prices moved {moved} stock(s) into the evaluated {n_full} that the end-of-day ranking would have missed.")
    elif refresh:
        stage_a = (f"refreshing named stocks ({price_info['websocket']} priced by websocket)" if price_info["websocket"] else "skipped: refreshing named stocks")
    rows_all = rows
    if quote_failed:                                               # a stock Breeze would not price is not worth four more calls: take the next best
        rows = [r for r in rows if r.symbol not in quote_failed]
        notes.append(f"{len(quote_failed)} stock(s) could not be priced live and were set aside; the next best were evaluated in their place.")
    rows = rows[:n_full] if not symbols else rows[:max(1, min(len(rows), n_full))]

    # ---- stage B: full live evaluation of the top of the live ranking
    job.total, job.done, job.stage = len(rows), 0, "evaluating the best stocks on live option chains"
    found: list[tuple[Any, Row, float, list[dict[str, Any]]]] = []
    failed: dict[str, str] = {}
    nothing = 0
    for i, row in enumerate(rows):
        if stopped:
            unreached = [r.symbol for r in rows[i:]]
            break
        job.current, job.calls = row.symbol, spent()
        if job.cancel.is_set():
            stopped, unreached = "cancelled", [r.symbol for r in rows[i:]]
            break
        cached = quotes.get(row.symbol)
        estimate = getattr(client, "estimated_evaluation_calls", None)
        need = estimate(bool(cached)) if callable(estimate) else (3 if cached else 4)
        why = room(need)
        if why:
            stopped, unreached = why, [r.symbol for r in rows[i:]]
            break
        hist = data.get(row.symbol, [])
        try:
            try:
                res, spot, problem = _evaluate_stock(ctx, client, row, hist, asof, expiry, cfg, lcfg, service_mod, cached)
            except MarketDataError as exc:
                if _fatal(exc):
                    raise
                if _rate_limited(exc) and backoff.get("left", BACKOFF_BUDGET) > 0:
                    _backoff(backoff)
                    res, spot, problem = _evaluate_stock(ctx, client, row, hist, asof, expiry, cfg, lcfg, service_mod, cached)
                else:
                    raise
        except MarketDataError as exc:
            if _fatal(exc):
                raise                                              # every later call would fail the same way: stop and say why
            failed[row.symbol] = str(exc)[:160]
            job.done = i + 1
            continue
        job.done = i + 1
        if problem:
            failed[row.symbol] = problem
        elif res is None or not res.suggestions:
            nothing += 1
        else:
            best, rest = res.suggestions[0], res.suggestions[1:]
            found.append((best, row, spot, [{"name": s.structure.name, "score": round(s.score, 1)} for s in rest]))
    job.calls = spent()
    found.sort(key=lambda t: (-t[0].score, t[0].symbol))
    ideas = []
    for rank, (sug, row, spot, alts) in enumerate(found[:int(req.get("top_n") or lcfg.top_n)], 1):
        d = service_mod.suggestion_payload(sug, ctx, spot, source_id)
        g = sug.regime
        d["scan"] = {"rank": rank, "bias": g.get("trend"), "alternatives": alts,
                     "shortlist_score": round(row.score, 1) if getattr(row, "regime", None) else None,
                     "shortlist_parts": row.parts or None, "buildup": row.buildup,
                     "pcr": round(row.pcr, 2) if row.pcr is not None else None,
                     "live_chg_pct": round(100 * row.live_chg, 2) if row.live_chg is not None else None,
                     "eod_rank": row.eod_rank, "live_rank": (rows_all.index(row) + 1) if row in rows_all else None}
        ideas.append(d)
    notes += [f"Hybrid scan. Live from {provider}: prices" + (" (every stock)" if quotes else " (evaluated stocks)") + ", daily candles, option chains with bid/ask, "
              "and the ATM IV that is ranked. End-of-day from stored bhavcopy: the universe, daily history, the one-year IV history behind IV rank, "
              "and futures/open-interest build-up (last session).",
              "Futures are not offered here and open interest is the chain snapshot plus last session's build-up."]
    if stopped:
        notes.append(f"The scan stopped early: {stopped}. {len(unreached)} stock(s) were not evaluated: {', '.join(unreached[:12])}"
                     + ("…" if len(unreached) > 12 else "") + ".")
    note = "" if ideas else (f"{nothing} stock(s) were evaluated live and none produced a trade that passed the filters." if nothing else
                             "No stock produced a trade. See the stocks that failed.")
    return {"mode": "scan", "source": source_id, "provider": provider, "asof": asof.isoformat(), "expiry": expiry.isoformat(), "issue": None, "note": note,
            "data_notes": notes, "universe": universe, "eligible": len(rows_all), "shortlisted": len(rows), "fetched": len(rows) - len(failed) - len(unreached),
            "nothing_passed": nothing, "failed": failed, "not_reached": unreached, "stopped": stopped or None, "refresh": refresh,
            "stage_a": stage_a, "priced_live": len(quotes), "quote_failed": quote_failed, "scope": scope, "price_source": price_info,
            "quote_failed_summary": summarise_failures(quote_failed), "failed_summary": summarise_failures(failed), "app_version": service_mod.APP_VERSION,
            "pacing": limiter.stats() if hasattr(limiter, "stats") else None,
            "ranking_day": data_day.isoformat() if data_day else None, "skipped": {}, "market": market,
            "top_shortlist": [{"symbol": r.symbol, "score": round(r.score, 1), "bias": r.regime.trend} for r in rows[:10] if getattr(r, "regime", None)],
            "ideas": ideas, "api_calls": job.calls, "calls_remaining_today": limiter.remaining_today, "elapsed_s": round(_clock() - t0, 1),
            "config": {"risk_budget": cfg.risk_budget, "min_score": cfg.min_score, "shortlist": len(rows), "max_calls": budget}}

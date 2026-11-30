import datetime as dt
import math
import tempfile
import threading
import time

try:
    from .test_scanner import build_market, MKT
except ImportError:
    from test_scanner import build_market, MKT

from fno import greeks as bs
from fno import live_scan, service
from fno.breeze_market import MarketDataError, RateLimiter
from fno.demo_data import make_synthetic_bars
from fno.summary import SummaryIndex

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
SEEDS = {"AAA": (11, 3000.0), "BBB": (12, 1500.0), "CCC": (13, 800.0), "DDD": (14, 2000.0), "EEE": (15, 600.0), "FFF": (16, 1200.0)}
_CACHE: dict = {}


def market():
    if "m" not in _CACHE:
        ctx = build_market(6)
        SummaryIndex(ctx.store, MKT).build()
        _CACHE["m"] = ctx
    return _CACHE["m"]


def bars_for(sym):
    seed, s0 = SEEDS.get(sym, (31, 1000.0))
    return make_synthetic_bars(400, seed=seed, s0=s0)


class FakeBreeze:
    """Stands in for BreezeMarketClient: serves synthetic prices and a Black-Scholes chain, and counts calls the way the real one does
    (quote 1, daily candles 1, option chain 2)."""

    def __init__(self, fail=None, fatal=None, slow=0.0, today=None, moves=None):
        self.limiter = RateLimiter(10 ** 6, 10 ** 6)
        self.fail, self.fatal, self.slow = fail or {}, fatal, slow
        self.seen: list[str] = []
        self.today = today
        self.moves = moves or {}                                   # symbol -> live price as a multiple of the last stored close
        self.kinds: list[str] = []

    def _px(self, sym):
        return round(bars_for(sym)[-1]["close"] * self.moves.get(sym, 1.004), 2)

    def _t(self, sym):
        self.limiter.acquire()
        if self.slow:
            time.sleep(self.slow)
        if self.fatal:
            raise MarketDataError(self.fatal)
        if sym in self.fail:
            raise MarketDataError(self.fail[sym])

    def get_stock_quote(self, sym):
        self.seen.append(sym)
        self.kinds.append("quote")
        self._t(sym)
        last = bars_for(sym)[-1]["close"]
        px = self._px(sym)
        return {"ltp": px, "open": last, "high": max(px, last) * 1.002, "low": min(px, last) * 0.998, "timestamp": "now"}

    def get_daily_bars(self, sym, a, b):
        self.kinds.append("daily")
        self._t(sym)
        return [{"datetime": f"{x['date']}T00:00:00.000Z", "open": x["open"], "high": x["high"], "low": x["low"], "close": x["close"]}
                for x in bars_for(sym)]

    def get_option_chain_records(self, sym, expiry_str):
        self.kinds.append("chain")
        self._t(sym)
        self.limiter.acquire()
        exp = dt.date.fromisoformat(expiry_str[:10])
        spot = self._px(sym)
        T = max((exp - self.today).days, 1) / 365.0
        step = 10 ** max(0, int(math.log10(spot)) - 2)
        out = []
        k = round(spot * 0.75 / step) * step
        while k <= spot * 1.25:
            for right, kind in (("call", "CE"), ("put", "PE")):
                iv = 0.28 * (1 + (-0.5) * math.log(k / spot) + 1.5 * math.log(k / spot) ** 2)
                px = max(bs.bs_price(spot, k, T, MKT.risk_free, 0.0, iv, kind), 0.05)
                out.append({"strike_price": k, "right": right, "ltp": round(px, 2), "best_bid_price": round(px * 0.99, 2),
                            "best_offer_price": round(px * 1.01 + 0.05, 2), "open_interest": 5000, "total_quantity_traded": 300})
            k += step
        return out


def setup(monkeypatch_today=True):
    ctx = market()
    ctx.daily_cache.clear()                                         # per-day candle cache and code cache must not leak between tests
    ctx.breeze_codes.clear()
    today = ctx.store.dates()[-1] + dt.timedelta(days=1)
    service._india_now = lambda: dt.datetime.combine(today, dt.time(11, 0), tzinfo=IST)
    return ctx, today


def run(req=None, client=None, lcfg=None):
    ctx, today = setup()
    client = client or FakeBreeze(today=today)
    client.today = today
    job = live_scan.LiveScanJob("t")
    out = live_scan.run_live_scan(ctx, dict({"min_score": 0, "scope": "whole_market"}, **(req or {})), client, job, service, lcfg or live_scan.LiveScanConfig(reserve_calls=0))
    return out, client, job


# ---------------------------------------------------------------- rate limiter
def test_rate_limiter_waits_when_the_minute_is_full_and_refuses_when_the_day_is_spent():
    now = [0.0]
    slept: list[float] = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    rl = RateLimiter(per_minute=3, per_day=5, clock=lambda: now[0], sleep=sleep, today=lambda: "2026-11-26")
    for _ in range(3):
        rl.acquire()
    assert not slept
    rl.acquire()                                                   # the 4th call inside a minute must wait for the first to age out
    assert slept and 59.9 < sum(slept) < 61
    rl.acquire()
    assert rl.used_today == 5 and rl.remaining_today == 0
    try:
        rl.acquire()
        raise AssertionError("expected the daily limit to refuse")
    except MarketDataError as e:
        assert "daily limit" in str(e)


def test_rate_limiter_remembers_the_days_count_across_restarts_and_resets_on_a_new_day():
    p = tempfile.mkdtemp() + "/usage.json"
    day = ["2026-11-26"]
    a = RateLimiter(100, 1000, sleep=lambda s: None, today=lambda: day[0], state_path=p)
    for _ in range(7):
        a.acquire()
    b = RateLimiter(100, 1000, sleep=lambda s: None, today=lambda: day[0], state_path=p)
    assert b.used_today == 7
    day[0] = "2026-11-27"
    assert b.used_today == 0


# ---------------------------------------------------------------- whole-market live scan
def test_stage_a_prices_every_stock_live_then_only_the_best_are_evaluated_in_full():
    out, client, job = run({"shortlist": 3, "top_n": 5})
    assert out["source"] == "breeze-live" and out["mode"] == "scan"
    assert out["eligible"] == 6 and out["priced_live"] == 6 and out["shortlisted"] == 3 and len(set(client.seen)) == 6      # every eligible stock priced
    assert client.kinds.count("quote") == 6 and client.kinds.count("daily") == 3 and client.kinds.count("chain") == 3       # full evaluation: 3 stocks
    assert out["api_calls"] == 6 + 3 * 3 == client.limiter.used_today                                                       # the stage-A quote is reused, not refetched
    assert out["stage_a"] == "6 of 6 stocks priced live" and out["ranking_day"] == market().store.dates()[-1].isoformat()
    assert out["failed"] == {} and out["stopped"] is None
    ideas = out["ideas"]
    assert [i["score"] for i in ideas] == sorted((i["score"] for i in ideas), reverse=True)
    assert len({i["symbol"] for i in ideas}) == len(ideas)
    for i in ideas:
        assert i["source"] == "breeze-live" and i["structure"]["legs"] and i["win"]["managed"]["p_win"] is not None
        assert i["win"]["calibrated"]["lo"] <= i["win"]["calibrated"]["p"] <= i["win"]["calibrated"]["hi"]
        assert i["scan"]["rank"] >= 1 and abs(i["spot"] - bars_for(i["symbol"])[-1]["close"] * 1.004) < 0.02
        assert i["regime"]["adx"] is not None                                    # the regime was computed on daily candles
        assert i["scan"]["live_chg_pct"] is not None and i["scan"]["eod_rank"] and i["scan"]["live_rank"] <= 3
        assert i["regime"]["iv_rank"] is not None                                # one-year IV rank from the stored history, live IV ranked against it
    assert any("Hybrid scan" in n for n in out["data_notes"])


def test_without_stage_a_only_the_shortlist_is_touched_as_before():
    out, client, _ = run({"shortlist": 3, "quote_all": False})
    assert out["priced_live"] == 0 and len(set(client.seen)) == 3 and out["api_calls"] == 12 and out["stage_a"] == "not run"


def test_live_prices_re_rank_the_stored_end_of_day_ranking():
    from fno.scanner import rerank_with_live
    ctx, today = setup()
    rows = live_scan.shortlist_rows(ctx, today, service.strategy_config({}), live_scan.LiveScanConfig(), None, [])[0]
    eod = [r.symbol for r in rows]
    last = rows[-1].symbol
    quotes = {r.symbol: {"ltp": r.bars[-1]["close"] * 1.001, "open": r.bars[-1]["close"], "high": r.bars[-1]["close"] * 1.002, "low": r.bars[-1]["close"] * 0.999}
              for r in rows}
    quotes[last] = {"ltp": rows[-1].bars[-1]["close"] * 1.09, "open": rows[-1].bars[-1]["close"] * 1.05}             # a 9% gap up on the last-ranked stock
    quotes[rows[0].symbol] = {"ltp": rows[0].bars[-1]["close"] * 1.40}                                                # 40%: a probable split, left alone
    new = rerank_with_live(rows, quotes, today, service.strategy_config({}))
    by = {r.symbol: r for r in new}
    assert abs(by[last].live_chg - 0.09) < 1e-9 and by[last].regime.spot != rows[-1].regime.spot and by[last].bars[-1]["date"] == today
    assert by[rows[0].symbol].live_chg is None and by[rows[0].symbol].eod_rank == 1                                 # corporate-action guard
    assert [r.eod_rank for r in new if r.symbol == last] == [len(eod)] and sorted(r.symbol for r in new) == sorted(eod)
    assert [r.score for r in new] == sorted((r.score for r in new), reverse=True)


def test_stage_a_is_skipped_with_a_reason_when_the_budget_cannot_cover_it():
    out, client, _ = run({"shortlist": 3, "max_calls": 14})
    assert out["priced_live"] == 0 and out["stage_a"].startswith("skipped") and any("not fetched for every stock" in n for n in out["data_notes"])
    assert len(set(client.seen)) <= 3


def test_stage_a_is_skipped_when_the_stored_bhavcopy_already_is_todays():
    ctx = market()
    day = ctx.store.dates()[-1]
    service._india_now = lambda: dt.datetime.combine(day, dt.time(16, 0), tzinfo=IST)
    client = FakeBreeze(today=day)
    out = live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 2, "min_score": 0}, client, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
    assert out["stage_a"].startswith("skipped: the stored bhavcopy already is today") and out["priced_live"] == 0


def test_a_refresh_re_evaluates_only_the_named_stocks_and_skips_stage_a():
    out, client, _ = run({"symbols": ["AAA", "BBB"], "refresh": True, "shortlist": 2})
    assert out["refresh"] is True and set(client.seen) == {"AAA", "BBB"} and out["api_calls"] == 8 and out["priced_live"] == 0
    assert out["stage_a"] == "skipped: refreshing named stocks"


def test_the_single_stock_view_uses_the_same_hybrid_inputs_when_bhavcopy_is_stored():
    ctx, today = setup()
    fake = FakeBreeze(today=today)
    original = service._breeze_client_from_request
    service._breeze_client_from_request = lambda req: fake
    try:
        r = service.run_suggest(ctx, {"source": "breeze-live", "symbol": "AAA", "min_score": 0, "risk_budget": 500000})
    finally:
        service._breeze_client_from_request = original
    assert fake.kinds == ["quote", "daily", "chain"]                           # no 5-minute candles, no per-option history
    text = " ".join(r["data_notes"])
    assert "Hybrid data" in text and "5-minute" not in text
    assert r["regime"]["iv_rank"] is not None and r["regime"]["adx"] is not None
    assert r["source"] == "breeze-live"


def test_the_single_stock_view_falls_back_to_live_only_data_when_nothing_is_stored():
    empty = service.Context(tempfile.mkdtemp())
    assert service._hybrid_base(empty, "AAA") is None


def test_market_session_follows_regular_hours():
    mk = lambda d, h, m: dt.datetime(2026, 11, d, h, m, tzinfo=IST)           # 23 Nov 2026 is a Monday
    assert service.market_session(mk(23, 9, 14))["open"] is False and service.market_session(mk(23, 9, 15))["open"] is True
    assert service.market_session(mk(23, 15, 29))["open"] is True and service.market_session(mk(23, 15, 30))["open"] is False
    assert service.market_session(mk(28, 11, 0))["open"] is False and "holidays" in service.market_session(mk(23, 11, 0))["note"]


def test_live_scan_uses_daily_candles_with_todays_bar_set_to_the_live_price():
    ctx, today = setup()
    bars = bars_for("AAA")
    q = {"ltp": 3100.0, "open": 3050.0, "high": 3120.0, "low": 3040.0}
    merged = live_scan._merge_today(bars, q, today)
    assert merged[-1]["date"] == today and merged[-1]["close"] == 3100.0 and merged[-1]["high"] == 3120.0 and merged[-1]["low"] == 3040.0
    assert len(merged) == len([b for b in bars if b["date"] < today]) + 1
    again = live_scan._merge_today(merged, {"ltp": 3110.0}, today)               # re-running the same day replaces, never duplicates
    assert [b["date"] for b in again].count(today) == 1 and again[-1]["close"] == 3110.0


def test_one_failing_stock_is_reported_and_the_rest_continue():
    ctx, today = setup()
    first = live_scan.shortlist_rows(ctx, today, service.strategy_config({}), live_scan.LiveScanConfig(shortlist=3), None, [])[0]
    bad = first[0].symbol
    out, client, _ = run({"shortlist": 3, "quote_all": False}, FakeBreeze(fail={bad: "ICICI Breeze option-chain failed: no data"}))
    assert list(out["failed"]) == [bad] and "no data" in out["failed"][bad]
    assert out["fetched"] == 2 and out["shortlisted"] == 3


def test_an_authentication_failure_stops_the_scan_instead_of_failing_every_stock():
    ctx, today = setup()
    client = FakeBreeze(fatal="Breeze says the session token has expired.")
    try:
        run({"shortlist": 4}, client)
        raise AssertionError("expected the scan to stop")
    except MarketDataError as e:
        assert "expired" in str(e)
    assert len(client.seen) == 1                                                  # one attempt, not one per stock


def test_the_call_budget_stops_the_scan_early_and_names_what_was_not_fetched():
    out, client, _ = run({"shortlist": 5, "max_calls": 9})
    assert out["api_calls"] <= 9 and out["stopped"] and "budget" in out["stopped"]
    assert out["fetched"] == 2 and len(out["not_reached"]) == 3
    assert any("stopped early" in n for n in out["data_notes"])


def test_the_days_reserve_is_never_spent():
    ctx, today = setup()
    client = FakeBreeze(today=today)
    client.limiter = RateLimiter(10 ** 6, 100)
    out, _, _ = run({"shortlist": 6, "max_calls": 500}, client, live_scan.LiveScanConfig(reserve_calls=80))
    assert client.limiter.remaining_today >= 80 - 5 and out["stopped"] and "allowance" in out["stopped"]


def test_without_stored_bhavcopy_the_scan_needs_named_stocks_and_says_iv_rank_is_unknown():
    empty = service.Context(tempfile.mkdtemp())
    today = dt.date(2026, 11, 26)
    service._india_now = lambda: dt.datetime.combine(today, dt.time(11, 0), tzinfo=IST)
    try:
        live_scan.run_live_scan(empty, {}, FakeBreeze(today=today), live_scan.LiveScanJob("t"), service)
        raise AssertionError("expected a request for a universe")
    except ValueError as e:
        assert "bhavcopy" in str(e)
    out = live_scan.run_live_scan(empty, {"symbols": ["AAA"], "min_score": 0}, FakeBreeze(today=today), live_scan.LiveScanJob("t"), service)
    assert out["shortlisted"] == 1 and any("IV rank is unknown" in n for n in out["data_notes"])


def test_naming_stocks_bypasses_the_ranking_and_reports_names_it_cannot_use():
    out, client, _ = run({"symbols": ["BBB", "NOPE"]})
    assert set(client.seen) == {"BBB"} and any("NOPE" in n for n in out["data_notes"])


# ---------------------------------------------------------------- job manager
def test_only_one_scan_runs_at_a_time_and_it_can_be_cancelled():
    ctx, today = setup()
    client = FakeBreeze(slow=0.15, today=today)
    mgr = live_scan.LiveScanManager()

    def work(job):
        return live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 6, "min_score": 0}, client, job, service, live_scan.LiveScanConfig(reserve_calls=0))

    job, started = mgr.start(work)
    again, started2 = mgr.start(work)
    assert started and not started2 and again.id == job.id
    time.sleep(0.5)
    job.cancel.set()
    for _ in range(100):
        if job.state not in ("queued", "running"):
            break
        time.sleep(0.1)
    assert job.state == "cancelled" and job.result["stopped"] == "cancelled" and job.result["not_reached"]
    nxt, started3 = mgr.start(lambda j: {"ok": True})
    assert started3 and nxt.id != job.id


def test_a_failed_scan_reports_the_reason_and_frees_the_slot():
    ctx, today = setup()
    mgr = live_scan.LiveScanManager()
    job, _ = mgr.start(lambda j: live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 2}, FakeBreeze(fatal="checksum mismatch", today=today), j, service))
    for _ in range(100):
        if job.state not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert job.state == "error" and "checksum" in job.error
    assert mgr.running() is None


def test_service_endpoints_start_poll_and_never_keep_credentials():
    ctx, today = setup()
    fake = FakeBreeze(today=today)
    original = service._breeze_client_from_request
    service._breeze_client_from_request = lambda req: fake
    try:
        r = service.live_scan_start(ctx, {"api_key": "K", "api_secret": "S", "session_token": "T", "shortlist": 2, "min_score": 0})
        assert r["started"] and r["job"]
        for _ in range(200):
            st = service.live_scan_status(ctx, {"id": r["job"]})
            if st["state"] not in ("queued", "running"):
                break
            time.sleep(0.05)
        assert st["state"] == "done" and st["result"]["shortlisted"] == 2
        text = repr(st)
        assert "api_secret" not in text and "session_token" not in text and "'K'" not in text and "'T'" not in text
    finally:
        service._breeze_client_from_request = original
    try:
        service.live_scan_status(ctx, {"id": "nope"})
        raise AssertionError("expected an error")
    except service.ServiceError:
        pass


# ---------------------------------------------------------------- hybrid single stock: degrade to end-of-day instead of failing
def _suggest_with(fake, symbol="AAA"):
    ctx, today = setup()
    fake.today = today
    original = service._breeze_client_from_request
    service._breeze_client_from_request = lambda req: fake
    try:
        return service.run_suggest(ctx, {"source": "breeze-live", "symbol": symbol, "min_score": 0, "risk_budget": 500000})
    finally:
        service._breeze_client_from_request = original


def test_when_live_breeze_fails_for_a_symbol_hybrid_falls_back_to_end_of_day_and_says_so():
    out = _suggest_with(FakeBreeze(fail={"AAA": "ICICI Breeze quote for AAA request failed (Exception: Service unavailable)."}))
    assert out["source"] == "bhavcopy" and out["live_fallback"]["requested_source"] == "breeze-live" and "Service unavailable" in out["live_fallback"]["reason"]
    assert out["data_notes"][0].startswith("LIVE DATA UNAVAILABLE for AAA") and "END-OF-DAY" in out["data_notes"][0]
    assert all(s["warnings"][0].startswith("End-of-day data") for s in out["suggestions"])


def test_authentication_failures_do_not_fall_back_because_the_user_must_fix_them():
    for text in ("Breeze says the session token has expired.", "ICICI Breeze rejected the request checksum.", "The ICICI Breeze daily limit of 5000 calls is used up."):
        try:
            _suggest_with(FakeBreeze(fatal=text))
        except service.UpstreamServiceError as e:
            assert text.split(".")[0][:25] in str(e)
        else:
            raise AssertionError("expected the error to reach the user: " + text)


def test_no_fallback_when_nothing_is_stored_for_the_symbol():
    empty = service.Context(tempfile.mkdtemp())
    today = dt.date(2026, 11, 26)
    service._india_now = lambda: dt.datetime.combine(today, dt.time(11, 0), tzinfo=IST)
    fake = FakeBreeze(fail={"AAA": "Service unavailable"}, today=today)
    original = service._breeze_client_from_request
    service._breeze_client_from_request = lambda req: fake
    try:
        service.run_suggest(empty, {"source": "breeze-live", "symbol": "AAA"})
        raise AssertionError("expected an error")
    except service.UpstreamServiceError:
        pass
    finally:
        service._breeze_client_from_request = original


def test_stage_a_stops_early_with_the_real_reason_when_no_stock_can_be_priced():
    msg = "ICICI Breeze quote request failed (Exception: Service unavailable)."
    client = FakeBreeze(fail={s: msg for s in SEEDS})
    try:
        run({"shortlist": 3}, client)
        raise AssertionError("expected the scan to stop")
    except MarketDataError as e:
        assert "no live price" in str(e) and "Service unavailable" in str(e)
    assert len(client.seen) == min(8, len(SEEDS))                                  # at most eight attempts, not one per stock of the whole market


def test_stocks_that_cannot_be_priced_are_listed_with_their_reason_and_ranked_on_their_stored_price():
    ctx, today = setup()
    rows = live_scan.shortlist_rows(ctx, today, service.strategy_config({}), live_scan.LiveScanConfig(), None, [])[0]
    bad = rows[-1].symbol
    out, client, _ = run({"shortlist": 3}, FakeBreeze(fail={bad: "ICICI Breeze quote request failed (Exception: No data)."}))
    assert list(out["quote_failed"]) == [bad] and "No data" in out["quote_failed"][bad] and out["priced_live"] == 5


# ---------------------------------------------------------------- the REAL Breeze client against a fake SDK, whole-market
import sys
from types import SimpleNamespace
from unittest.mock import patch

from fno.breeze_market import BreezeFatalError, BreezeMarketClient


class SdkBreeze:
    """Mimics the Breeze SDK's behaviour: dict responses, and a bare Exception for API errors."""
    boom: dict = {}                                                  # stock code -> message raised by get_quotes
    names: list = []                                                 # symbols looked up with get_names

    def __init__(self, api_key):
        self.today = None

    def generate_session(self, api_secret, session_token):
        pass

    def get_names(self, exchange_code, stock_code):
        self.names.append(stock_code)
        return {"isec_stock_code": stock_code}

    def get_quotes(self, **kw):
        code = kw["stock_code"]
        if code in self.boom:
            raise Exception(self.boom[code])
        last = bars_for(code)[-1]["close"]
        px = round(last * 1.004, 2)
        return {"Success": [{"ltp": str(px), "open": str(last), "high": str(px * 1.002), "low": str(last * 0.998), "last_traded_time": "now"}]}

    def get_historical_data_v2(self, **kw):
        return {"Success": [{"datetime": f"{b['date']}T00:00:00.000Z", "open": str(b["open"]), "high": str(b["high"]), "low": str(b["low"]),
                             "close": str(b["close"])} for b in bars_for(kw["stock_code"])]}

    def get_option_chain_quotes(self, **kw):
        code, right = kw["stock_code"], kw["right"]
        exp = dt.date.fromisoformat(kw["expiry_date"][:10])
        spot = bars_for(code)[-1]["close"] * 1.004
        T = max((exp - self.today).days, 1) / 365.0
        step = 10 ** max(0, int(math.log10(spot)) - 2)
        rows, k = [], round(spot * 0.75 / step) * step
        while k <= spot * 1.25:
            kind = "CE" if right == "call" else "PE"
            iv = 0.28 * (1 + (-0.5) * math.log(k / spot) + 1.5 * math.log(k / spot) ** 2)
            px = max(bs.bs_price(spot, k, T, MKT.risk_free, 0.0, iv, kind), 0.05)
            rows.append({"strike_price": str(k), "right": right, "ltp": str(round(px, 2)), "best_bid_price": str(round(px * 0.99, 2)),
                         "best_offer_price": str(round(px * 1.01 + 0.05, 2)), "open_interest": "5000", "total_quantity_traded": "300"})
            k += step
        return {"Success": rows}


def fast_limiter(min_interval=0.0, per_minute=10 ** 6, per_day=10 ** 6):
    now = [0.0]

    def sleep(sec):
        now[0] += sec

    return RateLimiter(per_minute, per_day, clock=lambda: now[0], sleep=sleep, today=lambda: "2026-11-27", min_interval=min_interval)


def real_client(boom, today):
    cls = type("Sdk", (SdkBreeze,), {"boom": boom, "names": []})
    original_init = cls.__init__
    cls.__init__ = lambda self, api_key: (original_init(self, api_key), setattr(self, "today", today))[0]
    c = BreezeMarketClient("key-1234", "S3cr3tValue99", "session-abcd")
    c._sleep = lambda s: None
    c.retry_delays = (0.0, 0.0)
    c.limiter = fast_limiter()
    return c, patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=cls)})


def _no_sleep():
    original = live_scan._sleep
    slept: list[float] = []
    live_scan._sleep = slept.append
    return original, slept


def test_the_reported_message_no_longer_stops_a_whole_market_scan():
    """Regression: one stock failing with an ordinary Breeze error produced 'quote request failed (Exception); check the symbol, session, and API
    availability', and because that advice contains the word session the scan treated it as a dead session and aborted every stock."""
    from fno.live_scan import _fatal
    assert not _fatal(MarketDataError("ICICI Breeze quote request failed (Exception); check the symbol, session, and API availability."))
    ctx, today = setup()
    client, sdk = real_client({"CCC": "Server Error 500", "EEE": "Rate limit exceeded"}, today)
    original, slept = _no_sleep()
    try:
        with sdk:
            out = live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3, "min_score": 0}, client, live_scan.LiveScanJob("t"), service,
                                          live_scan.LiveScanConfig(reserve_calls=0))
    finally:
        live_scan._sleep = original
    assert slept == [20.0, 20.0] and sum(slept) <= live_scan.BACKOFF_BUDGET        # a pause after the rate-limit answer and one before the second pass, not a stall
    assert out["fetched"] == 3 and not set(out["failed"]) & {"CCC", "EEE"} and any("set aside" in n for n in out["data_notes"])   # next best took their place
    assert set(out["quote_failed"]) == {"CCC", "EEE"} and "Server Error 500" in out["quote_failed"]["CCC"] and "Rate limit exceeded" in out["quote_failed"]["EEE"]
    assert out["priced_live"] == 4 and out["stage_a"] == "4 of 6 stocks priced live" and out["stopped"] is None      # the scan went on
    assert "S3cr3tValue99" not in repr(out)


def test_a_dead_session_still_stops_the_scan_with_a_clear_message():
    ctx, today = setup()
    client, sdk = real_client({s: "Invalid session token" for s in SEEDS}, today)
    with sdk:
        try:
            live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3}, client, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
            raise AssertionError("expected the scan to stop")
        except BreezeFatalError as e:
            assert "session token" in str(e).casefold()


def test_an_ordinary_sdk_failure_for_one_symbol_falls_back_to_end_of_day_in_the_single_stock_view():
    ctx, today = setup()
    client, sdk = real_client({"AAA": "Server Error 500"}, today)
    original = service._breeze_client_from_request
    service._breeze_client_from_request = lambda req: client
    try:
        with sdk:
            out = service.run_suggest(ctx, {"source": "breeze-live", "symbol": "AAA", "min_score": 0, "risk_budget": 500000})
    finally:
        service._breeze_client_from_request = original
    assert out["live_fallback"]["requested_source"] == "breeze-live" and "Server Error 500" in out["live_fallback"]["reason"] and out["source"] == "bhavcopy"


def test_errors_that_name_a_contract_are_not_mistaken_for_an_authentication_problem():
    from fno.live_scan import _fatal
    for text in ("ICICI Breeze option-chain request failed (Exception: Contract expired).", "ICICI Breeze could not map NSE symbol XYZ.",
                 "ICICI Breeze quote for ABC (Breeze code ABC) request failed (Exception: No data). Check that the symbol is valid for Breeze and that the API is available."):
        assert not _fatal(MarketDataError(text)), text
    for text in ("Breeze says the session token has expired.", "ICICI Breeze authentication failed.", "ICICI Breeze rejected the request checksum.",
                 "The ICICI Breeze daily limit of 5000 calls is used up."):
        assert _fatal(MarketDataError(text)), text


def test_a_persistent_rate_limit_costs_a_bounded_pause_not_an_hour():
    state = {"left": live_scan.BACKOFF_BUDGET}
    original, slept = _no_sleep()
    try:
        for _ in range(200):                                                      # a rate limit on every one of 200 stocks
            live_scan._backoff(state)
    finally:
        live_scan._sleep = original
    assert sum(slept) == live_scan.BACKOFF_BUDGET == 120.0 and len(slept) == 6 and state["left"] == 0


def test_per_symbol_problems_never_stop_a_scan_however_many_come_in_a_row():
    msg = "ICICI Breeze could not map NSE symbol {s}."
    client = FakeBreeze(fail={s: msg.format(s=s) for s in SEEDS})
    out, _, _ = run({"shortlist": 3}, client)                                       # every one of the six fails: the scan still completes and says why
    assert out["priced_live"] == 0 and out["ideas"] == [] and len(out["quote_failed"]) == 6 and out["stopped"] is None
    assert out["quote_failed_summary"] == [{"reason": "ICICI Breeze could not map NSE symbol X.", "count": 6, "examples": list(out["quote_failed"])[:4],
                                            "hint": "Breeze has no code for this symbol. Set BREEZE_STOCK_CODES=SYMBOL=CODE if you know it."}]
    assert out["app_version"] == service.APP_VERSION


def test_failure_summaries_group_by_reason_with_the_symbol_removed():
    g = live_scan.summarise_failures({"ABC": "ICICI Breeze quote for ABC (Breeze code ABC) request failed (Exception: Server Error 500).",
                                      "XYZ": "ICICI Breeze quote for XYZ (Breeze code XYZ1) request failed (Exception: Server Error 500).",
                                      "QQQ": "ICICI Breeze could not map NSE symbol QQQ."})
    assert [(x["count"], x["examples"]) for x in g] == [(2, ["ABC", "XYZ"]), (1, ["QQQ"])] and "Server Error 500" in g[0]["reason"]
    assert live_scan.per_symbol_problem("ICICI Breeze could not map NSE symbol X.") and not live_scan.per_symbol_problem("Service unavailable")


def test_symbol_to_code_lookups_are_kept_across_scans_so_a_repeat_scan_makes_none():
    ctx, today = setup()
    ctx.breeze_codes.clear()
    first, sdk1 = real_client({}, today)
    with sdk1:
        live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 2, "min_score": 0}, first, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
        looked_up = list(first._connect().names)
    second, sdk2 = real_client({}, today)
    with sdk2:
        live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 2, "min_score": 0}, second, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
        again = list(second._connect().names)
    assert len(looked_up) >= 6 and again == []                                       # six stocks priced the first time, nothing looked up the second


def test_the_job_status_names_the_app_version_so_a_report_can_be_matched_to_a_build():
    ctx, today = setup()
    fake = FakeBreeze(today=today)
    original = service._breeze_client_from_request
    service._breeze_client_from_request = lambda req: fake
    try:
        r = service.live_scan_start(ctx, {"shortlist": 2, "min_score": 0})
        for _ in range(200):
            st = service.live_scan_status(ctx, {"id": r["job"]})
            if st["state"] not in ("queued", "running"):
                break
            time.sleep(0.05)
    finally:
        service._breeze_client_from_request = original
    assert st["app_version"] == service.APP_VERSION and st["app_version_date"] == service.APP_VERSION_DATE and st["result"]["app_version"] == service.APP_VERSION


# ---------------------------------------------------------------- empty / non-JSON answers from Breeze (throttling)
NON_JSON = "Error in get_quotes(): Expecting value: line 1 column 1 (char 0)"


def test_the_non_json_answer_breeze_gives_when_throttling_is_treated_as_transient_and_explained():
    from fno.breeze_market import _transient, _request_failure
    assert _transient(Exception(NON_JSON)) and not _transient(Exception("Stock code is invalid"))
    msg = str(_request_failure("quote for BEL (Breeze code BHAELE)", Exception(NON_JSON)))
    assert "Expecting value" in msg and "throttling" in msg and not live_scan._fatal(MarketDataError(msg))


class ThrottledSdk(SdkBreeze):
    """get_quotes answers with the SDK's JSON-parse error for a stock's first `fail_first` calls, then recovers."""
    fail_first: dict = {}
    counts: dict = {}

    def get_quotes(self, **kw):
        code = kw["stock_code"]
        n = self.counts[code] = self.counts.get(code, 0) + 1
        if n <= self.fail_first.get(code, 0):
            raise Exception(NON_JSON)
        return super().get_quotes(**kw)


def throttled_client(fail_first, today, retries=()):
    cls = type("T", (ThrottledSdk,), {"fail_first": fail_first, "counts": {}, "names": [], "boom": {}})
    original_init = cls.__init__
    cls.__init__ = lambda self, api_key: (original_init(self, api_key), setattr(self, "today", today))[0]
    c = BreezeMarketClient("key-1234", "S3cr3tValue99", "session-abcd")
    c._sleep = lambda s: None
    c.retry_delays = retries
    c.limiter = fast_limiter()
    return c, patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=cls)}), cls


def test_stocks_breeze_did_not_answer_get_a_second_pass_and_most_recover():
    ctx, today = setup()
    client, sdk, cls = throttled_client({"BBB": 1, "DDD": 1, "FFF": 99}, today)                # BBB, DDD recover on the 2nd try; FFF never does
    original, slept = _no_sleep()
    try:
        with sdk:
            out = live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3, "min_score": 0}, client, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
    finally:
        live_scan._sleep = original
    assert out["priced_live"] == 5 and list(out["quote_failed"]) == ["FFF"] and cls.counts["BBB"] == 2 and cls.counts["FFF"] == 2     # one retry each, no more
    assert out["quote_failed_summary"][0]["hint"].startswith("Breeze sent an empty or non-JSON page") and out["pacing"]["base_interval"] == 0.0


def test_the_client_retries_a_non_json_answer_and_slows_the_pace():
    ctx, today = setup()
    client, sdk, cls = throttled_client({"AAA": 2}, today, retries=(0.0, 0.0))
    client.limiter = fast_limiter(min_interval=0.2)
    with sdk:
        quote = client.get_stock_quote("AAA")
    assert quote["ltp"] > 0 and cls.counts["AAA"] == 3 and client.limiter.penalties == 2 and client.limiter.min_interval == 2.0


# ---------------------------------------------------------------- pacing
def test_calls_are_spaced_evenly_instead_of_in_a_burst():
    now = [0.0]
    slept: list[float] = []

    def sleep(sec):
        slept.append(sec)
        now[0] += sec

    rl = RateLimiter(per_minute=75, per_day=5000, clock=lambda: now[0], sleep=sleep, today=lambda: "2026-11-27", min_interval=0.8)
    stamps = []
    for _ in range(10):
        rl.acquire()
        stamps.append(now[0])
    assert all(abs((b - a) - 0.8) < 0.02 for a, b in zip(stamps, stamps[1:]))                    # 10 calls take about 7.2 s, not 0 s
    burst = RateLimiter(per_minute=75, per_day=5000, clock=lambda: now[0], sleep=sleep, today=lambda: "2026-11-27")
    before = len(slept)
    for _ in range(10):
        burst.acquire()
    assert len(slept) == before                                                                  # without a gap the old behaviour is unchanged


def test_the_gap_doubles_when_breeze_answers_badly_and_eases_after_a_run_of_good_calls():
    rl = RateLimiter(75, 5000, min_interval=0.8, sleep=lambda s: None)
    rl.penalize()
    assert rl.min_interval == 1.6 and rl.penalties == 1
    for _ in range(10):
        rl.penalize()
    assert rl.min_interval == 4.0                                                                # capped
    for _ in range(25):
        rl.succeeded()
    assert rl.min_interval == 2.0
    for _ in range(100):
        rl.succeeded()
    assert rl.min_interval == 0.8 and rl.stats()["base_interval"] == 0.8                         # never below the base


def test_the_default_pace_comes_from_the_calls_per_minute_unless_set():
    import os
    from fno.breeze_market import RateLimiter as RL
    with patch.dict(os.environ, {"BREEZE_CALLS_PER_MIN": "60"}, clear=False):
        os.environ.pop("BREEZE_MIN_INTERVAL", None)
        assert RL.from_env().base_interval == 1.0
        os.environ["BREEZE_MIN_INTERVAL"] = "2.5"
        assert RL.from_env().base_interval == 2.5


# ---------------------------------------------------------------- time limit
def _ticking_clock(step):
    t = [0.0]

    def clock():
        t[0] += step
        return t[0]
    return clock


def test_a_scan_that_runs_out_of_time_stops_gracefully_and_says_what_it_did_not_reach():
    original = live_scan._clock
    live_scan._clock = _ticking_clock(1.0)                                         # every look at the clock costs one second
    try:
        out, client, _ = run({"shortlist": 4, "max_seconds": 8})
    finally:
        live_scan._clock = original
    assert out["priced_live"] < 6 and any("time limit" in n for n in out["data_notes"])
    assert out["stopped"] and "time limit" in out["stopped"] and len(out["not_reached"]) >= 1
    assert out["elapsed_s"] > 0


def test_a_scan_with_enough_time_is_unaffected_by_the_limit():
    out, client, _ = run({"shortlist": 3})
    assert out["priced_live"] == 6 and out["stopped"] is None and not any("time limit" in n for n in out["data_notes"])
    assert live_scan.LiveScanConfig().max_seconds == 900.0


# ---------------------------------------------------------------- websocket prices, scope, candle cache
class FakeFeed:
    """Stands in for BreezeFeed."""

    def __init__(self, ticks, error=None):
        self.ticks, self.error, self.stopped = ticks, error, False

    def start(self, symbols):
        if self.error:
            raise MarketDataError(self.error)
        return {"subscribed": len(symbols), "skipped": {}}

    def wait(self, symbols, timeout=8.0, min_fraction=0.95, poll=0.25):
        return len(self.prices(symbols))

    def prices(self, symbols=None):
        return {s: dict(q) for s, q in self.ticks.items() if symbols is None or s in symbols}

    def stop(self):
        self.stopped = True


class WsFakeBreeze(FakeBreeze):
    ws_factor, ws_skip, ws_error = 1.004, (), None

    def feed(self):
        ticks = {}
        for i, s in enumerate(SEEDS):
            if s in self.ws_skip:
                continue
            px = round(bars_for(s)[-1]["close"] * self.ws_factor, 2)
            ticks[s] = {"ltp": px, "open": px, "high": px * 1.002, "low": px * 0.998, "ttv": 1e6 * (i + 1), "source": "websocket"}
        self.last_feed = FakeFeed(ticks, self.ws_error)
        return self.last_feed


def ws_run(req=None, **attrs):
    ctx, today = setup()
    client = WsFakeBreeze(today=today)
    for k, v in attrs.items():
        setattr(client, k, v)
    out, _, _ = run(dict({"use_ws_after_hours": True, "shortlist": 3}, **(req or {})), client)
    return out, client


def test_websocket_prices_replace_the_per_stock_quote_calls():
    out, client = ws_run()
    assert out["price_source"]["websocket"] == 6 and out["price_source"]["rest"] == 0 and out["price_source"]["websocket_status"] == "ok"
    assert out["stage_a"] == "6 of 6 stocks priced live (6 by websocket, 0 by REST)" and out["priced_live"] == 6
    assert client.kinds.count("quote") == 2                                     # only the two cross-check quotes, not six
    assert client.kinds.count("daily") == 3 and client.kinds.count("chain") == 3
    assert out["api_calls"] == 2 + 3 + 3 * 2                                    # 2 cross-checks + 3 daily + 3 stocks x (call chain + put chain): 11, not ~200
    assert client.last_feed.stopped and out["price_source"]["websocket_detail"]["check_max_diff_pct"] < 0.1


def test_a_websocket_price_that_disagrees_with_rest_discards_the_whole_feed():
    out, client = ws_run(ws_factor=1.10)                                        # 10% away from the REST quote
    assert out["price_source"]["websocket"] == 0 and out["price_source"]["websocket_status"].startswith("discarded")
    assert out["priced_live"] == 6 and out["price_source"]["rest"] == 6         # every stock was priced by REST instead
    assert any("websocket prices were not used" in n for n in out["data_notes"])


def test_a_feed_that_delivers_nothing_or_cannot_connect_falls_back_to_rest():
    out, client = ws_run(ws_skip=tuple(SEEDS))
    assert out["price_source"]["websocket_status"] == "no ticks arrived in time" and out["priced_live"] == 6 and out["price_source"]["rest"] == 6
    out, client = ws_run(ws_error="ICICI Breeze live feed could not connect (Exception: socket closed).")
    assert out["price_source"]["websocket_status"].startswith("unavailable") and out["priced_live"] == 6
    assert any("socket closed" in n for n in out["data_notes"])


def test_ticks_for_only_some_stocks_are_completed_by_rest():
    out, client = ws_run(ws_skip=("CCC", "EEE"))
    assert out["price_source"]["websocket"] == 4 and out["price_source"]["rest"] == 2 and out["priced_live"] == 6
    assert out["stage_a"] == "6 of 6 stocks priced live (4 by websocket, 2 by REST)"


def test_no_websocket_is_attempted_outside_market_hours_or_when_switched_off():
    ctx, today = setup()
    service._india_now = lambda: dt.datetime.combine(dt.date(2026, 11, 28), dt.time(11, 0), tzinfo=IST)       # a Saturday
    client = WsFakeBreeze(today=today)
    out = live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3, "min_score": 0}, client, live_scan.LiveScanJob("t"), service,
                                  live_scan.LiveScanConfig(reserve_calls=0))
    assert out["price_source"]["websocket_status"].startswith("skipped: market closed") and out["price_source"]["websocket"] == 0
    out, client = ws_run({"use_ws": False})
    assert out["price_source"]["websocket_status"] == "off" and out["priced_live"] == 6


def test_a_refresh_prices_the_named_stocks_by_websocket_and_reuses_those_prices():
    out, client = ws_run({"symbols": ["AAA", "BBB"], "refresh": True, "shortlist": 2})
    assert out["price_source"]["websocket"] == 2 and client.kinds.count("quote") == 2                  # the cross-check only
    assert client.kinds.count("daily") == 2 and client.kinds.count("chain") == 2                       # no per-stock quote in stage B
    assert out["stage_a"] == "refreshing named stocks (2 priced by websocket)"


def test_the_default_scope_scans_only_the_most_traded_stocks():
    ctx, today = setup()
    rows = live_scan.shortlist_rows(ctx, today, service.strategy_config({}), live_scan.LiveScanConfig(), None, [])[0]
    expected = [r.symbol for r in sorted(rows, key=lambda r: (-(r.opt_volume or 0), r.symbol))[:3]]
    client = FakeBreeze(today=today)
    out = live_scan.run_live_scan(ctx, {"shortlist": 3, "min_score": 0}, client, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
    assert out["scope"] == "top_traded" and out["eligible"] == 3 and set(client.seen) == set(expected)
    assert out["api_calls"] == 3 + 3 * 3 and any("most traded F&O stocks" in n for n in out["data_notes"])     # 3 quotes + 3 full evaluations, not 6 quotes
    whole = live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3, "min_score": 0}, FakeBreeze(today=today), live_scan.LiveScanJob("t"), service,
                                    live_scan.LiveScanConfig(reserve_calls=0))
    assert whole["scope"] == "whole_market" and whole["eligible"] == 6
    odd = live_scan.run_live_scan(ctx, {"scope": "nonsense", "shortlist": 3, "min_score": 0}, FakeBreeze(today=today), live_scan.LiveScanJob("t"), service,
                                  live_scan.LiveScanConfig(reserve_calls=0))
    assert odd["scope"] == "top_traded"                                                                        # an unknown scope falls back to the safe default


def test_completed_daily_candles_are_fetched_once_a_day_per_stock():
    ctx, today = setup()
    first = FakeBreeze(today=today)
    live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3, "min_score": 0}, first, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
    second = FakeBreeze(today=today)
    out = live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3, "min_score": 0}, second, live_scan.LiveScanJob("t"), service,
                                  live_scan.LiveScanConfig(reserve_calls=0))
    assert first.kinds.count("daily") == 3 and second.kinds.count("daily") == 0 and out["ideas"] is not None        # the repeat scan saved 3 calls
    assert all(k[1] == today for k in ctx.daily_cache)
    tomorrow = today + dt.timedelta(days=1)
    service._india_now = lambda: dt.datetime.combine(tomorrow, dt.time(11, 0), tzinfo=IST)
    third = FakeBreeze(today=tomorrow)
    live_scan.run_live_scan(ctx, {"scope": "whole_market", "shortlist": 3, "min_score": 0}, third, live_scan.LiveScanJob("t"), service, live_scan.LiveScanConfig(reserve_calls=0))
    assert third.kinds.count("daily") == 3 and all(k[1] == tomorrow for k in ctx.daily_cache)                      # a new day fetches again and drops yesterday's


def test_the_hosted_router_exposes_the_live_scan_start_status_and_cancel_routes():
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
    except ImportError:
        print("  (fastapi is not installed: the hosted-router live-scan test was skipped)")
        return
    from fno.api import Backend, build_router
    ctx, today = setup()
    fake = FakeBreeze(today=today)
    original = service._breeze_client_from_request
    service._breeze_client_from_request = lambda req: fake
    try:
        app = FastAPI()
        app.include_router(build_router(Backend(ctx), lambda: None, lambda: None))
        client = TestClient(app)
        r = client.post("/api/fno/live-scan/start", json={"scope": "whole_market", "shortlist": 2, "min_score": 0})
        assert r.status_code == 200 and r.json()["job"]
        for _ in range(200):
            st = client.get("/api/fno/live-scan/status", params={"id": r.json()["job"]}).json()
            if st["state"] not in ("queued", "running"):
                break
            time.sleep(0.05)
        assert st["state"] == "done" and st["result"]["shortlisted"] == 2 and st["app_version"] == service.APP_VERSION
        assert client.get("/api/fno/live-scan/status", params={"id": "nope"}).status_code == 400
        assert client.post("/api/fno/live-scan/cancel", json={"id": "nope"}).status_code == 400
        assert client.post("/api/fno/live-scan/start", json={"scope": "sideways"}).status_code == 400
    finally:
        service._breeze_client_from_request = original

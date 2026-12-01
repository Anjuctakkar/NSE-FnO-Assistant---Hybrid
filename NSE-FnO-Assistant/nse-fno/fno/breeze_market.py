"""Read-only ICICI Breeze cash quotes, option chains, and historical candles."""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional


class MarketDataError(Exception):
    """A user-actionable problem with the external market-data feed."""


class BreezeFatalError(MarketDataError):
    """A problem every further call would share: bad or expired session, wrong key or secret, failed checksum, the daily limit. A scan stops on
    this. An ordinary failure for one symbol (a code Breeze does not know, a hiccup) is a plain MarketDataError and only skips that symbol.
    Classified where the SDK's own message is first seen, never by searching our advice text for words like "session"."""


# Specific phrases only: a bare "session" or "expired" also appears in ordinary errors ("contract expired") and in our own advice text.
AUTH_HINTS = ("checksum", "session key", "session token", "invalid session", "session expired", "session has expired", "token expired",
              "token has expired", "invalid token", "api key", "public key", "consumer key", "kotak_neo_consumer_key",
              "invalid key", "forbidden", "authentication", "unauthori", "daily limit")


def is_auth_problem(text: str) -> bool:
    t = str(text).casefold()
    return any(h in t for h in AUTH_HINTS)


_IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class RateLimiter:
    """Breeze allows about 100 calls a minute and 5,000 a day per user (an older ICICI FAQ says 75 a minute: the default here is
    the safer 75; override with BREEZE_CALLS_PER_MIN / BREEZE_CALLS_PER_DAY). A whole-market scan makes hundreds of calls, so every
    call goes through this: it waits when the minute window is full, counts the day's calls (kept in a small file when one is
    configured, so a restart does not forget them) and refuses once the day's budget is spent. Time is injectable for tests."""

    def __init__(self, per_minute: int = 75, per_day: int = 5000, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, today: Optional[Callable[[], str]] = None,
                 state_path: Optional[Path] = None, min_interval: float = 0.0):
        """`min_interval` spaces calls evenly (seconds between two calls). A per-minute window alone lets 75 calls go out in a burst at the start of
        each minute, and Breeze's gateway answers a burst with empty, non-JSON bodies ("Expecting value: line 1 column 1"). The interval grows when
        that happens (penalize) and relaxes after a run of successes (succeeded)."""
        self.per_minute, self.per_day = max(1, int(per_minute)), max(1, int(per_day))
        self.base_interval = self.min_interval = max(0.0, float(min_interval))
        self.penalties, self._ok, self._last = 0, 0, float("-inf")
        self._clock, self._sleep = clock, sleep
        self._today = today or (lambda: dt.datetime.now(_IST).date().isoformat())
        self._stamps: deque[float] = deque()
        self._lock = threading.Lock()
        self._day, self._used = self._today(), 0
        self.state_path = Path(state_path) if state_path else None
        self._load()

    @classmethod
    def from_env(cls) -> "RateLimiter":
        def num(name: str, default: int) -> int:
            try:
                return max(1, int(os.environ.get(name, default)))
            except ValueError:
                return default
        per_min = num("BREEZE_CALLS_PER_MIN", 75)
        try:
            gap = max(0.0, float(os.environ.get("BREEZE_MIN_INTERVAL", 60.0 / per_min)))     # default: calls evenly spaced across the minute
        except ValueError:
            gap = 60.0 / per_min
        return cls(per_min, num("BREEZE_CALLS_PER_DAY", 5000), min_interval=gap)

    def penalize(self) -> None:
        """Breeze answered badly (empty or non-JSON body, rate-limit text): slow every later call down, doubling the gap up to 4 seconds."""
        with self._lock:
            self.min_interval = min(max(self.min_interval * 2.0, 1.0), 4.0)
            self.penalties += 1
            self._ok = 0

    def succeeded(self) -> None:
        """After 25 good calls in a row the gap eases back toward its base value."""
        with self._lock:
            self._ok += 1
            if self._ok >= 25 and self.min_interval > self.base_interval:
                self.min_interval = max(self.base_interval, self.min_interval / 2.0)
                self._ok = 0

    def stats(self) -> dict[str, Any]:
        return {"min_interval": round(self.min_interval, 2), "base_interval": round(self.base_interval, 2), "penalties": self.penalties,
                "per_minute": self.per_minute}

    def _load(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            if d.get("day") == self._day:
                self._used = int(d.get("used", 0))
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"day": self._day, "used": self._used}), encoding="utf-8")
        except OSError:
            pass

    def use_state_file(self, path: Path) -> None:
        with self._lock:
            self.state_path = Path(path)
            self._load()

    def _roll(self) -> None:
        today = self._today()
        if today != self._day:
            self._day, self._used = today, 0

    @property
    def used_today(self) -> int:
        with self._lock:
            self._roll()
            return self._used

    @property
    def remaining_today(self) -> int:
        return max(0, self.per_day - self.used_today)

    def acquire(self) -> None:
        """Block until a call may be made, then count it. Raises MarketDataError when the day's budget is spent."""
        while True:
            with self._lock:
                self._roll()
                if self._used >= self.per_day:
                    raise BreezeFatalError(f"The ICICI Breeze daily limit of {self.per_day} calls is used up. It resets tomorrow.")
                now = self._clock()
                while self._stamps and now - self._stamps[0] >= 60.0:
                    self._stamps.popleft()
                pace = self._last + self.min_interval - now
                if len(self._stamps) < self.per_minute and pace <= 0:
                    self._stamps.append(now)
                    self._last = now
                    self._used += 1
                    self._save()
                    return
                wait = max(pace, 60.0 - (now - self._stamps[0]) + 0.05 if len(self._stamps) >= self.per_minute else 0.0)
            self._sleep(max(wait, 0.01))


GLOBAL_LIMITER = RateLimiter.from_env()


def _number(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _value(data: dict[str, Any], *names: str) -> Any:
    return next((data[name] for name in names if data.get(name) not in (None, "")), None)


def _first_quote(response: Any) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise MarketDataError("ICICI Breeze returned an invalid quote response.")
    error = response.get("Error") or response.get("error")
    if error:
        if "checksum" in str(error).casefold():
            raise BreezeFatalError(
                "ICICI Breeze rejected the request checksum. Verify BREEZE_API_SECRET belongs to "
                "BREEZE_API_KEY from the same Breeze API app. The session token cannot fix a key/secret mismatch."
            )
        raise (BreezeFatalError if is_auth_problem(str(error)) else MarketDataError)(f"ICICI Breeze quote request failed: {error}")
    rows = response.get("Success")
    if isinstance(rows, dict):
        return rows
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        return rows[0]
    raise MarketDataError("ICICI Breeze returned no stock quote.")


def _response_rows(response: Any, operation: str, allow_empty: bool = False) -> list[dict[str, Any]]:
    if not isinstance(response, dict):
        raise MarketDataError(f"ICICI Breeze returned an invalid {operation} response.")
    error = response.get("Error") or response.get("error")
    if error:
        if "checksum" in str(error).casefold():
            _first_quote({"Error": error})
        raise (BreezeFatalError if is_auth_problem(str(error)) else MarketDataError)(f"ICICI Breeze {operation} failed: {error}")
    rows = response.get("Success")
    if isinstance(rows, dict):
        return [rows]
    if isinstance(rows, list):
        result = [row for row in rows if isinstance(row, dict)]
        if result or allow_empty:
            return result
    elif allow_empty and rows == []:
        return []
    raise MarketDataError(f"ICICI Breeze returned no {operation} data.")


# Breeze identifies instruments by its own (ISEC) codes, not NSE tickers: ICICI Bank is ICIBAN, Bank Nifty is CNXBAN. get_names() maps an NSE
# symbol to the code. When that lookup fails the only built-in fallback is the one pair Breeze's own documentation shows; anything else
# can be set by the user, without a code change, in BREEZE_STOCK_CODES="SYMBOL=CODE,SYMBOL2=CODE2" (an override always wins).
BUILTIN_CODE_FALLBACKS = {"BANKNIFTY": "CNXBAN"}
_CODE = re.compile(r"[A-Z0-9&\-]{1,20}")


def code_overrides() -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in os.environ.get("BREEZE_STOCK_CODES", "").split(","):
        sym, _, code = pair.partition("=")
        sym, code = sym.strip().upper(), code.strip().upper()
        if _CODE.fullmatch(sym) and _CODE.fullmatch(code):
            out[sym] = code
    return out


_TOKEN_LIKE = re.compile(r"[A-Za-z0-9+/=_\-]{28,}")
_TRANSIENT = ("limit", "too many", "429", "timeout", "timed out", "temporar", "connection", "502", "503", "504", "try again", "busy",
              "expecting value", "extra data", "invalid json", "no json", "empty response", "jsondecode")
# The SDK reports an empty or non-JSON HTTP body as "Error in get_quotes(): Expecting value: line 1 column 1 (char 0)". That is not a bad symbol: it is
# Breeze's gateway throttling requests (or a login page where JSON should be), so it is retried, the pace is slowed, and the message says so.
_NON_JSON = ("expecting value", "extra data", "invalid json", "no json", "jsondecode")


def _safe_reason(exc: Exception, secrets: tuple[str, ...] = ()) -> str:
    """What the Breeze SDK said, made safe to show: credentials and anything token-shaped are replaced, whitespace collapsed, length capped.
    The SDK raises a bare `Exception` for most API errors, so the type name alone ("Exception") tells the user nothing; the message does."""
    text = " ".join(str(exc).split())
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "***")
    return _TOKEN_LIKE.sub("***", text)[:180]


def _transient(exc: Exception) -> bool:
    """Errors worth retrying after a pause (rate limit, timeout, gateway trouble). Authentication and checksum errors are not: a retry cannot fix them."""
    text = str(exc).casefold()
    if any(h in text for h in ("checksum", "session", "expired", "api key", "public key")):
        return False
    return any(h in text for h in _TRANSIENT)


def _retry_after(http: Optional[dict[str, Any]]) -> float:
    """Seconds Breeze asked us to wait (Retry-After), capped at 30. 0 when it did not say."""
    try:
        return min(30.0, max(0.0, float((http or {}).get("retry_after") or 0)))
    except (TypeError, ValueError):
        return 0.0


def _http_note(http: Optional[dict[str, Any]], secrets: tuple[str, ...] = ()) -> str:
    if not http or http.get("status") is None:
        return ""
    body = _safe_reason(Exception(http.get("body") or ""), secrets)
    return f" [Breeze HTTP {http['status']}" + (f", body: {body}" if body else ", empty body") + "]"


def _request_failure(operation: str, exc: Exception, secrets: tuple[str, ...] = (), http: Optional[dict[str, Any]] = None) -> MarketDataError:
    if "checksum" in str(exc).casefold():
        return BreezeFatalError(
            "ICICI Breeze rejected the request checksum. Verify the API secret matches the API key from the same Breeze app."
        )
    reason = _safe_reason(exc, secrets)
    kind = BreezeFatalError if is_auth_problem(str(exc)) else MarketDataError
    note = (" Breeze answered with an empty or non-JSON page: it is usually throttling requests (the scan slows itself down), "
            "occasionally an expired session." if any(h in str(exc).casefold() for h in _NON_JSON) else "")
    return kind(f"ICICI Breeze {operation} request failed ({type(exc).__name__}{': ' + reason if reason else ''}){_http_note(http, secrets)}.{note}")


def _auth_failure_hint(exc: Exception) -> str:
    reason = str(exc).casefold()
    if "expired" in reason:
        return "Breeze says the session token has expired. Generate a fresh API session token."
    if "session key" in reason or "invalid session" in reason:
        return "Breeze rejected the session token. Generate a fresh API session token."
    if "api key" in reason or "public key" in reason:
        return "Breeze rejected the API key. Check that it belongs to the configured API app."
    return f"Could not initialize a Breeze session ({type(exc).__name__}). Check the credentials and server connectivity."


class BreezeMarketClient:
    def __init__(self, api_key: str, api_secret: str, session_token: str):
        self.api_key = api_key
        self.api_secret = api_secret
        self.session_token = session_token
        self._client: Any = None
        self._lock = threading.Lock()
        self._stock_codes: dict[str, str] = {}
        self.code_source: dict[str, str] = {}
        self.last_http: Optional[dict[str, Any]] = None
        self.limiter: Optional[RateLimiter] = None        # None = the process-wide limiter
        self._sleep: Callable[[float], None] = time.sleep  # injectable for tests
        self.retry_delays: tuple[float, ...] = (2.0, 6.0)  # pauses before the 2nd and 3rd attempt of a transient failure

    def feed(self) -> Any:
        """A websocket price feed (fno.breeze_feed.BreezeFeed) on this client's session. Imported here to avoid a cycle."""
        from .breeze_feed import BreezeFeed
        return BreezeFeed(self)

    def _secrets(self) -> tuple[str, ...]:
        return (self.api_key, self.api_secret, self.session_token)

    def _call(self, operation: str, fn: Callable[..., Any], **kwargs: Any) -> Any:
        """One Breeze SDK call: counted by the rate limiter, retried after a pause when the failure looks transient (rate limit, timeout),
        and reported with the SDK's own message (credentials redacted) instead of just the exception type."""
        limiter = self.limiter or GLOBAL_LIMITER
        for attempt in range(len(self.retry_delays) + 1):
            self._throttle()
            self.last_http = None
            try:
                result = fn(**kwargs)
                limiter.succeeded()
                return result
            except Exception as exc:
                http = self.last_http
                if _transient(exc):
                    limiter.penalize()                                  # slow down for everything that follows, not only this retry
                    if attempt < len(self.retry_delays):
                        asked = _retry_after(http)
                        self._sleep(max(self.retry_delays[attempt], asked) if asked else self.retry_delays[attempt])
                        continue
                raise _request_failure(operation, exc, self._secrets(), http) from exc

    def _throttle(self) -> None:
        (self.limiter or GLOBAL_LIMITER).acquire()

    @classmethod
    def from_env(cls, session_token: Optional[str] = None) -> "BreezeMarketClient":
        api_key = os.environ.get("BREEZE_API_KEY", "").strip()
        api_secret = os.environ.get("BREEZE_API_SECRET", "").strip()
        token = (session_token if session_token is not None else os.environ.get("BREEZE_SESSION_TOKEN", "")).strip()
        values = (("BREEZE_API_KEY", api_key), ("BREEZE_API_SECRET", api_secret), ("BREEZE_SESSION_TOKEN", token))
        missing = [name for name, value in values if not value]
        if missing:
            raise BreezeFatalError("Configure " + ", ".join(missing) + " in the server environment to use ICICI Breeze.")
        return cls(api_key, api_secret, token)

    def test_connection(self) -> None:
        client = self._connect()
        try:
            response = self._call("connection test", client.get_quotes, stock_code="TCS", exchange_code="NSE", product_type="cash",
                                  expiry_date="", right="", strike_price="")
        except BreezeFatalError:
            raise
        except MarketDataError as exc:
            raise MarketDataError(f"{exc} Check the credentials and server connectivity.") from exc
        _first_quote(response)

    def _connect(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from breeze_connect import BreezeConnect
        except ImportError as exc:
            raise BreezeFatalError("The ICICI Breeze SDK is missing. Install it with `python -m pip install -r requirements-live.txt`.") from exc
        try:
            client = BreezeConnect(api_key=self.api_key)
            client.generate_session(api_secret=self.api_secret, session_token=self.session_token)
        except Exception as exc:
            raise BreezeFatalError("ICICI Breeze authentication failed. " + _auth_failure_hint(exc)) from exc
        self._trace_http(client)
        self._client = client
        return client

    def _trace_http(self, client: Any) -> None:
        """The SDK's get_quotes() calls requests.get(...) and then .json() WITHOUT looking at the HTTP status, so a 429, a gateway error or a block
        page all surface as "Expecting value: line 1 column 1 (char 0)". Wrap its request method to remember the status, a short body snippet and
        any Retry-After header of the latest response, so the failure message can say what Breeze actually sent."""
        handler = getattr(client, "api_handler", None)
        original = getattr(handler, "make_request", None)
        if handler is None or original is None:
            return

        def traced(*args: Any, **kwargs: Any) -> Any:
            res = original(*args, **kwargs)
            try:
                self.last_http = {"status": res.status_code, "body": " ".join((res.text or "")[:160].split()),
                                  "retry_after": res.headers.get("Retry-After")}
            except Exception:                                           # noqa: BLE001 - tracing must never break a request
                self.last_http = None
            return res

        handler.make_request = traced

    def _nse_stock_code(self, client: Any, symbol: str) -> str:
        if symbol in self._stock_codes:
            return self._stock_codes[symbol]
        forced = code_overrides().get(symbol)
        if forced:                                              # the user said so (BREEZE_STOCK_CODES): no lookup, no guessing
            self._stock_codes[symbol], self.code_source[symbol] = forced, "BREEZE_STOCK_CODES override"
            return forced
        problem = ""
        try:                                                    # local lookup in the SDK's security-master file: not an API call, not counted
            mapping = client.get_names(exchange_code="NSE", stock_code=symbol)
            stock_code = mapping.get("isec_stock_code") if isinstance(mapping, dict) else None
            if not stock_code:
                problem = f"ICICI Breeze could not map NSE symbol {symbol}."
        except Exception as exc:
            stock_code = None
            problem = f"ICICI Breeze could not resolve NSE symbol {symbol} ({type(exc).__name__}: {_safe_reason(exc, self._secrets())})."
        if stock_code:
            self._stock_codes[symbol], self.code_source[symbol] = stock_code, "Breeze symbol lookup"
            return stock_code
        fallback = BUILTIN_CODE_FALLBACKS.get(symbol)
        if fallback:
            self._stock_codes[symbol], self.code_source[symbol] = fallback, "built-in fallback (the lookup failed)"
            return fallback
        raise MarketDataError(problem + f" If you know its Breeze code, set BREEZE_STOCK_CODES={symbol}=<CODE> and restart.")

    def get_stock_quote(self, symbol: str) -> dict[str, Any]:
        with self._lock:
            client = self._connect()
            stock_code = self._nse_stock_code(client, symbol)
            try:
                response = self._call(f"quote for {symbol} (Breeze code {stock_code})", client.get_quotes, stock_code=stock_code, exchange_code="NSE",
                                      product_type="cash", expiry_date="", right="", strike_price="")
            except BreezeFatalError:
                raise
            except MarketDataError as exc:
                raise MarketDataError(f"{exc} Check that the symbol is valid for Breeze and that the API is available.") from exc

        quote = _first_quote(response)
        ltp = _number(quote.get("ltp"))
        if ltp is None or ltp <= 0:
            raise MarketDataError(f"ICICI Breeze did not return a valid live price for {symbol}.")
        return {
            "provider": "ICICI Breeze",
            "symbol": symbol,
            "ltp": ltp,
            "open": _number(quote.get("open")),
            "high": _number(quote.get("high")),
            "low": _number(quote.get("low")),
            "previous_close": _number(quote.get("previous_close")),
            "change": _number(quote.get("change")),
            "change_pct": _number(_value(quote, "change_percent", "change_percentage", "ltp_percent")),
            "volume": _number(_value(quote, "total_quantity_traded", "volume")),
            "timestamp": _value(quote, "ltt", "last_traded_time"),
        }

    def get_option_chain_records(self, symbol: str, expiry: str) -> list[dict[str, Any]]:
        client = self._connect()
        stock_code = self._nse_stock_code(client, symbol)
        records = []
        for right in ("call", "put"):
            response = self._call(f"option-chain ({right}s) for {symbol}", client.get_option_chain_quotes, stock_code=stock_code,
                                  exchange_code="NFO", expiry_date=expiry, product_type="options", right=right, strike_price="")
            rows = _response_rows(response, "option-chain")
            records.extend({**row, "right": row.get("right") or right} for row in rows)
        return records

    def get_intraday_bars(self, symbol: str, from_date: str, to_date: str,
                          interval: str = "5minute") -> list[dict[str, Any]]:
        client = self._connect()
        stock_code = self._nse_stock_code(client, symbol)
        response = self._call(f"{'daily' if interval == '1day' else interval} candles for {symbol}", client.get_historical_data_v2, interval=interval,
                              from_date=from_date, to_date=to_date, stock_code=stock_code, exchange_code="NSE", product_type="cash")
        return _response_rows(response, "intraday history", allow_empty=True)

    def get_option_history(self, symbol: str, expiry: str, strike: float, right: str,
                           from_date: str, to_date: str,
                           interval: str = "5minute") -> list[dict[str, Any]]:
        client = self._connect()
        stock_code = self._nse_stock_code(client, symbol)
        response = self._call(f"option candles for {symbol}", client.get_historical_data_v2, interval=interval, from_date=from_date, to_date=to_date,
                              stock_code=stock_code, exchange_code="NFO", product_type="options", expiry_date=expiry, right=right,
                              strike_price=str(strike))
        return _response_rows(response, "option history", allow_empty=True)

    def get_daily_bars(self, symbol: str, from_date: str, to_date: str) -> list[dict[str, Any]]:
        """Daily cash candles (real open/high/low/close): the whole-market scan's trend and ATR come from these, not from 5-minute
        candles, because the trades it suggests are held for weeks."""
        return self.get_intraday_bars(symbol, from_date, to_date, "1day")

    def diagnose(self, symbol: str, from_date: str, to_date: str, expiry: Optional[str] = None) -> list[dict[str, Any]]:
        """Walk the same steps the hybrid mode takes for one symbol and report each, so a failure names its step and carries the SDK's own
        (redacted) message: session, symbol mapping, cash quote, daily candles, option chain. About 5 Breeze calls."""
        steps: list[dict[str, Any]] = []

        def step(name: str, fn: Callable[[], str]) -> bool:
            try:
                steps.append({"step": name, "ok": True, "detail": fn()})
                return True
            except MarketDataError as exc:
                steps.append({"step": name, "ok": False, "detail": str(exc)})
            except Exception as exc:                                    # noqa: BLE001 - reported, never raised
                steps.append({"step": name, "ok": False, "detail": f"{type(exc).__name__}: {_safe_reason(exc, self._secrets())}"})
            return False

        codes: dict[str, str] = {}

        def mapping() -> str:
            codes["c"] = self._nse_stock_code(self._connect(), symbol)
            return f"{symbol} is Breeze stock code {codes['c']} (from {self.code_source.get(symbol, 'Breeze symbol lookup')})"

        if not step("session", lambda: (self._connect(), "session accepted")[1]) or not step("symbol mapping", mapping):
            return steps
        step("cash quote", lambda: f"last price {self.get_stock_quote(symbol)['ltp']}")
        step("daily candles", lambda: f"{len(self.get_daily_bars(symbol, from_date, to_date))} candles returned")
        if expiry:
            step(f"option chain {expiry[:10]}", lambda: f"{len(self.get_option_chain_records(symbol, expiry))} option rows returned")
        return steps

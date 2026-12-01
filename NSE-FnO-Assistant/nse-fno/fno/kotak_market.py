"""Read-only Kotak Neo quotes, option chains, and historical candles."""
from __future__ import annotations

import datetime as dt
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from .breeze_market import MarketDataError, _number

_IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class KotakFatalError(MarketDataError):
    """A failure shared by every request made with this Kotak consumer key."""


class KotakRequestLimiter:
    """Pace a client under Kotak's documented 25-request-per-second quote limit."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self._clock, self._sleep = clock, sleep
        self._stamps: deque[float] = deque()
        self._lock = threading.Lock()
        self._day = dt.datetime.now(_IST).date()
        self._used = 0
        self._last = float("-inf")
        self.per_minute = 1500

    @property
    def used_today(self) -> int:
        with self._lock:
            today = dt.datetime.now(_IST).date()
            if today != self._day:
                self._day, self._used = today, 0
            return self._used

    @property
    def remaining_today(self) -> None:
        return None

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = self._clock()
                while self._stamps and now - self._stamps[0] >= 1.0:
                    self._stamps.popleft()
                pace = self._last + 0.04 - now
                window = 1.0 - (now - self._stamps[0]) + 0.001 if len(self._stamps) >= 25 else 0.0
                if pace <= 0 and window <= 0:
                    self._stamps.append(now)
                    self._last = now
                    today = dt.datetime.now(_IST).date()
                    if today != self._day:
                        self._day, self._used = today, 0
                    self._used += 1
                    return
                wait = max(pace, window)
            self._sleep(max(wait, 0.001))

    def stats(self) -> dict[str, Any]:
        return {"per_second": 25}


GLOBAL_KOTAK_LIMITER = KotakRequestLimiter()


def _failure_text(value: Any) -> Optional[str]:
    if not isinstance(value, dict):
        return None
    for key in ("Error Message", "error_message", "message"):
        detail = value.get(key)
        if detail and str(value.get("status", "")).casefold() not in ("success", "ok"):
            return str(detail)
    fault = value.get("fault")
    if isinstance(fault, dict) and fault.get("message"):
        return str(fault["message"])
    error = value.get("error") or value.get("Error")
    if error:
        if isinstance(error, list):
            return "; ".join(str(item.get("message") or item) if isinstance(item, dict) else str(item) for item in error)
        return str(error)
    if str(value.get("status", "")).casefold() in ("error", "failed", "failure"):
        return str(value.get("message") or value)
    return None


class KotakMarketClient:
    provider = "Kotak Neo"
    source_id = "kotak-live"
    estimated_stage_b_calls = 6

    def __init__(self, consumer_key: str):
        self.consumer_key = consumer_key.strip()
        self._client: Any = None
        self._lock = threading.RLock()
        self._stock_codes: dict[str, str] = {}
        self._option_codes: dict[tuple[str, str, float, str], str] = {}
        self._loaded_masters: set[str] = set()
        self.limiter = GLOBAL_KOTAK_LIMITER

    def estimated_evaluation_calls(self, quote_cached: bool) -> int:
        calls = self.estimated_stage_b_calls
        if "nse_fo" not in self._loaded_masters:
            calls += 1
        if not quote_cached:
            calls += 1
            if "nse_cm" not in self._loaded_masters:
                calls += 1
        return calls

    @classmethod
    def from_env(cls) -> "KotakMarketClient":
        consumer_key = os.environ.get("KOTAK_NEO_CONSUMER_KEY", "").strip()
        if not consumer_key:
            raise KotakFatalError("Configure KOTAK_NEO_CONSUMER_KEY in the server environment to use Kotak Neo.")
        return cls(consumer_key)

    def _connect(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from neo_api_client import NeoAPI
        except ImportError as exc:
            raise KotakFatalError(
                "The Kotak Neo SDK is missing. Install it with `python -m pip install -r requirements-live.txt`."
            ) from exc
        try:
            self._client = NeoAPI(consumer_key=self.consumer_key, environment="prod")
        except Exception as exc:
            raise self._error("client initialization", exc, fatal=True) from exc
        return self._client

    def _error(self, operation: str, error: Any, fatal: bool = False) -> MarketDataError:
        reason = " ".join(str(error).split())
        if self.consumer_key:
            reason = reason.replace(self.consumer_key, "***")
        klass = KotakFatalError if fatal else MarketDataError
        return klass(f"Kotak Neo {operation} failed ({type(error).__name__}: {reason[:240]}).")

    def _call(self, operation: str, fn: Callable[..., Any], *, counted: bool = True, **kwargs: Any) -> Any:
        if counted:
            self.limiter.acquire()
        try:
            response = fn(**kwargs)
        except Exception as exc:
            text = str(exc).casefold()
            fatal = any(word in text for word in ("consumer key", "unauthor", "authentication", "invalid key", "forbidden"))
            raise self._error(operation, exc, fatal=fatal) from exc
        failure = _failure_text(response)
        if failure:
            text = failure.casefold()
            fatal = any(word in text for word in ("consumer key", "unauthor", "authentication", "invalid key", "forbidden"))
            raise self._error(operation, failure, fatal=fatal)
        return response

    @staticmethod
    def _rows(response: Any, operation: str) -> list[dict[str, Any]]:
        if isinstance(response, list):
            return [row for row in response if isinstance(row, dict)]
        if isinstance(response, dict):
            data = response.get("data")
            if isinstance(data, list):
                return [row for row in data if isinstance(row, dict)]
            if isinstance(data, dict):
                for key in ("quotes", "rows", "result"):
                    rows = data.get(key)
                    if isinstance(rows, list):
                        return [row for row in rows if isinstance(row, dict)]
        raise MarketDataError(f"Kotak Neo returned an invalid {operation} response.")

    @staticmethod
    def _candle_rows(response: Any) -> list[dict[str, Any]]:
        if not isinstance(response, dict):
            raise MarketDataError("Kotak Neo returned an invalid historical-data response.")
        data = response.get("data")
        candles = data.get("candles") if isinstance(data, dict) else None
        if not isinstance(candles, list):
            raise MarketDataError("Kotak Neo returned no historical candles.")
        rows = []
        for candle in candles:
            if not isinstance(candle, (list, tuple)) or len(candle) < 5:
                continue
            rows.append({"datetime": candle[0], "open": candle[1], "high": candle[2], "low": candle[3], "close": candle[4],
                         "volume": candle[5] if len(candle) > 5 else None, "oi": candle[6] if len(candle) > 6 else None})
        return rows

    def _search_scrip(self, exchange: str, **filters: Any) -> list[dict[str, Any]]:
        client = self._connect()
        first_for_exchange = exchange not in self._loaded_masters
        response = self._call(
            "instrument lookup",
            client.search_scrip,
            counted=first_for_exchange,
            exchange_segment=exchange,
            **filters,
        )
        self._loaded_masters.add(exchange)
        return self._rows(response, "instrument lookup")

    def _cash_token(self, symbol: str) -> str:
        symbol = symbol.strip().upper()
        if symbol in self._stock_codes:
            return self._stock_codes[symbol]
        rows = self._search_scrip("nse_cm", symbol=symbol, expiry="", option_type="", strike_price="", ignore_50multiple=False)
        exact = [row for row in rows if str(row.get("pSymbolName", "")).upper() == symbol]
        preferred = [row for row in exact if str(row.get("pTrdSymbol", "")).upper() == f"{symbol}-EQ"]
        preferred = preferred or [row for row in exact if str(row.get("pGroup", "")).upper() == "EQ"]
        if not preferred:
            raise MarketDataError(f"Kotak Neo could not map NSE symbol {symbol} to an equity instrument.")
        token = preferred[0].get("pSymbol")
        if token in (None, ""):
            raise MarketDataError(f"Kotak Neo returned no instrument token for NSE symbol {symbol}.")
        self._stock_codes[symbol] = str(token)
        return str(token)

    def _option_token(self, symbol: str, expiry: str, strike: float, right: str) -> str:
        kind = {"call": "CE", "put": "PE"}.get(right.strip().casefold(), right.strip().upper())
        expiry_day = dt.date.fromisoformat(expiry[:10])
        key = (symbol.upper(), expiry_day.isoformat(), float(strike), kind)
        if key in self._option_codes:
            return self._option_codes[key]
        rows = self._search_scrip(
            "nse_fo",
            symbol=symbol.upper(),
            expiry=expiry_day.strftime("%d%b%Y").upper(),
            option_type=kind,
            strike_price=strike,
            ignore_50multiple=False,
        )
        match = next(
            (row for row in rows
             if str(row.get("pOptionType", "")).upper() == kind
             and _number(row.get("dStrikePrice;") or row.get("dStrikePrice")) == float(strike)),
            None,
        )
        if match is None:
            raise MarketDataError(f"Kotak Neo could not map {symbol} {expiry_day} {strike:g}{kind}.")
        token = match.get("pSymbol")
        if token in (None, ""):
            raise MarketDataError(f"Kotak Neo returned no instrument token for {symbol} {strike:g}{kind}.")
        self._option_codes[key] = str(token)
        return str(token)

    @staticmethod
    def _timestamp(value: Any) -> Optional[str]:
        epoch = _number(value)
        if epoch is None:
            return str(value) if value not in (None, "") else None
        try:
            return dt.datetime.fromtimestamp(epoch, _IST).isoformat()
        except (OverflowError, OSError, ValueError):
            return None

    def _quotes(self, tokens: list[dict[str, str]]) -> list[dict[str, Any]]:
        response = self._call("quotes", self._connect().quotes, instrument_tokens=tokens, quote_type="all")
        return self._rows(response, "quotes")

    def get_stock_quote(self, symbol: str) -> dict[str, Any]:
        symbol = symbol.strip().upper()
        with self._lock:
            token = self._cash_token(symbol)
            rows = self._quotes([{"instrument_token": token, "exchange_segment": "nse_cm"}])
        row = rows[0] if rows else {}
        ltp = _number(row.get("ltp"))
        if ltp is None or ltp <= 0:
            raise MarketDataError(f"Kotak Neo did not return a valid live price for {symbol}.")
        ohlc = row.get("ohlc") if isinstance(row.get("ohlc"), dict) else {}
        previous = _number(ohlc.get("close"))
        return {
            "provider": self.provider,
            "symbol": symbol,
            "ltp": ltp,
            "open": _number(ohlc.get("open")),
            "high": _number(ohlc.get("high")),
            "low": _number(ohlc.get("low")),
            "previous_close": previous,
            "change": _number(row.get("change")) if row.get("change") not in (None, "") else (ltp - previous if previous else None),
            "change_pct": _number(row.get("per_change")),
            "volume": _number(row.get("last_volume")),
            "timestamp": self._timestamp(row.get("lstup_time")),
        }

    def test_connection(self) -> None:
        self.get_stock_quote("TCS")

    @staticmethod
    def _neo_symbol(value: Any) -> tuple[str, str]:
        parts = str(value or "").split("|", 1)
        if len(parts) != 2 or not all(parts):
            raise MarketDataError("Kotak Neo returned an invalid option instrument identifier.")
        return parts[0], parts[1]

    def get_option_chain_records(self, symbol: str, expiry: str) -> list[dict[str, Any]]:
        day = dt.date.fromisoformat(expiry[:10])
        response = self._call(
            "option chain",
            self._connect().option_chain,
            exchange="nse_fo",
            underlying=symbol.upper(),
            expiry=day.isoformat(),
            instrument_type="option",
            count=40,
        )
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            raise MarketDataError("Kotak Neo returned an invalid option-chain response.")
        common = data.get("common_data") if isinstance(data.get("common_data"), dict) else {}
        lot_size = _number(common.get("mktLot"))
        records: list[dict[str, Any]] = []
        tokens: list[dict[str, str]] = []
        token_to_record: dict[str, dict[str, Any]] = {}
        for side, kind in (("call", "CE"), ("put", "PE")):
            contracts = data.get(side) or []
            if not isinstance(contracts, list):
                continue
            for contract in contracts:
                if not isinstance(contract, dict):
                    continue
                instrument = contract.get("instrument") if isinstance(contract.get("instrument"), dict) else {}
                quote = contract.get("quote") if isinstance(contract.get("quote"), dict) else {}
                interest = contract.get("openInterest") if isinstance(contract.get("openInterest"), dict) else {}
                exchange, token = self._neo_symbol(instrument.get("neoSymbol"))
                record = {
                    "strike_price": instrument.get("strikePrice"),
                    "right": kind,
                    "ltp": quote.get("ltp"),
                    "open_interest": interest.get("current"),
                    "total_quantity_traded": quote.get("volume"),
                    "market_lot": lot_size,
                    "bid": None,
                    "ask": None,
                }
                records.append(record)
                tokens.append({"instrument_token": token, "exchange_segment": exchange})
                token_to_record[token] = record
        for start in range(0, len(tokens), 50):
            quote_rows = self._quotes(tokens[start:start + 50])
            for row in quote_rows:
                token = str(row.get("exchange_token") or row.get("instrument_token") or "")
                record = token_to_record.get(token)
                if record is None:
                    continue
                depth = row.get("depth") if isinstance(row.get("depth"), dict) else {}
                buys = depth.get("buy") if isinstance(depth.get("buy"), list) else []
                sells = depth.get("sell") if isinstance(depth.get("sell"), list) else []
                if buys and isinstance(buys[0], dict):
                    record["bid"] = buys[0].get("price")
                if sells and isinstance(sells[0], dict):
                    record["ask"] = sells[0].get("price")
                if row.get("ltp") not in (None, ""):
                    record["ltp"] = row["ltp"]
                if row.get("last_volume") not in (None, ""):
                    record["total_quantity_traded"] = row["last_volume"]
        return records

    @staticmethod
    def _interval(interval: str) -> str:
        return {"1day": "D", "day": "D", "5minute": "5min", "5-minute": "5min"}.get(interval.lower(), interval)

    def _history(self, token: str, exchange: str, from_date: str, to_date: str, interval: str, max_days: int) -> list[dict[str, Any]]:
        try:
            end = dt.date.fromisoformat(to_date[:10])
            start = dt.date.fromisoformat(from_date[:10])
        except ValueError as exc:
            raise MarketDataError("Kotak Neo candle dates must use YYYY-MM-DD.") from exc
        start = max(start, end - dt.timedelta(days=max_days - 1))
        response = self._call(
            "historical candles",
            self._connect().historical_data,
            neosymbol=f"{exchange}|{token}",
            interval=self._interval(interval),
            from_date=start.isoformat(),
            to_date=end.isoformat(),
        )
        return self._candle_rows(response)

    def get_intraday_bars(self, symbol: str, from_date: str, to_date: str, interval: str = "5minute") -> list[dict[str, Any]]:
        token = self._cash_token(symbol)
        return self._history(token, "nse_cm", from_date, to_date, interval, 30)

    def get_daily_bars(self, symbol: str, from_date: str, to_date: str) -> list[dict[str, Any]]:
        token = self._cash_token(symbol)
        return self._history(token, "nse_cm", from_date, to_date, "D", 180)

    def get_option_history(
        self,
        symbol: str,
        expiry: str,
        strike: float,
        right: str,
        from_date: str,
        to_date: str,
        interval: str = "5minute",
    ) -> list[dict[str, Any]]:
        token = self._option_token(symbol, expiry, strike, right)
        return self._history(token, "nse_fo", from_date, to_date, interval, 30)

    def diagnose(self, symbol: str, from_date: str, to_date: str, expiry: Optional[str] = None) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []

        def step(name: str, fn: Callable[[], str]) -> bool:
            try:
                steps.append({"step": name, "ok": True, "detail": fn()})
                return True
            except MarketDataError as exc:
                steps.append({"step": name, "ok": False, "detail": str(exc)})
                return False

        if not step("consumer key", lambda: (self._connect(), "SDK initialized")[1]):
            return steps
        if not step("symbol mapping", lambda: f"{symbol} is Kotak Neo instrument token {self._cash_token(symbol)}"):
            return steps
        step("cash quote", lambda: f"last price {self.get_stock_quote(symbol)['ltp']}")
        step("daily candles", lambda: f"{len(self.get_daily_bars(symbol, from_date, to_date))} candles returned")
        if expiry:
            step(f"option chain {expiry[:10]}", lambda: f"{len(self.get_option_chain_records(symbol, expiry))} option rows returned")
        return steps

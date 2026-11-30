"""
Live prices for many stocks over the Breeze SDK's websocket, instead of one REST call per stock.

Why: the whole-market scan needed one quote call per stock (about 190), paced to stay under Breeze's limits, which takes minutes and is what trips
the gateway's throttling. A websocket subscription costs no REST call: subscribe every stock once, ticks arrive, take the latest per stock.

How the SDK does it (read from breeze-connect 1.0.x source):
    sdk.ws_connect()                                    connects the socket (python-socketio)
    sdk.get_stock_token_value(exchange_code="NSE", stock_code=<Breeze code>, product_type="cash", get_exchange_quotes=True,
                              get_market_depth=False)   returns ("4.1!<token>", False), or the EXCEPTION OBJECT on failure (it does not raise)
    sdk.subscribe_feeds(stock_token="4.1!<token>")      joins that token's room
    sdk.on_ticks = callback                             called with a dict per tick:
        {"symbol": "4.1!<token>", "open", "last", "high", "low", "change", "bPrice", "bQty", "sPrice", "sQty", "ltq", "avgPrice",
         "quotes": "Quotes Data", "ttq" (total traded quantity), "ttv" (total traded value), "ltt" (last trade time), ...}
    sdk.ws_disconnect()

Cautions, all handled by the caller (live_scan): this was written against the SDK source and tested with a fake SDK, not against Breeze's live
service. There are no ticks outside market hours. A feed that connects but delivers nothing, or prices that disagree with a REST quote, is
discarded and REST is used instead, so a feed problem costs time, never wrong prices.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from .breeze_market import BreezeMarketClient, MarketDataError, _number, _safe_reason


class BreezeFeed:
    def __init__(self, client: BreezeMarketClient, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.client = client
        self._clock, self._sleep = clock, sleep
        self._tokens: dict[str, str] = {}            # "4.1!<token>" -> NSE symbol
        self._ticks: dict[str, dict[str, Any]] = {}  # NSE symbol -> latest quote
        self._lock = threading.Lock()
        self._sdk: Any = None
        self.skipped: dict[str, str] = {}
        self.tick_count = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self, symbols: list[str]) -> dict[str, Any]:
        """Connect and subscribe. Raises MarketDataError when the socket cannot be used; individual symbols that cannot be subscribed are
        listed in `skipped` and the rest carry on."""
        sdk = self.client._connect()
        self._sdk = sdk
        sdk.on_ticks = self._on_tick
        try:
            sdk.ws_connect()
        except Exception as exc:                                       # noqa: BLE001 - the SDK raises bare Exceptions
            raise MarketDataError(f"ICICI Breeze live feed could not connect ({type(exc).__name__}: {_safe_reason(exc, self.client._secrets())}).") from exc
        handler = getattr(sdk, "sio_rate_refresh_handler", None)
        sio = getattr(handler, "sio", None)
        if sio is not None and getattr(sio, "connected", True) is False:
            raise MarketDataError("ICICI Breeze live feed did not connect (the socket is closed).")
        for symbol in symbols:
            try:
                code = self.client._nse_stock_code(sdk, symbol)
            except MarketDataError as exc:
                self.skipped[symbol] = str(exc)[:120]
                continue
            tokens = sdk.get_stock_token_value(exchange_code="NSE", stock_code=code, product_type="cash", get_exchange_quotes=True,
                                               get_market_depth=False)
            if not isinstance(tokens, tuple) or not tokens or not tokens[0]:       # the SDK returns the exception object instead of raising
                self.skipped[symbol] = f"no feed token ({_safe_reason(tokens) if isinstance(tokens, Exception) else 'unknown'})"
                continue
            reply = sdk.subscribe_feeds(stock_token=tokens[0])
            if isinstance(reply, str) and reply.startswith("Exception"):
                self.skipped[symbol] = reply[:120]
                continue
            self._tokens[str(tokens[0])] = symbol
        return {"subscribed": len(self._tokens), "skipped": dict(self.skipped)}

    def stop(self) -> None:
        sdk, self._sdk = self._sdk, None
        if sdk is None:
            return
        try:
            sdk.on_ticks = None
            sdk.ws_disconnect()
        except Exception:                                              # noqa: BLE001 - closing must never raise into a scan
            pass

    # ------------------------------------------------------------------ ticks
    def _on_tick(self, data: Any) -> None:
        if not isinstance(data, dict) or data.get("quotes") != "Quotes Data":
            return
        symbol = self._tokens.get(str(data.get("symbol")))
        if not symbol:
            return
        last = _number(data.get("last"))
        if not last or last <= 0:
            return
        o = _number(data.get("open")) or last
        hi = _number(data.get("high")) or last
        lo = _number(data.get("low")) or last
        quote = {"ltp": last, "open": o, "high": max(hi, last, o), "low": min(lo, last, o), "ttv": _number(data.get("ttv")),
                 "ttq": _number(data.get("ttq")), "timestamp": data.get("ltt"), "source": "websocket"}
        with self._lock:
            self._ticks[symbol] = quote
            self.tick_count += 1

    def prices(self, symbols: Optional[list[str]] = None) -> dict[str, dict[str, Any]]:
        with self._lock:
            if symbols is None:
                return dict(self._ticks)
            return {s: self._ticks[s] for s in symbols if s in self._ticks}

    def wait(self, symbols: list[str], timeout: float = 8.0, min_fraction: float = 0.95, poll: float = 0.25) -> int:
        """Wait until `min_fraction` of the subscribed symbols have ticked, or the timeout. Returns how many have."""
        wanted = [s for s in symbols if s in self._tokens.values()]
        if not wanted:
            return 0
        end = self._clock() + timeout
        while True:
            have = len(self.prices(wanted))
            if have >= max(1, int(min_fraction * len(wanted))) or self._clock() >= end:
                return have
            self._sleep(poll)

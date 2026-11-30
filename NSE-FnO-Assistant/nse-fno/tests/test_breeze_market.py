import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from fno import service
from fno.breeze_market import BreezeMarketClient, MarketDataError


class FakeBreeze:
    instances = []

    def __init__(self, api_key):
        self.api_key = api_key
        self.calls = []
        self.__class__.instances.append(self)

    def generate_session(self, api_secret, session_token):
        self.credentials = (api_secret, session_token)

    def get_names(self, exchange_code, stock_code):
        self.calls.append(("names", exchange_code, stock_code))
        return {"isec_stock_code": "TCS"}

    def get_quotes(self, **kwargs):
        self.calls.append(("quotes", kwargs))
        return {"Success": [{
            "ltp": "2406.60", "open": "2395", "high": "2448", "low": "2384",
            "previous_close": "2405", "change": "1.60", "ltp_percent": "0.07",
            "total_quantity_traded": "3027101", "last_traded_time": "2026-11-17 16:00:29",
        }]}

    def get_option_chain_quotes(self, **kwargs):
        self.calls.append(("option_chain", kwargs))
        return {"Success": [{"strike_price": "100", "ltp": "5.5", "open_interest": "1200"}]}

    def get_historical_data_v2(self, **kwargs):
        self.calls.append(("history", kwargs))
        return {"Success": [{"datetime": "2026-11-17T09:15:00.000Z", "open": "100", "high": "101",
                             "low": "99", "close": "100.5"}]}


def install_fake_sdk():
    FakeBreeze.instances = []
    return patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=FakeBreeze)})


def test_breeze_quote_normalizes_response_and_authenticates_with_environment_credentials():
    env = {"BREEZE_API_KEY": "key", "BREEZE_API_SECRET": "secret", "BREEZE_SESSION_TOKEN": "session"}
    with patch.dict(os.environ, env, clear=True), install_fake_sdk():
        quote = BreezeMarketClient.from_env().get_stock_quote("TCS")
    client = FakeBreeze.instances[0]
    assert client.api_key == "key" and client.credentials == ("secret", "session")
    assert client.calls[0] == ("names", "NSE", "TCS")
    assert client.calls[1] == ("quotes", {
        "stock_code": "TCS", "exchange_code": "NSE", "product_type": "cash",
        "expiry_date": "", "right": "", "strike_price": "",
    })
    assert quote["provider"] == "ICICI Breeze" and quote["symbol"] == "TCS"
    assert quote["ltp"] == 2406.6 and quote["change_pct"] == 0.07
    assert quote["timestamp"] == "2026-11-17 16:00:29"


def test_breeze_live_market_methods_forward_expiry_interval_and_option_identity():
    with install_fake_sdk():
        client = BreezeMarketClient("key", "secret", "session")
        chain = client.get_option_chain_records("TCS", "2026-12-29T00:00:00.000Z")
        bars = client.get_intraday_bars("TCS", "2026-11-10T09:15:00.000Z", "2026-11-17T15:00:00.000Z")
        options = client.get_option_history("TCS", "2026-12-29T00:00:00.000Z", 100, "call",
                                            "2026-11-10T09:15:00.000Z", "2026-11-17T15:00:00.000Z")
    calls = FakeBreeze.instances[0].calls
    assert [row["right"] for row in chain] == ["call", "put"]
    assert bars[0]["close"] == "100.5" and options[0]["datetime"].startswith("2026-11-17")
    assert [c[1]["right"] for c in calls if c[0] == "option_chain"] == ["call", "put"]
    history = [c[1] for c in calls if c[0] == "history"]
    assert history[0]["interval"] == "5minute" and history[0]["exchange_code"] == "NSE"
    assert history[1]["exchange_code"] == "NFO" and history[1]["strike_price"] == "100"


def test_breeze_option_chain_and_history_use_the_resolved_nse_stock_code():
    class MappedBreeze(FakeBreeze):
        instances = []

        def get_names(self, exchange_code, stock_code):
            self.calls.append(("names", exchange_code, stock_code))
            return {"isec_stock_code": "COFORGE-I"}

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=MappedBreeze)}):
        client = BreezeMarketClient("key", "secret", "session")
        client.get_option_chain_records("COFORGE", "2026-12-29T00:00:00.000Z")
        client.get_intraday_bars("COFORGE", "2026-11-16T09:15:00.000Z", "2026-11-23T10:00:00.000Z")
        client.get_option_history("COFORGE", "2026-12-29T00:00:00.000Z", 2500, "call",
                                  "2026-11-16T09:15:00.000Z", "2026-11-23T10:00:00.000Z")

    requests = [call[1] for call in MappedBreeze.instances[0].calls if call[0] in ("option_chain", "history")]
    assert requests and all(request["stock_code"] == "COFORGE-I" for request in requests)


def test_breeze_quote_uses_a_session_token_entered_in_the_ui():
    env = {"BREEZE_API_KEY": "key", "BREEZE_API_SECRET": "secret", "BREEZE_SESSION_TOKEN": "old-session"}
    with patch.dict(os.environ, env, clear=True), install_fake_sdk():
        quote = BreezeMarketClient.from_env(session_token="entered-session").get_stock_quote("TCS")
    assert FakeBreeze.instances[0].credentials == ("secret", "entered-session")
    assert quote["ltp"] == 2406.6


def test_breeze_connection_test_verifies_a_signed_read_only_quote():
    with install_fake_sdk():
        client = BreezeMarketClient("key", "secret", "session")
        client.test_connection()
    sdk_client = FakeBreeze.instances[0]
    assert sdk_client.credentials == ("secret", "session")
    assert sdk_client.calls == [("quotes", {
        "stock_code": "TCS", "exchange_code": "NSE", "product_type": "cash",
        "expiry_date": "", "right": "", "strike_price": "",
    })]


def test_breeze_connection_test_rejects_an_invalid_request_checksum():
    class InvalidChecksumBreeze(FakeBreeze):
        def get_quotes(self, **kwargs):
            return {"Error": "Authentication Fail :: Invalid Checksum."}

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=InvalidChecksumBreeze)}):
        try:
            BreezeMarketClient("key", "wrong-secret", "session").test_connection()
        except MarketDataError as exc:
            assert "BREEZE_API_SECRET belongs to BREEZE_API_KEY" in str(exc)
        else:
            raise AssertionError("the connection test must reject bad request checksums")


def test_breeze_quote_requires_all_credentials_and_rejects_bad_prices():
    with patch.dict(os.environ, {}, clear=True):
        try:
            BreezeMarketClient.from_env()
        except MarketDataError as exc:
            assert "BREEZE_API_KEY" in str(exc) and "BREEZE_SESSION_TOKEN" in str(exc)
        else:
            raise AssertionError("missing Breeze credentials should be reported")

    class BadPriceBreeze(FakeBreeze):
        def get_quotes(self, **kwargs):
            return {"Success": [{"ltp": "invalid"}]}

    sdk = SimpleNamespace(BreezeConnect=BadPriceBreeze)
    env = {"BREEZE_API_KEY": "key", "BREEZE_API_SECRET": "secret", "BREEZE_SESSION_TOKEN": "session"}
    with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, {"breeze_connect": sdk}):
        try:
            BreezeMarketClient.from_env().get_stock_quote("TCS")
        except MarketDataError as exc:
            assert "valid live price" in str(exc)
        else:
            raise AssertionError("invalid Breeze prices should be rejected")


def test_breeze_authentication_errors_explain_rejected_credentials_without_echoing_sdk_text():
    class RejectingBreeze(FakeBreeze):
        def generate_session(self, api_secret, session_token):
            raise Exception("Unexpected error: Could not authenticate credentials. Please check session key.")

    env = {"BREEZE_API_KEY": "key", "BREEZE_API_SECRET": "secret", "BREEZE_SESSION_TOKEN": "session"}
    with patch.dict(os.environ, env, clear=True), patch.dict(
        sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=RejectingBreeze)}
    ):
        try:
            BreezeMarketClient.from_env().get_stock_quote("TCS")
        except MarketDataError as exc:
            assert "Breeze rejected the session token" in str(exc)
            assert "Unexpected error" not in str(exc)
        else:
            raise AssertionError("rejected session tokens should be reported")


def test_breeze_checksum_error_points_to_the_api_key_secret_pair():
    with patch.dict(os.environ, {"BREEZE_API_KEY": "key", "BREEZE_API_SECRET": "secret", "BREEZE_SESSION_TOKEN": "session"}, clear=True):
        class InvalidChecksumBreeze(FakeBreeze):
            def get_quotes(self, **kwargs):
                return {"Error": "Authentication Fail :: Invalid Checksum."}

        with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=InvalidChecksumBreeze)}):
            try:
                BreezeMarketClient.from_env().get_stock_quote("TCS")
            except MarketDataError as exc:
                assert "BREEZE_API_SECRET belongs to BREEZE_API_KEY" in str(exc)
                assert "session token cannot fix" in str(exc)
            else:
                raise AssertionError("invalid Breeze checksums should be explained")


def test_service_validates_symbol_and_surfaces_breeze_errors():
    ctx = service.Context(tempfile.mkdtemp())
    client = SimpleNamespace(api_key="", api_secret="", session_token="", get_stock_quote=lambda symbol: {"symbol": symbol, "ltp": 2406.6})
    with patch.object(BreezeMarketClient, "from_env", return_value=client) as create:
        assert service.live_quote(ctx, {"symbol": "TCS"})["ltp"] == 2406.6
        create.assert_called_once()
        try:
            service.live_quote(ctx, {"symbol": "../invalid"})
        except service.ServiceError:
            pass
        else:
            raise AssertionError("invalid symbols must be rejected")
        client.get_stock_quote = lambda symbol: (_ for _ in ()).throw(MarketDataError("Breeze is unavailable"))
        try:
            service.live_quote(ctx, {"symbol": "TCS"})
        except service.UpstreamServiceError as exc:
            assert "Breeze is unavailable" in str(exc)
        else:
            raise AssertionError("Breeze failures should be surfaced")


def test_service_passes_a_supplied_session_token_to_the_breeze_client():
    ctx = service.Context(tempfile.mkdtemp())
    client = SimpleNamespace(api_key="key", api_secret="secret", session_token="typed-token",
                             get_stock_quote=lambda symbol: {"symbol": symbol, "ltp": 2406.6})
    with patch.object(BreezeMarketClient, "from_env", return_value=client) as create:
        quote = service.live_quote(ctx, {"symbol": "TCS", "session_token": " typed-token "})
    assert quote["ltp"] == 2406.6
    create.assert_called_once_with(session_token="typed-token")


def test_service_connection_test_uses_supplied_credentials_and_requires_all_fields():
    with install_fake_sdk():
        result = service.test_breeze_connection({"api_key": " key ", "api_secret": " secret ", "session_token": " session "})
    assert result == {"ok": True, "message": "Connected to ICICI Breeze."}
    assert FakeBreeze.instances[0].api_key == "key"
    assert FakeBreeze.instances[0].credentials == ("secret", "session")
    try:
        service.test_breeze_connection({"api_key": "key", "api_secret": "", "session_token": "session"})
    except service.ServiceError as exc:
        assert "API secret" in str(exc)
    else:
        raise AssertionError("partial Breeze credentials must be rejected")


def test_service_connection_test_falls_back_to_complete_environment_credentials():
    env = {"BREEZE_API_KEY": "key", "BREEZE_API_SECRET": "secret", "BREEZE_SESSION_TOKEN": "session"}
    with patch.dict(os.environ, env, clear=True), install_fake_sdk():
        result = service.test_breeze_connection({"api_key": "", "api_secret": "", "session_token": ""})
    assert result["ok"] is True
    assert FakeBreeze.instances[0].credentials == ("secret", "session")


def test_live_quote_uses_credentials_entered_in_settings():
    ctx = service.Context(tempfile.mkdtemp())
    with install_fake_sdk():
        quote = service.live_quote(ctx, {
            "symbol": "TCS", "api_key": "key", "api_secret": "secret", "session_token": "session",
        })
    assert quote["ltp"] == 2406.6
    assert FakeBreeze.instances[0].api_key == "key"
    assert FakeBreeze.instances[0].credentials == ("secret", "session")
    assert ctx._breeze_market is None


# ---------------------------------------------------------------- real reasons, redaction, retries, diagnosis
SECRET = "S3cr3tValue99"
TOKEN = "QWxhZGRpbjpvcGVuIHNlc2FtZS1BQkNERUZHSElKSw"


class FlakyQuotes(FakeBreeze):
    """The SDK raises a bare Exception for API errors: the first `fail_times` quote calls fail with `message`."""
    fail_times = 0
    message = ""

    def get_quotes(self, **kwargs):
        if kwargs.get("stock_code") != "TCS" or self.__class__.fail_times <= 0:
            return super().get_quotes(**kwargs)
        self.__class__.fail_times -= 1
        raise Exception(self.__class__.message)


def _client(sdk_class, secret=SECRET):
    c = BreezeMarketClient("key-1234", secret, "session-abcd")
    c._sleep = lambda s: None
    return c


def test_a_transient_breeze_failure_is_retried_and_then_succeeds():
    sleeps = []

    class Flaky(FlakyQuotes):
        fail_times, message = 2, "Rate limit exceeded, please try again"

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=Flaky)}):
        c = _client(Flaky)
        c._sleep = sleeps.append
        quote = c.get_stock_quote("TCS")
    assert quote["ltp"] == 2406.6 and sleeps == [2.0, 6.0]


def test_a_persistent_failure_shows_the_sdk_message_with_credentials_redacted():
    class Down(FlakyQuotes):
        fail_times, message = 99, f"Service unavailable (try again) key=key-1234 secret={SECRET} token {TOKEN}"

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=Down)}):
        try:
            _client(Down).get_stock_quote("TCS")
        except MarketDataError as exc:
            text = str(exc)
        else:
            raise AssertionError("expected a failure")
    assert "Exception: Service unavailable" in text and "quote for TCS" in text and "Check that the symbol is valid for Breeze and that the API is available" in text
    assert SECRET not in text and TOKEN not in text and "key-1234" not in text and "***" in text


def test_a_non_transient_failure_is_not_retried_and_says_why():
    class BadCode(FlakyQuotes):
        fail_times, message = 99, "Stock code is invalid for this exchange"
        calls_seen = 0

        def get_quotes(self, **kw):
            BadCode.calls_seen += 1
            return super().get_quotes(**kw)

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=BadCode)}):
        try:
            _client(BadCode).get_stock_quote("TCS")
        except MarketDataError as exc:
            assert "Stock code is invalid" in str(exc)
    assert BadCode.calls_seen == 1


def test_diagnose_names_the_step_that_fails_and_keeps_going_where_it_can():
    class NoCandles(FakeBreeze):
        def get_historical_data_v2(self, **kw):
            raise Exception("Historical data not available for this stock code")

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=NoCandles)}):
        steps = _client(NoCandles).diagnose("TCS", "2026-11-01T09:15:00.000Z", "2026-11-26T15:30:00.000Z", "2026-12-29T07:00:00.000Z")
    by = {s["step"]: s for s in steps}
    assert by["session"]["ok"] and by["symbol mapping"]["ok"] and by["cash quote"]["ok"] and by["option chain 2026-12-29"]["ok"]
    assert not by["daily candles"]["ok"] and "Historical data not available" in by["daily candles"]["detail"]

    class NoMapping(FakeBreeze):
        def get_names(self, exchange_code, stock_code):
            raise Exception("symbol master not loaded")

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=NoMapping)}):
        steps = _client(NoMapping).diagnose("TCS", "a", "b", None)
    assert [s["step"] for s in steps] == ["session", "symbol mapping"] and not steps[-1]["ok"] and "symbol master not loaded" in steps[-1]["detail"]


def test_connection_test_with_a_symbol_reports_each_step_and_the_failing_one():
    class NoChain(FakeBreeze):
        def get_option_chain_quotes(self, **kw):
            raise Exception("No chain for this expiry")

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=NoChain)}):
        out = service.test_breeze_connection({"api_key": "key", "api_secret": "secret", "session_token": "session", "symbol": "tcs"})
    assert out["ok"] and out["symbol"] == "TCS" and out["symbol_ok"] is False and "failed at: option chain" in out["message"]
    assert [s["ok"] for s in out["steps"]][:4] == [True, True, True, True] and "No chain for this expiry" in out["steps"][-1]["detail"]
    with install_fake_sdk():
        plain = service.test_breeze_connection({"api_key": "key", "api_secret": "secret", "session_token": "session"})
    assert plain == {"ok": True, "message": "Connected to ICICI Breeze."}                # without a symbol nothing changes


# ---------------------------------------------------------------- Breeze stock-code mapping
class NamesBreeze(FakeBreeze):
    mapping = {"TCS": "TCS"}
    fail_names = False

    def get_names(self, exchange_code, stock_code):
        self.calls.append(("names", exchange_code, stock_code))
        if self.fail_names:
            raise Exception("symbol master not loaded")
        code = self.mapping.get(stock_code)
        return {"isec_stock_code": code} if code else {}


def _names_client(**attrs):
    cls = type("N", (NamesBreeze,), attrs)
    return cls, patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=cls)})


def test_an_env_override_wins_and_skips_the_lookup():
    cls, sdk = _names_client(mapping={"ABC": "WRONGCODE"})
    with sdk, patch.dict(os.environ, {"BREEZE_STOCK_CODES": " abc = mycode , bad code=x ,JUNK, TCS=TCS2 "}):
        c = _client(cls)
        assert c._nse_stock_code(c._connect(), "ABC") == "MYCODE" and c.code_source["ABC"] == "BREEZE_STOCK_CODES override"
        assert not [x for x in c._connect().calls if x[0] == "names"]                       # no lookup was made
        assert set(__import__("fno.breeze_market", fromlist=["x"]).code_overrides()) == {"ABC", "TCS"}   # malformed entries are ignored


def test_the_one_documented_index_code_is_the_only_built_in_fallback():
    cls, sdk = _names_client(fail_names=True)
    with sdk, patch.dict(os.environ, {}, clear=True):
        c = _client(cls)
        assert c._nse_stock_code(c._connect(), "BANKNIFTY") == "CNXBAN" and "fallback" in c.code_source["BANKNIFTY"]
        try:
            c._nse_stock_code(c._connect(), "FINNIFTY")
        except MarketDataError as exc:
            assert "symbol master not loaded" in str(exc) and "BREEZE_STOCK_CODES=FINNIFTY=<CODE>" in str(exc)
        else:
            raise AssertionError("an unknown symbol must not be guessed")


def test_a_successful_lookup_is_used_and_cached_and_an_empty_one_explains_how_to_fix_it():
    cls, sdk = _names_client(mapping={"ICICIBANK": "ICIBAN"})
    with sdk, patch.dict(os.environ, {}, clear=True):
        c = _client(cls)
        sdk_client = c._connect()
        assert c._nse_stock_code(sdk_client, "ICICIBANK") == "ICIBAN" and c._nse_stock_code(sdk_client, "ICICIBANK") == "ICIBAN"
        assert len([x for x in sdk_client.calls if x[0] == "names"]) == 1                    # cached
        try:
            c._nse_stock_code(sdk_client, "NOPE")
        except MarketDataError as exc:
            assert "could not map NSE symbol NOPE" in str(exc) and "BREEZE_STOCK_CODES=NOPE=<CODE>" in str(exc)


# ---------------------------------------------------------------- what Breeze actually sent, Retry-After, and the local symbol lookup
NON_JSON_MSG = "Error in get_quotes(): Expecting value: line 1 column 1 (char 0)"


class HttpBreeze(FakeBreeze):
    """Like the real SDK: get_quotes() makes the request, never looks at the HTTP status, and fails in .json() on an empty or HTML body."""
    reply = SimpleNamespace(status_code=429, text="Too Many Requests", headers={"Retry-After": "7"})
    fail_quotes = 99

    def __init__(self, api_key):
        super().__init__(api_key)
        cls = self.__class__
        self.api_handler = SimpleNamespace(make_request=lambda method, endpoint, body, headers: cls.reply)

    def get_quotes(self, **kw):
        if self.__class__.fail_quotes <= 0:
            return super().get_quotes(**kw)
        self.__class__.fail_quotes -= 1
        self.api_handler.make_request("GET", "/quote", "{}", {})
        raise Exception(NON_JSON_MSG)


def test_the_failure_says_what_http_status_and_body_breeze_actually_sent():
    class Throttled(HttpBreeze):
        reply = SimpleNamespace(status_code=429, text="  Too   Many Requests \n", headers={})
        fail_quotes = 99

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=Throttled)}):
        try:
            _client(Throttled).get_stock_quote("TCS")
        except MarketDataError as exc:
            text = str(exc)
        else:
            raise AssertionError("expected a failure")
    assert "Expecting value" in text and "[Breeze HTTP 429, body: Too Many Requests]" in text and "throttling" in text

    class EmptyBody(HttpBreeze):
        reply = SimpleNamespace(status_code=200, text="", headers={})
        fail_quotes = 99

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=EmptyBody)}):
        try:
            _client(EmptyBody).get_stock_quote("TCS")
        except MarketDataError as exc:
            assert "[Breeze HTTP 200, empty body]" in str(exc)


def test_a_retry_after_header_sets_the_pause_and_a_recovered_call_succeeds():
    class Limited(HttpBreeze):
        reply = SimpleNamespace(status_code=429, text="slow down", headers={"Retry-After": "7"})
        fail_quotes = 1

    sleeps = []
    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=Limited)}):
        c = _client(Limited)
        c._sleep = sleeps.append
        quote = c.get_stock_quote("TCS")
    assert quote["ltp"] == 2406.6 and sleeps == [7.0]                                  # Breeze said 7 seconds, which beats the default 2


def test_the_pause_is_capped_and_a_missing_or_junk_header_falls_back_to_the_default():
    from fno.breeze_market import _retry_after
    assert _retry_after({"retry_after": "600"}) == 30.0 and _retry_after({"retry_after": "abc"}) == 0.0 and _retry_after(None) == 0.0
    assert _retry_after({"retry_after": None}) == 0.0 and _retry_after({"retry_after": "2.5"}) == 2.5


def test_credentials_in_a_response_body_are_redacted_from_the_message():
    class Leaky(HttpBreeze):
        reply = SimpleNamespace(status_code=403, text=f"Forbidden for key-1234 with {TOKEN}", headers={})
        fail_quotes = 99

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=Leaky)}):
        try:
            _client(Leaky).get_stock_quote("TCS")
        except MarketDataError as exc:
            text = str(exc)
    assert "HTTP 403" in text and TOKEN not in text and "key-1234" not in text


def test_the_symbol_lookup_is_local_in_the_sdk_so_only_the_quote_counts_against_the_limit():
    from fno.breeze_market import RateLimiter
    with install_fake_sdk():
        c = BreezeMarketClient("key", "secret", "session")
        c.limiter = RateLimiter(10 ** 6, 10 ** 6, sleep=lambda s: None)
        c.get_stock_quote("TCS")
    assert c.limiter.used_today == 1                                                  # one quote; the symbol lookup was not counted


# ---------------------------------------------------------------- websocket feed (fake SDK shaped like breeze-connect's)
class WsSdk:
    """get_stock_token_value returns a tuple, or the EXCEPTION OBJECT on failure (it does not raise); subscribe_feeds returns a dict or an
    'Exception ...' string; ticks reach the on_ticks callback as dicts, exactly as parse_data builds them for NSE cash."""
    connect_error = None
    TOKENS = {"AAA": "4.1!1001", "BBB": "4.1!1002"}
    instances = []

    def __init__(self, api_key):
        self.on_ticks = None
        self.joined, self.disconnected = [], False
        self.sio_rate_refresh_handler = None
        WsSdk.instances.append(self)

    def generate_session(self, api_secret, session_token):
        pass

    def get_names(self, exchange_code, stock_code):
        return {"isec_stock_code": stock_code} if stock_code in ("AAA", "BBB", "NOTOKEN", "BADSUB") else {}

    def ws_connect(self):
        if WsSdk.connect_error:
            raise Exception(WsSdk.connect_error)
        self.sio_rate_refresh_handler = SimpleNamespace(sio=SimpleNamespace(connected=True))

    def get_stock_token_value(self, exchange_code="", stock_code="", product_type="", expiry_date="", strike_price="", right="",
                              get_exchange_quotes=True, get_market_depth=True):
        assert exchange_code == "NSE" and product_type == "cash" and get_exchange_quotes and not get_market_depth
        return (self.TOKENS[stock_code], False) if stock_code in self.TOKENS else Exception("Stock not found")

    def subscribe_feeds(self, stock_token="", **kw):
        if stock_token == "4.1!9999":
            return "Exception while subscribing to feeds socket closed"
        self.joined.append(stock_token)
        return {"message": f"Stock {stock_token} subscribed successfully"}

    def ws_disconnect(self):
        self.disconnected = True

    def tick(self, token, last, **extra):
        data = {"symbol": token, "open": last * 0.99, "last": last, "high": last * 1.01, "low": last * 0.98, "change": 0.5, "bPrice": last - 0.05,
                "bQty": 10, "sPrice": last + 0.05, "sQty": 10, "ltq": 5, "avgPrice": last, "quotes": "Quotes Data", "ttq": 1000, "ttv": 2.5e6,
                "ltt": "Fri Nov 27 11:00:01 2026"}
        data.update(extra)
        self.on_ticks(data)


def _feed():
    WsSdk.connect_error = None
    WsSdk.instances = []
    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=WsSdk)}):
        c = _client(WsSdk)
        return c, c.feed()


def test_feed_subscribes_known_stocks_and_lists_the_ones_it_cannot():
    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=WsSdk)}):
        WsSdk.connect_error, WsSdk.instances = None, []
        feed = _client(WsSdk).feed()
        info = feed.start(["AAA", "BBB", "NOTOKEN", "UNKNOWN"])
        sdk = WsSdk.instances[0]
    assert info["subscribed"] == 2 and sdk.joined == ["4.1!1001", "4.1!1002"] and sdk.on_ticks == feed._on_tick
    assert "no feed token" in info["skipped"]["NOTOKEN"] and "Stock not found" in info["skipped"]["NOTOKEN"] and "could not map" in info["skipped"]["UNKNOWN"]


def test_feed_turns_sdk_ticks_into_quotes_and_ignores_everything_else():
    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=WsSdk)}):
        WsSdk.connect_error, WsSdk.instances = None, []
        feed = _client(WsSdk).feed()
        feed.start(["AAA", "BBB"])
        sdk = WsSdk.instances[0]
        sdk.tick("4.1!1001", 2400.5)
        sdk.tick("4.1!1002", 0)                                              # a zero last price is not a price
        sdk.tick("4.1!1002", 99, quotes="Market Depth")                      # depth, not quotes
        sdk.tick("4.1!7777", 50)                                             # a token we did not subscribe
        sdk.on_ticks({"stockCode": "x"}); sdk.on_ticks(None); sdk.on_ticks(["junk"])
        sdk.tick("4.1!1001", 2401.0, open=0, high=0, low=0)                  # before the first trade the day's range is zeros: fall back to the price
    q = feed.prices(["AAA", "BBB"])
    assert set(q) == {"AAA"} and q["AAA"]["ltp"] == 2401.0 and q["AAA"]["open"] == q["AAA"]["high"] == q["AAA"]["low"] == 2401.0
    assert q["AAA"]["ttv"] == 2.5e6 and q["AAA"]["source"] == "websocket" and feed.tick_count == 2


def test_feed_wait_returns_when_enough_have_ticked_or_at_the_timeout():
    now = [0.0]

    def sleep(s):
        now[0] += s

    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=WsSdk)}):
        WsSdk.connect_error, WsSdk.instances = None, []
        from fno.breeze_feed import BreezeFeed
        feed = BreezeFeed(_client(WsSdk), clock=lambda: now[0], sleep=sleep)
        feed.start(["AAA", "BBB"])
        sdk = WsSdk.instances[0]
        assert feed.wait(["AAA", "BBB"], timeout=3.0) == 0 and now[0] >= 3.0                  # nothing ticks: wait the full timeout
        sdk.tick("4.1!1001", 10.0)
        sdk.tick("4.1!1002", 20.0)
        before = now[0]
        assert feed.wait(["AAA", "BBB"], timeout=3.0) == 2 and now[0] == before              # everything ticked: no waiting
        assert feed.wait(["NOT_SUBSCRIBED"], timeout=3.0) == 0


def test_feed_connection_failure_is_a_market_data_error_with_the_reason_and_stop_always_disconnects():
    with patch.dict(sys.modules, {"breeze_connect": SimpleNamespace(BreezeConnect=WsSdk)}):
        WsSdk.instances = []
        WsSdk.connect_error = f"Live feed socket closed, token {TOKEN}"
        feed = _client(WsSdk).feed()
        try:
            feed.start(["AAA"])
        except MarketDataError as exc:
            assert "could not connect" in str(exc) and "socket closed" in str(exc) and TOKEN not in str(exc)
        else:
            raise AssertionError("expected a failure")
        WsSdk.connect_error = None
        feed.stop()
        assert WsSdk.instances[0].disconnected is True
        feed.stop()                                                                          # stopping twice is harmless

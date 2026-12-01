import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from fno import live_scan, service
from fno.kotak_market import KotakFatalError, KotakMarketClient


class FakeNeo:
    instances = []

    def __init__(self, consumer_key, environment):
        self.consumer_key = consumer_key
        self.environment = environment
        self.calls = []
        self.__class__.instances.append(self)

    def search_scrip(self, **kwargs):
        self.calls.append(("search_scrip", kwargs))
        if kwargs["exchange_segment"] == "nse_cm":
            rows = [{"pSymbolName": "TCS", "pTrdSymbol": "TCS-EQ", "pSymbol": "11536", "pGroup": "EQ"}]
        else:
            rows = [{"pOptionType": kwargs["option_type"], "dStrikePrice;": "100", "pSymbol": "OPT-" + kwargs["option_type"]}]
        return {"data": rows}

    def quotes(self, instrument_tokens, quote_type):
        self.calls.append(("quotes", {"instrument_tokens": instrument_tokens, "quote_type": quote_type}))
        rows = []
        for token in instrument_tokens:
            code = token["instrument_token"]
            rows.append({
                "exchange_token": code,
                "ltp": "250.5" if code == "11536" else "10.5",
                "change": "2.5",
                "per_change": "1.0",
                "last_volume": "1200",
                "lstup_time": "1763380829",
                "ohlc": {"open": "248", "high": "252", "low": "247", "close": "248"},
                "depth": {"buy": [{"price": "10.4"}], "sell": [{"price": "10.6"}]},
            })
        return {"data": rows}

    def option_chain(self, **kwargs):
        self.calls.append(("option_chain", kwargs))
        return {"data": {
            "common_data": {"mktLot": "25"},
            "call": [{"instrument": {"neoSymbol": "nse_fo|OPT-CE", "strikePrice": "100"},
                      "quote": {"ltp": "10", "volume": "200"}, "openInterest": {"current": "500"}}],
            "put": [{"instrument": {"neoSymbol": "nse_fo|OPT-PE", "strikePrice": "100"},
                     "quote": {"ltp": "9", "volume": "180"}, "openInterest": {"current": "450"}}],
        }}

    def historical_data(self, **kwargs):
        self.calls.append(("historical_data", kwargs))
        return {"data": {"candles": [["2025-01-01T09:15:00+05:30", "1", "2", "0.5", "1.5", "100", "50"]]}}


def install_fake_sdk():
    FakeNeo.instances = []
    return patch.dict(sys.modules, {"neo_api_client": SimpleNamespace(NeoAPI=FakeNeo)})


def test_kotak_market_maps_and_normalizes_read_only_quote():
    with install_fake_sdk():
        market = KotakMarketClient("consumer-key")
        quote = market.get_stock_quote("TCS")

    neo = FakeNeo.instances[0]
    assert neo.consumer_key == "consumer-key" and neo.environment == "prod"
    assert quote["provider"] == "Kotak Neo" and quote["symbol"] == "TCS"
    assert quote["ltp"] == 250.5 and quote["previous_close"] == 248
    assert quote["change"] == 2.5 and quote["open"] == 248
    assert neo.calls[0][1]["exchange_segment"] == "nse_cm"
    assert neo.calls[1][1]["quote_type"] == "all"


def test_kotak_option_chain_adds_depth_quotes_and_lot_size():
    with install_fake_sdk():
        records = KotakMarketClient("key").get_option_chain_records("TCS", "2026-12-29")

    assert [row["right"] for row in records] == ["CE", "PE"]
    assert [row["bid"] for row in records] == ["10.4", "10.4"]
    assert [row["ask"] for row in records] == ["10.6", "10.6"]
    assert records[0]["market_lot"] == 25.0 and records[1]["open_interest"] == "450"


def test_kotak_daily_history_clamps_range_and_converts_candles():
    with install_fake_sdk():
        market = KotakMarketClient("key")
        rows = market.get_daily_bars("TCS", "2020-01-01", "2025-01-01")

    request = next(call[1] for call in FakeNeo.instances[0].calls if call[0] == "historical_data")
    assert request["interval"] == "D" and request["from_date"] == "2024-07-06"
    assert request["neosymbol"] == "nse_cm|11536"
    assert rows[0]["close"] == "1.5" and rows[0]["oi"] == "50"


def test_kotak_credentials_are_redacted_and_classified_as_fatal():
    class RejectingNeo(FakeNeo):
        instances = []

        def quotes(self, **kwargs):
            raise RuntimeError("invalid consumer key secret-value")

    with patch.dict(sys.modules, {"neo_api_client": SimpleNamespace(NeoAPI=RejectingNeo)}):
        try:
            KotakMarketClient("secret-value").get_stock_quote("TCS")
        except KotakFatalError as exc:
            assert "secret-value" not in str(exc)
            assert live_scan._fatal(ValueError(str(exc)))
        else:
            raise AssertionError("invalid consumer key should be fatal")

    with patch.dict(os.environ, {}, clear=True):
        try:
            KotakMarketClient.from_env()
        except KotakFatalError as exc:
            assert live_scan._fatal(ValueError(str(exc)))
        else:
            raise AssertionError("missing Kotak consumer key should be fatal")


def test_missing_server_key_is_reported_as_an_upstream_error():
    with patch.dict(os.environ, {}, clear=True):
        try:
            service.test_kotak_connection({})
        except service.UpstreamServiceError as exc:
            assert "KOTAK_NEO_CONSUMER_KEY" in str(exc)
        else:
            raise AssertionError("missing server key should be reported")


def test_service_routes_kotak_quotes_and_connection_tests():
    market = SimpleNamespace(
        get_stock_quote=lambda symbol: {"provider": "Kotak Neo", "symbol": symbol, "ltp": 250.5},
        test_connection=lambda: None,
    )
    with tempfile.TemporaryDirectory() as data_dir:
        with patch.object(service, "_kotak_client_from_request", return_value=market) as make_client:
            quote = service.live_quote(service.Context(data_dir), {"symbol": "TCS", "provider": "kotak", "consumer_key": "temporary"})
            tested = service.test_kotak_connection({"consumer_key": "temporary"})

    assert quote["provider"] == "Kotak Neo" and tested["ok"] is True
    assert tested["message"] == "Connected to Kotak Neo."
    assert make_client.call_count == 2


def test_live_scan_uses_kotak_client_without_retaining_the_consumer_key():
    with tempfile.TemporaryDirectory() as data_dir:
        ctx = service.Context(data_dir)
        client = KotakMarketClient("temporary")
        captured = {}

        class SynchronousManager:
            def start(self, work):
                job = live_scan.LiveScanJob("job")
                job.result = work(job)
                job.state = "done"
                captured["job_result"] = job.result
                return job, True

        def fake_scan(received_ctx, req, received_client, job, service_mod):
            captured.update(ctx=received_ctx, req=req, client=received_client)
            return {"source": req["source"]}

        ctx._live = SynchronousManager()
        with patch.object(service, "_kotak_client_from_request", return_value=client), \
                patch.object(live_scan, "run_live_scan", side_effect=fake_scan):
            result = service.live_scan_start(ctx, {"source": "kotak-live", "consumer_key": "temporary"})

    assert result["state"] == "done" and captured["job_result"]["source"] == "kotak-live"
    assert captured["ctx"] is ctx and captured["client"] is client
    assert captured["client"]._stock_codes is ctx.kotak_codes
    assert captured["req"]["source"] == "kotak-live" and "consumer_key" not in captured["req"]

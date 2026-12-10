"""Tests for harness/bybit.py — Bybit V5 signing, live safety guard, and ExchangeAdapter."""
from __future__ import annotations

import json
import urllib.parse

import pytest

from harness.bybit import (
    LIVE_BASE_URL,
    TESTNET_BASE_URL,
    BybitConfig,
    BybitLiveAdapter,
    BybitTestnetAdapter,
    quantize_qty,
    sign_v5_request,
)
from harness.errors import ErrorClass
from harness.exchange import AdapterError, OrderState
from harness.models import OrderIntent, Side


def _make_intent(notional: float = 100.0, key: str = "pb-btcusdt-001") -> OrderIntent:
    return OrderIntent(
        strategy_id="proper_barrier_v1",
        symbol="BTCUSDT",
        side=Side.BUY,
        notional_usd=notional,
        max_slippage_bps=25,
        expires_at="2099-12-31T00:00:00+00:00",
        idempotency_key=key,
    ).validate()


def test_sign_v5_request_deterministic():
    sig1 = sign_v5_request(
        api_key="test-key",
        api_secret="test-secret",
        timestamp_ms=1700000000000,
        recv_window=5000,
        payload="category=linear&symbol=BTCUSDT",
    )
    sig2 = sign_v5_request(
        api_key="test-key",
        api_secret="test-secret",
        timestamp_ms=1700000000000,
        recv_window=5000,
        payload="category=linear&symbol=BTCUSDT",
    )
    assert sig1 == sig2
    assert len(sig1) == 64


def test_live_adapter_requires_explicit_confirmation():
    cfg = BybitConfig(
        api_key="k",
        api_secret="s",
        testnet=False,
        live_confirmed=False,
    )
    with pytest.raises(ValueError, match="bybit_live_not_confirmed"):
        cfg.validate()
    with pytest.raises(ValueError, match="live_adapter_requires_confirmed_live_config"):
        BybitLiveAdapter(cfg)


def test_quantize_qty_floors_to_step_and_rejects_below_min():
    assert quantize_qty(0.00259, 0.001, 0.001) == "0.002"
    assert quantize_qty(1.999, 0.01, 0.01) == "1.99"
    with pytest.raises(AdapterError) as exc_info:
        quantize_qty(0.0005, 0.001, 0.001)
    assert exc_info.value.code == 110004
    assert exc_info.value.error_class == ErrorClass.NON_RETRYABLE


def test_bybit_testnet_submit_report_and_cancel_with_mock_transport():
    calls: list[tuple[str, str, str | None]] = []

    def mock_transport(method, url, headers, body, timeout):
        parsed = urllib.parse.urlparse(url)
        body_text = body.decode("utf-8") if body else None
        calls.append((method, parsed.path, body_text))
        assert url.startswith(TESTNET_BASE_URL)

        if parsed.path == "/v5/market/instruments-info":
            return 200, json.dumps({
                "retCode": 0,
                "result": {
                    "list": [{
                        "symbol": "BTCUSDT",
                        "lotSizeFilter": {
                            "qtyStep": "0.001",
                            "minOrderQty": "0.001",
                            "maxOrderQty": "100",
                            "minNotionalValue": "5",
                        },
                        "priceFilter": {"tickSize": "0.1"},
                    }]
                },
            })
        if parsed.path == "/v5/market/tickers":
            return 200, json.dumps({
                "retCode": 0,
                "result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "50000.0"}]},
            })
        if parsed.path == "/v5/order/create":
            assert headers["X-BAPI-API-KEY"] == "k-demo"
            payload = json.loads(body_text)
            assert payload["qty"] == "0.002"
            assert payload["orderLinkId"] == "pb-btcusdt-001"
            return 200, json.dumps({"retCode": 0, "result": {"orderId": "ex-1", "orderLinkId": "pb-btcusdt-001"}})
        if parsed.path == "/v5/order/realtime":
            return 200, json.dumps({
                "retCode": 0,
                "result": {
                    "list": [{
                        "symbol": "BTCUSDT",
                        "side": "Buy",
                        "orderStatus": "Filled",
                        "cumExecQty": "0.002",
                        "avgPrice": "50010.0",
                        "cumExecValue": "100.02",
                    }]
                },
            })
        if parsed.path == "/v5/order/cancel":
            return 200, json.dumps({"retCode": 0, "result": {"orderLinkId": "pb-btcusdt-001"}})
        raise AssertionError(f"unexpected path {parsed.path}")

    cfg = BybitConfig(api_key="k-demo", api_secret="s-demo", testnet=True)
    adapter = BybitTestnetAdapter(cfg, transport=mock_transport, clock_ms=lambda: 1700000000000)

    intent = _make_intent(notional=100.0, key="pb-btcusdt-001")
    fill = adapter.submit(intent, client_order_id="pb-btcusdt-001")
    assert fill.filled_qty == 0.002
    assert fill.fill_price == 50010.0
    assert pytest.approx(fill.notional_usd, rel=1e-6) == 100.02

    report = adapter.order_report("pb-btcusdt-001")
    assert report is not None
    assert report.state == OrderState.FILLED

    ack = adapter.cancel_order("pb-btcusdt-001")
    assert ack.accepted is True


def test_bybit_error_classification_propagates_retcode():
    def err_transport(method, url, headers, body, timeout):
        parsed = urllib.parse.urlparse(url)
        assert url.startswith(LIVE_BASE_URL)
        if parsed.path == "/v5/market/instruments-info":
            return 200, json.dumps({
                "retCode": 0,
                "result": {"list": [{"symbol": "BTCUSDT", "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001"}}]},
            })
        if parsed.path == "/v5/market/tickers":
            return 200, json.dumps({"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "50000.0"}]}})
        if parsed.path == "/v5/order/create":
            return 200, json.dumps({"retCode": 10024, "retMsg": "Regulatory restriction"})
        raise AssertionError(parsed.path)

    cfg = BybitConfig(api_key="k-live", api_secret="s-live", testnet=False, live_confirmed=True)
    adapter = BybitLiveAdapter(cfg, transport=err_transport, clock_ms=lambda: 1700000000000)
    with pytest.raises(AdapterError) as exc_info:
        adapter.submit(_make_intent(), client_order_id="pb-btcusdt-001")
    assert exc_info.value.code == 10024
    assert exc_info.value.error_class == ErrorClass.NON_RETRYABLE


def test_bybit_submit_attaches_symmetric_tpsl_quantized_to_tick():
    from harness.bybit import quantize_price

    assert quantize_price(51000.04, 0.1) == "51000.0"
    assert quantize_price(48999.96, 0.1) == "49000.0"

    captured_create: list[dict] = []

    def tpsl_transport(method, url, headers, body, timeout):
        parsed = urllib.parse.urlparse(url)
        if parsed.path == "/v5/market/instruments-info":
            return 200, json.dumps({
                "retCode": 0,
                "result": {
                    "list": [{
                        "symbol": "BTCUSDT",
                        "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001"},
                        "priceFilter": {"tickSize": "0.5"},
                    }]
                },
            })
        if parsed.path == "/v5/market/tickers":
            return 200, json.dumps({
                "retCode": 0,
                "result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "50000.0", "fundingRate": "0.0003"}]},
            })
        if parsed.path == "/v5/order/create":
            captured_create.append(json.loads(body.decode("utf-8")))
            return 200, json.dumps({"retCode": 0, "result": {"orderId": "ex-tp", "orderLinkId": "pb-tp-1"}})
        if parsed.path == "/v5/order/realtime":
            return 200, json.dumps({
                "retCode": 0,
                "result": {
                    "list": [{
                        "symbol": "BTCUSDT",
                        "side": "Buy",
                        "orderStatus": "Filled",
                        "cumExecQty": "0.002",
                        "avgPrice": "50000.0",
                        "cumExecValue": "100.0",
                    }]
                },
            })
        raise AssertionError(parsed.path)

    cfg = BybitConfig(api_key="k", api_secret="s", testnet=True)
    adapter = BybitTestnetAdapter(cfg, transport=tpsl_transport, clock_ms=lambda: 1700000000000)

    snap = adapter.get_market_snapshot("BTCUSDT")
    assert snap["last_price"] == 50000.0
    assert snap["funding_rate"] == 0.0003

    adapter.submit(
        _make_intent(notional=100.0, key="pb-tp-1"),
        client_order_id="pb-tp-1",
        take_profit_pct=0.02,
        stop_loss_pct=0.02,
    )
    assert len(captured_create) == 1
    payload = captured_create[0]
    assert payload["takeProfit"] == "51000.0"
    assert payload["stopLoss"] == "49000.0"
    assert payload["tpslMode"] == "Full"
    assert payload["tpTriggerBy"] == "MarkPrice"
    assert payload["slTriggerBy"] == "MarkPrice"

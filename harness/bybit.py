"""bybit.py — Bybit V5 REST 어댑터 (BybitTestnetAdapter / BybitLiveAdapter).

harness/exchange.py 의 ExchangeAdapter 프로토콜을 구현한다:
- submit(intent, client_order_id, take_profit_pct=..., stop_loss_pct=..., reduce_only=..., base_qty=...):
  신규 진입은 intent.max_slippage_bps 로 가격 상한을 건 지정가 IOC(체결 안 된 잔량은
  즉시 취소), 청산(reduce_only=True)은 체결 우선 시장가 + reduceOnly. linear 진입에는
  선택적 대칭 TP/SL 자동 부착. 송신 후 상태 조회 → Fill 반환
- order_report(client_order_id): 주문 상태 5분류 스냅샷(OrderReport | None)
- order_status(client_order_id): 체결 영수증(Fill | None)
- cancel_order(client_order_id): 취소 요청 → CancelAck

안전장치:
- API 키·시크릿은 환경변수(BYBIT_API_KEY, BYBIT_API_SECRET)로만 주입. 리포 저장 금지.
- BybitLiveAdapter(testnet=False) 는 explicit live_confirmed=True 또는
  환경변수 BYBIT_LIVE_CONFIRM=YES 없이는 인스턴스화·송신을 차단한다.
- 모든 HTTP 요청은 HMAC-SHA256 V5 서명 규격을 따르며, transport 주입으로
  네트워크 없는 결정적 단위 테스트가 가능하다.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from harness.diagnostics import InstrumentRules
from harness.exchange import (
    AdapterError,
    CancelAck,
    Fill,
    OrderReport,
    OrderState,
)
from harness.models import OrderIntent, Side

TESTNET_BASE_URL = "https://api-testnet.bybit.com"
LIVE_BASE_URL = "https://api.bybit.com"

# Transport signature: (method, url, headers, body_bytes, timeout) -> (status_code, raw_json_text)
HttpTransport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, str]]

_BYBIT_STATUS_MAP: dict[str, OrderState] = {
    "New": OrderState.OPEN,
    "Untriggered": OrderState.OPEN,
    "Triggered": OrderState.OPEN,
    "PartiallyFilled": OrderState.PARTIALLY_FILLED,
    "Filled": OrderState.FILLED,
    "Cancelled": OrderState.CANCELED,
    "PartiallyFilledCanceled": OrderState.CANCELED,
    "Deactivated": OrderState.CANCELED,
    "Rejected": OrderState.REJECTED,
}


def default_http_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return int(exc.code), raw
    except urllib.error.URLError as exc:
        raise AdapterError(f"bybit_network_error: {exc.reason}", retryable=True) from exc
    except TimeoutError as exc:
        raise AdapterError("bybit_request_timeout", retryable=True) from exc


def sign_v5_request(
    *,
    api_key: str,
    api_secret: str,
    timestamp_ms: int,
    recv_window: int,
    payload: str,
) -> str:
    """Bybit V5 HMAC-SHA256 signature: HMAC(secret, ts + api_key + recv_window + payload)."""
    plain = f"{timestamp_ms}{api_key}{recv_window}{payload}"
    return hmac.new(
        api_secret.encode("utf-8"),
        plain.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def quantize_qty(raw_qty: float, qty_step: float, min_qty: float) -> str:
    """Floor raw_qty to qty_step precision and validate >= min_qty."""
    if not math.isfinite(raw_qty) or raw_qty <= 0.0:
        raise AdapterError("bybit_qty_not_positive", retryable=False, code=110004)
    if qty_step <= 0.0:
        raise AdapterError("bybit_qty_step_invalid", retryable=False, code=110004)

    steps = math.floor((raw_qty + 1e-12) / qty_step)
    qty = steps * qty_step
    if qty < min_qty - 1e-12:
        raise AdapterError(
            f"bybit_qty_below_minimum: qty={qty} < min={min_qty}",
            retryable=False,
            code=110004,
        )

    step_str = f"{qty_step:.12f}".rstrip("0").rstrip(".")
    decimals = len(step_str.split(".")[1]) if "." in step_str else 0
    return f"{qty:.{decimals}f}"


def quantize_limit_price(raw_price: float, tick_size: float | None, side: Side) -> str:
    """슬리피지 상한 가격을 틱 단위로 맞춘다 — 상한을 넘지 않는 쪽으로 반올림.

    매수 상한은 내림, 매도 하한은 올림 — 틱 반올림 때문에 허용 슬리피지를
    넘는 가격에 체결되는 일이 없다.
    """
    if not math.isfinite(raw_price) or raw_price <= 0.0:
        raise AdapterError("bybit_price_not_positive", retryable=False, code=110004)
    tick = float(tick_size) if (tick_size is not None and tick_size > 0.0) else 0.01
    if Side(side) is Side.BUY:
        ticks = math.floor(raw_price / tick + 1e-9)
    else:
        ticks = math.ceil(raw_price / tick - 1e-9)
    price = max(ticks * tick, tick)
    tick_str = f"{tick:.12f}".rstrip("0").rstrip(".")
    decimals = len(tick_str.split(".")[1]) if "." in tick_str else 0
    return f"{price:.{decimals}f}"


def quantize_price(raw_price: float, tick_size: float | None) -> str:
    """Round raw_price to nearest tick_size precision for TP/SL order attachment."""
    if not math.isfinite(raw_price) or raw_price <= 0.0:
        raise AdapterError("bybit_price_not_positive", retryable=False, code=110004)
    tick = float(tick_size) if (tick_size is not None and tick_size > 0.0) else 0.01
    ticks = round(raw_price / tick)
    price = max(ticks * tick, tick)
    tick_str = f"{tick:.12f}".rstrip("0").rstrip(".")
    decimals = len(tick_str.split(".")[1]) if "." in tick_str else 0
    return f"{price:.{decimals}f}"


@dataclass(frozen=True)
class LivePosition:
    """거래소가 보고한 열린 포지션 (size > 0 만)."""

    symbol: str
    side: Side
    size: float
    notional_usd: float
    created_ms: int
    leverage: float


@dataclass(frozen=True)
class BybitConfig:
    api_key: str
    api_secret: str
    testnet: bool = True
    category: str = "linear"
    recv_window: int = 5000
    timeout_seconds: float = 10.0
    live_confirmed: bool = False

    @property
    def base_url(self) -> str:
        return TESTNET_BASE_URL if self.testnet else LIVE_BASE_URL

    def validate(self) -> "BybitConfig":
        if not self.api_key or not self.api_key.strip():
            raise ValueError("bybit_api_key_missing")
        if not self.api_secret or not self.api_secret.strip():
            raise ValueError("bybit_api_secret_missing")
        if self.category not in ("linear", "spot", "inverse"):
            raise ValueError("bybit_category_invalid")
        if self.recv_window < 1000 or self.recv_window > 60000:
            raise ValueError("bybit_recv_window_out_of_bounds")
        if not self.testnet and not self.live_confirmed:
            raise ValueError("bybit_live_not_confirmed")
        return self

    @classmethod
    def from_env(
        cls,
        *,
        testnet: bool = True,
        category: str = "linear",
        live_confirmed: bool | None = None,
    ) -> "BybitConfig":
        key = os.environ.get("BYBIT_API_KEY", "").strip()
        secret = os.environ.get("BYBIT_API_SECRET", "").strip()
        if live_confirmed is None:
            confirmed = os.environ.get("BYBIT_LIVE_CONFIRM", "").strip().upper() == "YES"
        else:
            confirmed = bool(live_confirmed)
        return cls(
            api_key=key,
            api_secret=secret,
            testnet=testnet,
            category=category,
            live_confirmed=confirmed,
        ).validate()


class BybitAdapter:
    """Bybit V5 REST API ExchangeAdapter implementation."""

    def __init__(
        self,
        config: BybitConfig,
        *,
        transport: HttpTransport | None = None,
        clock_ms: Callable[[], int] | None = None,
        sleep: Callable[[float], None] | None = None,
        report_poll_attempts: int = 3,
        report_poll_interval_seconds: float = 0.3,
    ) -> None:
        self.config = config.validate()
        self._transport = transport or default_http_transport
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        # transport 를 주입한 테스트는 실제로 잠들지 않는다.
        self._sleep = sleep or (time.sleep if transport is None else (lambda _s: None))
        self._report_poll_attempts = max(1, int(report_poll_attempts))
        self._report_poll_interval = max(0.0, float(report_poll_interval_seconds))
        self._symbol_by_client_id: dict[str, str] = {}
        self._requested_notional_by_client_id: dict[str, float] = {}
        self._instrument_cache: dict[str, InstrumentRules] = {}

    # -- Low-level V5 HTTP -------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        query = ""
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            query = urllib.parse.urlencode(clean)
        url = f"{self.config.base_url}{path}" + (f"?{query}" if query else "")

        body_str = ""
        body_bytes: bytes | None = None
        if body is not None:
            body_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
            body_bytes = body_str.encode("utf-8")

        headers: dict[str, str] = {
            "User-Agent": "DaeguTradingHarness/1.0",
            "Content-Type": "application/json",
        }
        if auth:
            ts = int(self._clock_ms())
            payload = query if method.upper() == "GET" else body_str
            sig = sign_v5_request(
                api_key=self.config.api_key,
                api_secret=self.config.api_secret,
                timestamp_ms=ts,
                recv_window=self.config.recv_window,
                payload=payload,
            )
            headers["X-BAPI-API-KEY"] = self.config.api_key
            headers["X-BAPI-TIMESTAMP"] = str(ts)
            headers["X-BAPI-RECV-WINDOW"] = str(self.config.recv_window)
            headers["X-BAPI-SIGN"] = sig

        status, raw = self._transport(
            method.upper(), url, headers, body_bytes, self.config.timeout_seconds
        )
        if status >= 500 or status == 429:
            raise AdapterError(f"bybit_http_{status}: {raw}", retryable=True)
        if status >= 400:
            raise AdapterError(f"bybit_http_{status}: {raw}", retryable=False)

        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise AdapterError(f"bybit_invalid_json: {raw[:120]}", retryable=True) from exc

        ret_code = data.get("retCode", -1)
        if ret_code != 0:
            ret_msg = str(data.get("retMsg", "unknown_error"))
            raise AdapterError(
                f"bybit_ret_{ret_code}: {ret_msg}",
                code=ret_code,
            )
        return data.get("result") or {}

    # -- Market & Account Read-Only Helpers --------------------------------

    def get_market_snapshot(self, symbol: str) -> dict[str, float]:
        """Return latest price and 8h funding rate from /v5/market/tickers."""
        res = self._request(
            "GET",
            "/v5/market/tickers",
            params={"category": self.config.category, "symbol": symbol},
            auth=False,
        )
        items = res.get("list") or []
        if not items:
            raise AdapterError(f"bybit_ticker_missing:{symbol}", retryable=True)
        row = items[0]
        price = float(row.get("lastPrice") or row.get("markPrice") or 0.0)
        if not math.isfinite(price) or price <= 0.0:
            raise AdapterError(f"bybit_ticker_invalid:{symbol}", retryable=True)
        raw_fr = row.get("fundingRate")
        funding_rate = float(raw_fr) if raw_fr not in (None, "") else 0.0
        return {"last_price": price, "funding_rate": funding_rate}

    def get_ticker_price(self, symbol: str) -> float:
        return self.get_market_snapshot(symbol)["last_price"]

    def get_instrument_rules(self, symbol: str) -> InstrumentRules:
        if symbol in self._instrument_cache:
            return self._instrument_cache[symbol]
        res = self._request(
            "GET",
            "/v5/market/instruments-info",
            params={"category": self.config.category, "symbol": symbol},
            auth=False,
        )
        items = res.get("list") or []
        if not items:
            raise AdapterError(f"bybit_instrument_missing:{symbol}", retryable=False)
        lot = items[0].get("lotSizeFilter") or {}
        price_filter = items[0].get("priceFilter") or {}
        qty_step = float(lot.get("qtyStep") or lot.get("basePrecision") or 0.001)
        min_qty = float(lot.get("minOrderQty") or qty_step)
        max_qty = lot.get("maxOrderQty")
        min_notional = float(lot.get("minNotionalValue") or 5.0)
        tick_size = price_filter.get("tickSize")
        rules = InstrumentRules(
            symbol=symbol,
            min_order_qty=min_qty,
            qty_step=qty_step,
            min_notional_usd=min_notional,
            max_order_qty=float(max_qty) if max_qty else None,
            tick_size=float(tick_size) if tick_size else None,
        ).validate()
        self._instrument_cache[symbol] = rules
        return rules

    def get_account_equity(self) -> float:
        """통합계좌 총자산(totalEquity, USD) — 드로다운·비중 검사의 기준."""
        res = self._request(
            "GET",
            "/v5/account/wallet-balance",
            params={"accountType": "UNIFIED"},
            auth=True,
        )
        accts = res.get("list") or []
        if not accts:
            raise AdapterError("bybit_wallet_missing", retryable=True)
        raw = accts[0].get("totalEquity")
        equity = float(raw) if raw not in (None, "") else float("nan")
        if not math.isfinite(equity) or equity < 0.0:
            raise AdapterError("bybit_total_equity_invalid", retryable=True)
        return equity

    def get_positions(self, symbol: str | None = None) -> list[LivePosition]:
        """열린 포지션 목록 (linear/inverse). size 0 인 행은 제외한다."""
        if self.config.category == "spot":
            raise AdapterError("bybit_positions_not_supported_for_spot", retryable=False)
        params: dict[str, Any] = {"category": self.config.category, "limit": 200}
        if symbol:
            params["symbol"] = symbol
        else:
            params["settleCoin"] = "USDT"
        res = self._request("GET", "/v5/position/list", params=params, auth=True)
        positions: list[LivePosition] = []
        for row in res.get("list") or []:
            size = float(row.get("size") or 0.0)
            if size <= 0.0:
                continue
            raw_side = str(row.get("side") or "")
            if raw_side not in ("Buy", "Sell"):
                raise AdapterError(f"bybit_position_side_unknown:{raw_side}", retryable=False)
            positions.append(
                LivePosition(
                    symbol=str(row.get("symbol")),
                    side=Side.BUY if raw_side == "Buy" else Side.SELL,
                    size=size,
                    notional_usd=abs(float(row.get("positionValue") or 0.0)),
                    created_ms=int(row.get("createdTime") or 0),
                    leverage=float(row.get("leverage") or 1.0),
                )
            )
        return positions

    def get_symbol_leverage(self, symbol: str) -> float:
        """심볼에 설정된 레버리지 — 포지션이 없어도 position/list 가 설정값을 준다."""
        res = self._request(
            "GET",
            "/v5/position/list",
            params={"category": self.config.category, "symbol": symbol},
            auth=True,
        )
        rows = res.get("list") or []
        if not rows:
            raise AdapterError(f"bybit_leverage_missing:{symbol}", retryable=True)
        lev = float(rows[0].get("leverage") or 0.0)
        if not math.isfinite(lev) or lev <= 0.0:
            raise AdapterError(f"bybit_leverage_invalid:{symbol}", retryable=True)
        return lev

    def get_wallet_balance(self, coin: str = "USDT") -> float:
        res = self._request(
            "GET",
            "/v5/account/wallet-balance",
            params={"accountType": "UNIFIED", "coin": coin},
            auth=True,
        )
        accts = res.get("list") or []
        if not accts:
            return 0.0
        for c in accts[0].get("coin") or []:
            if c.get("coin") == coin:
                avail = c.get("availableToWithdraw") or c.get("walletBalance") or "0"
                return float(avail)
        return 0.0

    def get_klines(self, symbol: str, interval: str = "60", limit: int = 200) -> list[float]:
        """Return chronological close prices from Bybit V5 market klines."""
        res = self._request(
            "GET",
            "/v5/market/kline",
            params={
                "category": self.config.category,
                "symbol": symbol,
                "interval": interval,
                "limit": limit,
            },
            auth=False,
        )
        rows = res.get("list") or []
        if not rows:
            raise AdapterError(f"bybit_klines_empty:{symbol}", retryable=True)
        # Bybit returns newest first -> reverse to chronological order
        return [float(r[4]) for r in reversed(rows)]

    def get_closed_klines(
        self, symbol: str, interval: str = "60", limit: int = 200
    ) -> list[tuple[int, float]]:
        """완성된 봉만 (시작시각 ms, 종가) 시간순으로 — 진행 중인 봉은 버린다.

        Bybit 은 가장 최신 행에 아직 닫히지 않은 봉을 준다. 그 종가는 계속 바뀌므로
        신호·검증에 쓰면 같은 시간 안에서도 판단이 흔들린다.
        """
        res = self._request(
            "GET",
            "/v5/market/kline",
            params={
                "category": self.config.category,
                "symbol": symbol,
                "interval": interval,
                "limit": limit,
            },
            auth=False,
        )
        rows = res.get("list") or []
        if len(rows) < 2:
            raise AdapterError(f"bybit_klines_empty:{symbol}", retryable=True)
        chronological = [(int(r[0]), float(r[4])) for r in reversed(rows)]
        return chronological[:-1]

    # -- ExchangeAdapter Interface -----------------------------------------

    def submit(
        self,
        intent: OrderIntent,
        client_order_id: str,
        *,
        take_profit_pct: float | None = None,
        stop_loss_pct: float | None = None,
        reduce_only: bool = False,
        base_qty: float | None = None,
    ) -> Fill:
        intent.validate()
        rules = self.get_instrument_rules(intent.symbol)
        price = self.get_ticker_price(intent.symbol)
        if base_qty is not None:
            # 헤지·청산은 수량으로 맞춘다 — 금액/가격 환산은 레그마다 어긋난다.
            raw_qty = float(base_qty)
        else:
            raw_qty = float(intent.notional_usd) / price
        qty_str = quantize_qty(raw_qty, rules.qty_step, rules.min_order_qty)

        side_enum = Side(intent.side)
        side_str = "Buy" if side_enum == Side.BUY else "Sell"
        self._symbol_by_client_id[client_order_id] = intent.symbol
        self._requested_notional_by_client_id[client_order_id] = float(qty_str) * price

        body: dict[str, Any] = {
            "category": self.config.category,
            "symbol": intent.symbol,
            "side": side_str,
            "qty": qty_str,
            "orderLinkId": client_order_id,
        }
        if reduce_only:
            # 청산은 체결 우선(시장가). reduceOnly 가 있으면 포지션이 이미 닫혀 있을 때
            # 거래소가 거부한다 — 반대 방향 포지션이 새로 열리지 않는다.
            body["orderType"] = "Market"
            if self.config.category in ("linear", "inverse"):
                body["reduceOnly"] = True
            elif self.config.category == "spot":
                body["marketUnit"] = "baseCoin"
        else:
            # 신규 진입은 intent.max_slippage_bps 를 가격 상한으로 쓰는 지정가 IOC.
            # 상한 안에서 체결되지 않은 잔량은 즉시 취소된다(호가가 얇을 때 보호).
            slip = float(intent.max_slippage_bps) / 10_000.0
            raw_limit = price * (1.0 + slip) if side_enum == Side.BUY else price * (1.0 - slip)
            body["orderType"] = "Limit"
            body["timeInForce"] = "IOC"
            body["price"] = quantize_limit_price(raw_limit, rules.tick_size, side_enum)

        # Attach symmetric or custom TP/SL on linear perp entries (MarkPrice triggered)
        if self.config.category == "linear" and not reduce_only and (
            take_profit_pct is not None or stop_loss_pct is not None
        ):
            if take_profit_pct is not None:
                if not 0.001 <= take_profit_pct <= 0.50:
                    raise AdapterError("bybit_tp_pct_out_of_bounds", retryable=False, code=110004)
                tp_raw = price * (1.0 + take_profit_pct) if side_enum == Side.BUY else price * (1.0 - take_profit_pct)
                body["takeProfit"] = quantize_price(tp_raw, rules.tick_size)
                body["tpTriggerBy"] = "MarkPrice"
            if stop_loss_pct is not None:
                if not 0.001 <= stop_loss_pct <= 0.50:
                    raise AdapterError("bybit_sl_pct_out_of_bounds", retryable=False, code=110004)
                sl_raw = price * (1.0 - stop_loss_pct) if side_enum == Side.BUY else price * (1.0 + stop_loss_pct)
                body["stopLoss"] = quantize_price(sl_raw, rules.tick_size)
                body["slTriggerBy"] = "MarkPrice"
            body["tpslMode"] = "Full"

        self._request("POST", "/v5/order/create", body=body, auth=True)

        report = None
        for attempt in range(self._report_poll_attempts):
            report = self.order_report(client_order_id)
            if report is not None:
                break
            if attempt + 1 < self._report_poll_attempts:
                self._sleep(self._report_poll_interval)
        if report is not None:
            fill = report.to_fill()
            if fill is not None:
                return fill
        return Fill(
            client_order_id=client_order_id,
            symbol=intent.symbol,
            side=side_enum,
            notional_usd=0.0,
            fill_price=price,
            filled_qty=0.0,
        )

    def _parse_order_row(self, row: dict[str, Any], client_order_id: str) -> OrderReport:
        raw_status = str(row.get("orderStatus") or "New")
        state = _BYBIT_STATUS_MAP.get(raw_status, OrderState.OPEN)
        symbol = str(row.get("symbol") or self._symbol_by_client_id.get(client_order_id, ""))
        raw_side = str(row.get("side") or "Buy").lower()
        side = Side.BUY if raw_side == "buy" else Side.SELL
        filled_qty = float(row.get("cumExecQty") or 0.0)
        avg_price = float(row.get("avgPrice") or 0.0)
        if avg_price <= 0.0:
            avg_price = float(row.get("price") or 0.0)
        req_notional = self._requested_notional_by_client_id.get(client_order_id)
        if req_notional is None:
            req_notional = float(row.get("cumExecValue") or 0.0)
        reason = row.get("rejectReason") or row.get("cancelType") or None
        return OrderReport(
            client_order_id=client_order_id,
            state=state,
            symbol=symbol,
            side=side,
            filled_qty=filled_qty,
            avg_price=avg_price,
            requested_notional_usd=float(req_notional),
            reason=str(reason) if reason else None,
        )

    def order_report(self, client_order_id: str) -> OrderReport | None:
        symbol = self._symbol_by_client_id.get(client_order_id)
        params: dict[str, Any] = {
            "category": self.config.category,
            "orderLinkId": client_order_id,
        }
        if symbol:
            params["symbol"] = symbol

        res = self._request("GET", "/v5/order/realtime", params=params, auth=True)
        items = res.get("list") or []
        if not items:
            hist = self._request("GET", "/v5/order/history", params=params, auth=True)
            items = hist.get("list") or []
        if not items:
            return None
        row = items[0]
        if row.get("symbol"):
            self._symbol_by_client_id[client_order_id] = str(row["symbol"])
        return self._parse_order_row(row, client_order_id)

    def order_status(self, client_order_id: str) -> Fill | None:
        report = self.order_report(client_order_id)
        return report.to_fill() if report is not None else None

    def cancel_order(self, client_order_id: str) -> CancelAck:
        symbol = self._symbol_by_client_id.get(client_order_id)
        if not symbol:
            report = self.order_report(client_order_id)
            if report is None:
                return CancelAck(client_order_id, False, "order_not_found")
            symbol = report.symbol

        try:
            self._request(
                "POST",
                "/v5/order/cancel",
                body={
                    "category": self.config.category,
                    "symbol": symbol,
                    "orderLinkId": client_order_id,
                },
                auth=True,
            )
            return CancelAck(client_order_id, True, "bybit_cancel_accepted")
        except AdapterError as exc:
            return CancelAck(client_order_id, False, str(exc))


class BybitTestnetAdapter(BybitAdapter):
    """Bybit Testnet convenience adapter (reads env vars if config omitted)."""

    def __init__(
        self,
        config: BybitConfig | None = None,
        *,
        category: str = "linear",
        transport: HttpTransport | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        cfg = config or BybitConfig.from_env(testnet=True, category=category)
        if not cfg.testnet:
            raise ValueError("testnet_adapter_requires_testnet_true")
        super().__init__(cfg, transport=transport, clock_ms=clock_ms)


class BybitLiveAdapter(BybitAdapter):
    """Bybit Live adapter — requires explicit live_confirmed=True (or BYBIT_LIVE_CONFIRM=YES)."""

    def __init__(
        self,
        config: BybitConfig | None = None,
        *,
        category: str = "linear",
        transport: HttpTransport | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        cfg = config or BybitConfig.from_env(testnet=False, category=category)
        if cfg.testnet or not cfg.live_confirmed:
            raise ValueError("live_adapter_requires_confirmed_live_config")
        super().__init__(cfg, transport=transport, clock_ms=clock_ms)

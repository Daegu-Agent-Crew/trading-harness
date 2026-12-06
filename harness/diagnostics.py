"""diagnostics.py — 현물 retCode 10024 차단 원인 판별 (P0 잔여, 읽기 전용)

목적: 현물 1차 레그가 10024 로 거절됐을 때 '무엇을 고쳐야 하는지'를 주문을 다시
보내지 않고 판별한다. 10024 는 거래소의 규제·리스크 차단 계열이라 재시도로 풀리지
않는다(errors.ErrorClass.NON_RETRYABLE). 원인을 모른 채 반복 송신하는 것이
P0 사고(1차 체결 후 2차 차단 → 맨몸 노출)의 시작이므로, 진단은 읽기 전용으로
끝내고 사람이 고칠 항목을 남긴다.

읽기 전용 계약
- 이 모듈에는 송신(submit)·취소(cancel)·상태 변경 함수가 없다. 네트워크 호출도 없다.
- 입력은 이미 수집된 스냅샷(주문 조건·상품 규칙·계정 상태·응답 message)뿐이며,
  판정은 순수 함수다 — 같은 입력이면 같은 findings 순서.
- 수집(상품 규칙 조회·잔고 조회)은 호출자(운영)의 읽기 전용 조회 몫이다.

판정 우선순위
1) 거래소 응답 message 가 원인을 직접 지목하면 그것이 최우선(증거가 가장 강하다).
2) 수집된 수치가 규칙을 위반하면 구조적 원인(수량 하한·단위·명목 하한·가격 tick·
   잔고 부족·지역 차단·API 권한).
3) 어느 것도 맞지 않으면 UNKNOWN — 추가로 수집해야 할 항목을 evidence 에 남긴다.
   (UNKNOWN 을 추측으로 채우지 않는다. 10024 는 '모른다'도 유효한 판정이다.)
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

from harness.models import Side, is_usdt_pair

SPOT_BLOCK_CODE = 10024


class DiagnosticInputError(ValueError):
    """진단 입력 계약 위반 — 잘못된 스냅샷으로 판정하지 않는다."""


class SpotRejectionCause(str, Enum):
    """현물 주문 차단 원인 후보 — 사람이 고칠 수 있는 항목 단위."""

    REGULATORY_BLOCK = "REGULATORY_BLOCK"          # 지역·규제상 현물 거래 불가
    API_PERMISSION_MISSING = "API_PERMISSION_MISSING"  # API 키에 현물 권한 없음
    ACCOUNT_MODE_MISMATCH = "ACCOUNT_MODE_MISMATCH"    # 계정 모드와 상품 불일치
    INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"      # 사용 가능 잔고 부족
    QTY_BELOW_MINIMUM = "QTY_BELOW_MINIMUM"            # 최소 주문 수량 미만
    QTY_ABOVE_MAXIMUM = "QTY_ABOVE_MAXIMUM"            # 최대 주문 수량 초과
    QTY_NOT_ON_STEP = "QTY_NOT_ON_STEP"                # 수량 단위(step) 불일치
    NOTIONAL_BELOW_MINIMUM = "NOTIONAL_BELOW_MINIMUM"  # 최소 주문 금액 미만
    PRICE_OUT_OF_RANGE = "PRICE_OUT_OF_RANGE"          # 가격 범위·tick 불일치
    UNKNOWN = "UNKNOWN"                                # 수집만으로 판정 불가


_MESSAGE_CAUSES = (
    # (토큰 묶음, 원인) — 위에서부터 먼저 매칭. 메시지는 소문자로 비교한다.
    (("minimum order quantity", "min order qty", "qty below", "below the minimum", "minimum qty"), SpotRejectionCause.QTY_BELOW_MINIMUM),
    (("multiple of", "qty step", "step size", "precision"), SpotRejectionCause.QTY_NOT_ON_STEP),
    (("minimum order amount", "min notional", "order value", "minimum notional"), SpotRejectionCause.NOTIONAL_BELOW_MINIMUM),
    (("insufficient balance", "insufficient available", "balance is not enough"), SpotRejectionCause.INSUFFICIENT_BALANCE),
    (("not available in your", "region", "restricted", "compliance", "regulatory"), SpotRejectionCause.REGULATORY_BLOCK),
    (("permission", "api key", "unauthorized"), SpotRejectionCause.API_PERMISSION_MISSING),
    (("account mode", "unified account"), SpotRejectionCause.ACCOUNT_MODE_MISMATCH),
    (("price", "tick"), SpotRejectionCause.PRICE_OUT_OF_RANGE),
)


@dataclass(frozen=True)
class InstrumentRules:
    """상품 규칙 스냅샷 — 호출자가 읽기 전용으로 조회해 넘긴다."""

    symbol: str
    min_order_qty: float
    qty_step: float
    min_notional_usd: float
    max_order_qty: float | None = None
    tick_size: float | None = None

    def validate(self) -> "InstrumentRules":
        if not is_usdt_pair(self.symbol):
            raise DiagnosticInputError("rules_symbol_not_usdt_pair:" + str(self.symbol))
        for name in ("min_order_qty", "qty_step", "min_notional_usd"):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0.0:
                raise DiagnosticInputError("rules_" + name + "_not_positive")
        if self.max_order_qty is not None:
            maximum = float(self.max_order_qty)
            if not math.isfinite(maximum) or maximum <= 0.0:
                raise DiagnosticInputError("rules_max_order_qty_not_positive")
            if maximum < float(self.min_order_qty):
                raise DiagnosticInputError("rules_max_below_min")
        if self.tick_size is not None:
            tick = float(self.tick_size)
            if not math.isfinite(tick) or tick <= 0.0:
                raise DiagnosticInputError("rules_tick_size_not_positive")
        return self


@dataclass(frozen=True)
class SpotOrderProbe:
    """거절된(또는 보내려던) 현물 주문의 읽기 전용 스냅샷.

    qty·price 를 모르면 해당 수치 판정은 건너뛴다(추측하지 않는다).
    """

    symbol: str
    side: str
    notional_usd: float
    qty: float | None = None
    price: float | None = None
    available_balance_usd: float | None = None
    market_tradable_in_region: bool | None = None
    api_key_spot_permission: bool | None = None
    account_mode: str | None = None

    def validate(self) -> "SpotOrderProbe":
        if not is_usdt_pair(self.symbol):
            raise DiagnosticInputError("probe_symbol_not_usdt_pair:" + str(self.symbol))
        try:
            Side(self.side)
        except ValueError:
            raise DiagnosticInputError("probe_side_invalid") from None
        notional = float(self.notional_usd)
        if not math.isfinite(notional) or notional <= 0.0:
            raise DiagnosticInputError("probe_notional_not_positive")
        for name in ("qty", "price", "available_balance_usd"):
            raw = getattr(self, name)
            if raw is None:
                continue
            value = float(raw)
            if not math.isfinite(value) or value < 0.0:
                raise DiagnosticInputError("probe_" + name + "_invalid")
            if name != "available_balance_usd" and value <= 0.0:
                raise DiagnosticInputError("probe_" + name + "_not_positive")
        for name in ("market_tradable_in_region", "api_key_spot_permission"):
            raw = getattr(self, name)
            if raw is not None and not isinstance(raw, bool):
                raise DiagnosticInputError("probe_" + name + "_not_bool")
        if self.account_mode is not None and not isinstance(self.account_mode, str):
            raise DiagnosticInputError("probe_account_mode_not_string")
        return self


@dataclass(frozen=True)
class CauseFinding:
    """원인 후보 1건 + 사람이 읽을 근거. message_confirmed 는 거래소 응답이 지목한 경우."""

    cause: SpotRejectionCause
    evidence: str
    message_confirmed: bool = False


@dataclass(frozen=True)
class SpotRejectionDiagnosis:
    """진단 결과 — primary_cause 는 findings[0], findings 는 우선순위 순."""

    error_code: int
    primary_cause: SpotRejectionCause
    findings: tuple[CauseFinding, ...]
    read_only: bool = True

    def summary(self) -> str:
        parts = [self.primary_cause.value]
        parts.extend(f.cause.value for f in self.findings[1:])
        return " / ".join(parts)

    def to_dict(self) -> dict:
        return {
            "error_code": self.error_code,
            "primary_cause": self.primary_cause.value,
            "read_only": self.read_only,
            "findings": [
                {
                    "cause": f.cause.value,
                    "evidence": f.evidence,
                    "message_confirmed": f.message_confirmed,
                }
                for f in self.findings
            ],
        }


def _message_findings(message: str) -> list[CauseFinding]:
    text = str(message or "").lower()
    if not text:
        return []
    findings: list[CauseFinding] = []
    seen: set[SpotRejectionCause] = set()
    for tokens, cause in _MESSAGE_CAUSES:
        if cause in seen:
            continue
        for token in tokens:
            if token in text:
                findings.append(
                    CauseFinding(
                        cause=cause,
                        evidence="response_message_matches:'" + token + "'",
                        message_confirmed=True,
                    )
                )
                seen.add(cause)
                break
    return findings


def _structural_findings(
    probe: SpotOrderProbe, rules: InstrumentRules
) -> list[CauseFinding]:
    findings: list[CauseFinding] = []
    if probe.market_tradable_in_region is False:
        findings.append(
            CauseFinding(
                SpotRejectionCause.REGULATORY_BLOCK,
                "region_flag=false:" + probe.symbol,
            )
        )
    if probe.api_key_spot_permission is False:
        findings.append(
            CauseFinding(
                SpotRejectionCause.API_PERMISSION_MISSING,
                "api_key_spot_permission=false",
            )
        )
    if probe.account_mode is not None:
        mode = probe.account_mode.strip().upper()
        if mode in ("CLASSIC", "CONTRACT_ONLY", "ISOLATED_MARGIN_ONLY"):
            findings.append(
                CauseFinding(
                    SpotRejectionCause.ACCOUNT_MODE_MISMATCH,
                    "account_mode=" + probe.account_mode,
                )
            )
    if probe.qty is not None:
        qty = float(probe.qty)
        step = float(rules.qty_step)
        if qty < float(rules.min_order_qty) - step * 1e-9:
            findings.append(
                CauseFinding(
                    SpotRejectionCause.QTY_BELOW_MINIMUM,
                    "qty="
                    + repr(qty)
                    + "<min_order_qty="
                    + repr(float(rules.min_order_qty)),
                )
            )
        elif rules.max_order_qty is not None and qty > float(rules.max_order_qty) + step * 1e-9:
            findings.append(
                CauseFinding(
                    SpotRejectionCause.QTY_ABOVE_MAXIMUM,
                    "qty="
                    + repr(qty)
                    + ">max_order_qty="
                    + repr(float(rules.max_order_qty)),
                )
            )
        else:
            remainder = _step_remainder(qty, step)
            if remainder > step * 1e-9:
                findings.append(
                    CauseFinding(
                        SpotRejectionCause.QTY_NOT_ON_STEP,
                        "qty="
                        + repr(qty)
                        + " step="
                        + repr(step)
                        + " remainder="
                        + repr(remainder),
                    )
                )
    if float(probe.notional_usd) < float(rules.min_notional_usd) - 1e-9:
        findings.append(
            CauseFinding(
                SpotRejectionCause.NOTIONAL_BELOW_MINIMUM,
                "notional_usd="
                + repr(float(probe.notional_usd))
                + "<min_notional_usd="
                + repr(float(rules.min_notional_usd)),
            )
        )
    if probe.price is not None and rules.tick_size is not None:
        tick = float(rules.tick_size)
        if _step_remainder(float(probe.price), tick) > tick * 1e-9:
            findings.append(
                CauseFinding(
                    SpotRejectionCause.PRICE_OUT_OF_RANGE,
                    "price="
                    + repr(float(probe.price))
                    + " tick_size="
                    + repr(tick),
                )
            )
    if (
        probe.available_balance_usd is not None
        and Side(probe.side) is Side.BUY
        and float(probe.available_balance_usd) < float(probe.notional_usd) - 1e-9
    ):
        findings.append(
            CauseFinding(
                SpotRejectionCause.INSUFFICIENT_BALANCE,
                "available_balance_usd="
                + repr(float(probe.available_balance_usd))
                + "<notional_usd="
                + repr(float(probe.notional_usd)),
            )
        )
    return findings


def _step_remainder(value: float, step: float) -> float:
    """value 를 step 으로 나눈 나머지(부동소수 오차 흡수) — 단위 위반 판정용."""
    ratio = value / step
    return abs(ratio - round(ratio)) * step


def diagnose_spot_10024(
    probe: SpotOrderProbe,
    rules: InstrumentRules | None = None,
    *,
    message: str = "",
    error_code: int = SPOT_BLOCK_CODE,
) -> SpotRejectionDiagnosis:
    """현물 10024 거절의 원인 후보를 판별한다 (읽기 전용·순수 함수).

    rules 없이도 응답 message 만으로 판정할 수 있다. 수치 규칙까지 주면
    구조적 원인을 더 좁힌다. 아무 근거도 맞지 않으면 UNKNOWN + 추가 수집 항목.
    """
    if error_code != SPOT_BLOCK_CODE:
        raise DiagnosticInputError("diagnosis_code_must_be_10024:" + str(error_code))
    probe.validate()
    if rules is not None:
        rules.validate()
        if rules.symbol != probe.symbol:
            raise DiagnosticInputError("rules_symbol_mismatch:" + rules.symbol)

    findings: list[CauseFinding] = _message_findings(message)
    if rules is not None:
        for finding in _structural_findings(probe, rules):
            if all(existing.cause is not finding.cause for existing in findings):
                findings.append(finding)

    if not findings:
        collected = [
            "symbol=" + probe.symbol,
            "side=" + Side(probe.side).value,
            "notional_usd=" + repr(float(probe.notional_usd)),
            "qty=" + ("unknown" if probe.qty is None else repr(float(probe.qty))),
            "price=" + ("unknown" if probe.price is None else repr(float(probe.price))),
            "rules=" + ("not_provided" if rules is None else "provided"),
        ]
        findings.append(
            CauseFinding(
                SpotRejectionCause.UNKNOWN,
                "no_rule_violation_detected;collect:"
                + ",".join(collected)
                + ";response_message,gross/net_region_flag,api_key_scopes",
            )
        )

    return SpotRejectionDiagnosis(
        error_code=SPOT_BLOCK_CODE,
        primary_cause=findings[0].cause,
        findings=tuple(findings),
    )

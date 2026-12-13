"""predictive.py — prediction-error driven internal model for the barrier paper experiment.

Applies the "brain as a prediction machine" / active-inference framing to the
proper_barrier signal. Pure functions and a JSON-serialisable state only: no I/O,
no clock, no randomness, no exchange access.

Mapping
-------
* Top-down prediction: on every closed hourly bar the internal model registers an
  explicit forecast *before* the outcome exists:
    - level 1 (sensory): next-bar log return ~ N(0, sigma^2)
    - level 2 (abstract): P(+B barrier is hit before -B within H bars)
* Prediction error: when the future arrives the error is measured as surprise
  (-log p(observation)) and as the raw error (y - p).  A perfectly predicted
  outcome produces almost no update; a surprising one produces a large one.
* Precision weighting (perception route): level 2 is an online Bayesian logistic
  model with a diagonal Gaussian belief over its weights.  Each error moves a
  weight by error * x / precision, so confident beliefs move little and uncertain
  ones move a lot.  The existing hand-built model is the prior: the weights start
  at "trust the base logit 1:1" and only drift as errors accumulate.
* Volatility / unexpected uncertainty: level 1 surprise (z^2 of the return) is
  tracked.  When the market is persistently more surprising than predicted the
  model forgets faster (adapts) and trusts its own forecasts less.
* Action route: an action is chosen by expected free energy
    G(a) = risk(a) + ambiguity
  risk = negative expected net barrier return after costs, ambiguity = how
  uncertain the belief itself is.  Staying flat has G = 0, so the model only acts
  when the expected gain survives its own uncertainty.  Unlike a body, a trader
  cannot change the price by acting and observes every outcome regardless, so the
  epistemic (information-seeking) value of a trade is zero: learning happens on
  every bar, trading happens only for pragmatic value.
* Regime-specific belief: the base model already labels each bar trend_up,
  trend_down or range.  On top of the shared weights the model keeps one logit
  offset per regime with a strong prior at zero (hierarchical model), so a regime
  only gets its own correction once its own errors keep pointing the same way.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Sequence

from strategies.proper_barrier.model import SignalEstimate, predict_barrier_up_prob

FEATURES = ("bias", "base_logit", "trend_z", "fade_z", "funding_tilt")
REGIMES = ("trend_up", "trend_down", "range")
DEFAULT_REGIME_PRECISION = 50.0
LN2 = math.log(2.0)
_P_FLOOR = 0.02


@dataclass(frozen=True)
class PredictiveConfig:
    prior_weights: tuple[float, ...] = (0.0, 1.0, 0.0, 0.0, 0.0)
    prior_precision: float = 20.0
    forget_calm: float = 0.995  # precision decay toward the prior per bar
    forget_shock: float = 0.97  # faster forgetting under volatility shock
    shock_z2: float = 2.0  # z^2 EWMA above this = unexpected uncertainty
    vol_lambda: float = 0.94  # RiskMetrics EWMA for predicted variance
    z2_alpha: float = 0.1  # ~10 bar memory for sensory surprise
    ambiguity_k: float = 1.0
    min_resolved: int = 30
    lookback: int = 48
    regime_prior_precision: float = DEFAULT_REGIME_PRECISION  # strong prior: offsets start at 0

    def validate(self) -> "PredictiveConfig":
        if len(self.prior_weights) != len(FEATURES):
            raise ValueError("prior_weights_length")
        if not all(math.isfinite(w) for w in self.prior_weights):
            raise ValueError("prior_weights_not_finite")
        if not self.prior_precision > 0:
            raise ValueError("prior_precision_invalid")
        if not (self.regime_prior_precision > 0 and math.isfinite(self.regime_prior_precision)):
            raise ValueError("regime_prior_precision_invalid")
        for value, name in ((self.forget_calm, "forget_calm"), (self.forget_shock, "forget_shock"),
                            (self.vol_lambda, "vol_lambda"), (self.z2_alpha, "z2_alpha")):
            if not 0.0 < value <= 1.0:
                raise ValueError("invalid_" + name)
        if self.forget_shock > self.forget_calm:
            raise ValueError("forget_shock_must_not_exceed_calm")
        if self.shock_z2 <= 1.0 or self.ambiguity_k < 0 or self.min_resolved < 0:
            raise ValueError("invalid_thresholds")
        return self


@dataclass
class ModelState:
    weights: list[float]
    precision: list[float]
    variance: float | None = None  # predicted next-bar return variance
    z2_ewma: float = 1.0
    resolved: int = 0
    sensory_updates: int = 0
    regime_offset: dict[str, float] = field(default_factory=lambda: {r: 0.0 for r in REGIMES})
    regime_precision: dict[str, float] = field(
        default_factory=lambda: {r: DEFAULT_REGIME_PRECISION for r in REGIMES})

    @classmethod
    def initial(cls, cfg: PredictiveConfig) -> "ModelState":
        cfg.validate()
        return cls(list(cfg.prior_weights), [cfg.prior_precision] * len(FEATURES),
                   regime_offset={r: 0.0 for r in REGIMES},
                   regime_precision={r: cfg.regime_prior_precision for r in REGIMES})

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ModelState":
        state = cls(list(map(float, data["weights"])), list(map(float, data["precision"])),
                    None if data.get("variance") is None else float(data["variance"]),
                    float(data.get("z2_ewma", 1.0)), int(data.get("resolved", 0)),
                    int(data.get("sensory_updates", 0)))
        # States written before regime offsets existed load with neutral offsets.
        offsets = data.get("regime_offset") or {}
        precisions = data.get("regime_precision") or {}
        state.regime_offset = {r: float(offsets.get(r, 0.0)) for r in REGIMES}
        state.regime_precision = {r: float(precisions.get(r, DEFAULT_REGIME_PRECISION)) for r in REGIMES}
        if len(state.weights) != len(FEATURES) or len(state.precision) != len(FEATURES):
            raise ValueError("model_state_shape")
        if not all(math.isfinite(v) for v in state.weights) or not all(q > 0 and math.isfinite(q) for q in state.precision):
            raise ValueError("model_state_invalid")
        if not all(math.isfinite(v) for v in state.regime_offset.values()) or \
                not all(q > 0 and math.isfinite(q) for q in state.regime_precision.values()):
            raise ValueError("model_state_invalid")
        return state


@dataclass(frozen=True)
class Prediction:
    features: tuple[float, ...]
    p_base: float
    p_model: float  # Bayesian (moderated) predictive probability
    p_point: float  # sigmoid of the mean weights, no uncertainty averaging
    logit_sd: float
    p_sd: float
    regime: str


@dataclass(frozen=True)
class SensoryError:
    log_return: float
    predicted_sd: float
    z: float
    surprise: float  # -log N(r; 0, sigma^2), nats


@dataclass(frozen=True)
class Resolution:
    outcome: int
    p_now: float
    surprise_model: float
    surprise_base: float
    surprise_coin: float
    error: float


@dataclass(frozen=True)
class Decision:
    action: str  # "long" | "short" | "flat"
    reason: str
    g_long: float
    g_short: float
    ambiguity: float
    p_conservative: float
    strength: float
    expected_return: float  # per unit notional, after costs, before ambiguity


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1.0 - p))


def _clip_unit(p: float) -> float:
    return min(max(p, _P_FLOOR), 1.0 - _P_FLOOR)


def surprise_binary(p_up: float, outcome: int) -> float:
    """-log p(observed outcome) in nats; ln 2 is the coin-flip baseline."""
    p = _clip_unit(p_up)
    return -math.log(p if outcome == 1 else 1.0 - p)


def features_from_estimate(est: SignalEstimate) -> tuple[float, ...]:
    return (1.0, logit(est.p_up), max(-1.0, min(1.0, est.trend_z / 3.0)),
            max(-1.0, min(1.0, est.fade_z / 3.0)), est.funding_tilt)


def predict(state: ModelState, closes: Sequence[float], *, funding_rate: float = 0.0,
            lookback: int = 48) -> Prediction:
    """Top-down forecast of the barrier outcome from strictly past closes."""
    est = predict_barrier_up_prob(closes, funding_rate=funding_rate, lookback=lookback)
    return predict_from_estimate(state, est)


def _regime_key(regime: str | None) -> str | None:
    return regime if regime in REGIMES else None


def predict_from_estimate(state: ModelState, est: SignalEstimate) -> Prediction:
    """Same as predict() for an already computed base estimate (lets replays reuse it)."""
    x = features_from_estimate(est)
    mean = sum(w * xi for w, xi in zip(state.weights, x))
    var = sum(xi * xi / q for xi, q in zip(x, state.precision))
    key = _regime_key(est.regime)
    if key is not None:
        mean += state.regime_offset[key]
        var += 1.0 / state.regime_precision[key]
    # MacKay's moderated output: average the sigmoid over the weight belief.
    p_model = _clip_unit(sigmoid(mean / math.sqrt(1.0 + math.pi * var / 8.0)))
    p_point = _clip_unit(sigmoid(mean))
    p_sd = p_model * (1.0 - p_model) * math.sqrt(var)
    return Prediction(x, est.p_up, round(p_model, 6), round(p_point, 6),
                      round(math.sqrt(var), 6), round(p_sd, 6), est.regime)


def _returns_variance(closes: Sequence[float], lookback: int) -> float:
    recent = closes[-lookback:]
    rets = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent))]
    if not rets:
        return 1e-6
    mean = sum(rets) / len(rets)
    return max(sum((r - mean) ** 2 for r in rets) / len(rets), 1e-10)


def sensory_step(state: ModelState, closes: Sequence[float], cfg: PredictiveConfig) -> SensoryError | None:
    """Score the newest close against last bar's predicted return variance, then update it."""
    if len(closes) < 2:
        return None
    if state.variance is None:
        state.variance = _returns_variance(closes, cfg.lookback)
        return None
    r = math.log(closes[-1] / closes[-2])
    var = state.variance
    z = r / math.sqrt(var)
    surprise = 0.5 * math.log(2 * math.pi * var) + r * r / (2 * var)
    state.z2_ewma = (1 - cfg.z2_alpha) * state.z2_ewma + cfg.z2_alpha * min(z * z, 100.0)
    state.variance = max(cfg.vol_lambda * var + (1 - cfg.vol_lambda) * r * r, 1e-10)
    state.sensory_updates += 1
    return SensoryError(r, math.sqrt(var), z, surprise)


def volatility_shock(state: ModelState, cfg: PredictiveConfig) -> bool:
    return state.z2_ewma > cfg.shock_z2


def forget(state: ModelState, cfg: PredictiveConfig) -> None:
    """Relax precision toward the prior once per bar so the model keeps adapting."""
    lam = cfg.forget_shock if volatility_shock(state, cfg) else cfg.forget_calm
    q0 = cfg.prior_precision
    state.precision = [q0 + lam * (q - q0) for q in state.precision]
    r0 = cfg.regime_prior_precision
    state.regime_precision = {r: r0 + lam * (q - r0) for r, q in state.regime_precision.items()}


def resolve(state: ModelState, features: Sequence[float], p_base: float, p_registered: float,
            outcome: int, *, weight: float = 1.0, regime: str | None = None) -> Resolution:
    """Precision-weighted update from one barrier outcome (one Newton step, diagonal Laplace).

    ``weight`` discounts overlapping labels: consecutive hourly forecasts share most of
    their future path, so counting each as a full independent observation would make
    the belief overconfident.  The runner passes 1 / bars-to-resolution.
    ``regime`` (the regime the forecast was made in) also updates that regime's offset.
    """
    if outcome not in (0, 1):
        raise ValueError("outcome_must_be_binary")
    if not 0.0 < weight <= 1.0:
        raise ValueError("weight_out_of_range")
    if len(features) != len(FEATURES):
        raise ValueError("feature_length")
    mean = sum(w * xi for w, xi in zip(state.weights, features))
    key = _regime_key(regime)
    if key is not None:
        mean += state.regime_offset[key]
    p_now = sigmoid(mean)
    error = outcome - p_now
    curvature = p_now * (1.0 - p_now)
    for i, xi in enumerate(features):
        state.precision[i] += weight * curvature * xi * xi
        state.weights[i] += weight * error * xi / state.precision[i]
    if key is not None:
        state.regime_precision[key] += weight * curvature
        state.regime_offset[key] += weight * error / state.regime_precision[key]
    state.resolved += 1
    return Resolution(outcome, round(p_now, 6), surprise_binary(p_registered, outcome),
                      surprise_binary(p_base, outcome), LN2, round(error, 6))


def barrier_outcome(entry: float, close: float, bars_elapsed: int, *, barrier_pct: float,
                    max_hold_bars: int) -> int | None:
    """Same close-based labelling as validate_brier_edge; None while unresolved."""
    move = (close - entry) / entry
    if move >= barrier_pct:
        return 1
    if move <= -barrier_pct:
        return 0
    if bars_elapsed >= max_hold_bars:
        return 1 if close >= entry else 0
    return None


def decide(state: ModelState, pred: Prediction, cfg: PredictiveConfig, *, barrier_pct: float,
           friction_pct: float) -> Decision:
    """Expected free energy over {long, short, flat}; flat is G = 0."""
    amb_mult = max(1.0, state.z2_ewma)
    ambiguity = 2.0 * barrier_pct * cfg.ambiguity_k * amb_mult * pred.p_sd
    edge_long = (2.0 * pred.p_model - 1.0) * barrier_pct - friction_pct
    edge_short = (1.0 - 2.0 * pred.p_model) * barrier_pct - friction_pct
    g_long = -edge_long + ambiguity
    g_short = -edge_short + ambiguity
    shrink = cfg.ambiguity_k * amb_mult * pred.p_sd
    side = 1.0 if pred.p_model >= 0.5 else -1.0
    p_cons = 0.5 + side * max(0.0, abs(pred.p_model - 0.5) - shrink)
    strength = min(1.0, 2.0 * abs(p_cons - 0.5))
    base = dict(g_long=round(g_long, 6), g_short=round(g_short, 6), ambiguity=round(ambiguity, 6),
                p_conservative=round(p_cons, 6), strength=round(strength, 6))
    if state.resolved < cfg.min_resolved:
        return Decision("flat", "model_still_learning", expected_return=0.0, **base)
    best_g, action, edge = min((g_long, "long", edge_long), (g_short, "short", edge_short))
    if best_g >= 0.0:
        reason = "ambiguity_exceeds_edge" if min(-edge_long, -edge_short) < 0 else "no_edge_after_costs"
        return Decision("flat", reason, expected_return=0.0, **base)
    return Decision(action, "free_energy_minimised", expected_return=round(edge, 6), **base)

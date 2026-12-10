"""proper_barrier — Proper Betting × Symmetric Triple-Barrier strategy plugin."""
from strategies.proper_barrier.model import (
    BrierGateReport,
    SignalEstimate,
    predict_barrier_up_prob,
    validate_brier_edge,
)
from strategies.proper_barrier.strategy import (
    BacktestSummary,
    BarrierConfig,
    backtest_symmetric_barrier,
    effective_cost_edge,
    proper_bet_signal,
    propose_intent,
)

__all__ = [
    "BacktestSummary",
    "BarrierConfig",
    "BrierGateReport",
    "SignalEstimate",
    "backtest_symmetric_barrier",
    "effective_cost_edge",
    "predict_barrier_up_prob",
    "proper_bet_signal",
    "propose_intent",
    "validate_brier_edge",
]

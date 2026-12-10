"""proper_barrier — Proper Betting × Symmetric Triple-Barrier strategy plugin."""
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
    "backtest_symmetric_barrier",
    "effective_cost_edge",
    "proper_bet_signal",
    "propose_intent",
]

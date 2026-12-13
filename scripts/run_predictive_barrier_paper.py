#!/usr/bin/env python3
"""Predictive-processing barrier paper trader: predict first, learn from the error.

Public Bybit mainnet market data only. Never authenticates, never sends, cancels or
queries orders, never reads API keys. It reuses the data feed, the quote checks
and the fill/fee model of scripts/run_proper_barrier_paper.py and runs as a
separate process with its own SQLite book, so the existing paper runner, the live
runner and every live-safety guard are untouched.

Every closed hourly bar:
  1. sensory error: the bar's return is scored against last bar's predicted variance
  2. pending barrier forecasts that the new close settles are resolved, and the
     internal model is updated by precision-weighted prediction error
  3. a new forecast is registered for this bar before its outcome exists
  4. (newest bar only) the action with the lowest expected free energy is taken
     on the paper book: long, short or stay flat
See docs/PREDICTIVE-BARRIER-PAPER.md.

Around the model (docs/PREDICTIVE-GUARDRAILS.md):
  * every bar is stored; every 24 bars an offline walk-forward re-validation may
    swap in better learning settings, only if they win out of sample
  * before any entry, fixed rules the model cannot change are checked in order:
    daily loss limit, losing-streak cooldown, alpha-decay watch, regime sit-out
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.models import Side
from harness.risk import drawdown_triggered, symbol_weight_violation
from scripts.run_proper_barrier_paper import (FEE_PER_SIDE, HOUR_MS, MarketFrame, _positive, emit_record,
                                              execution_price, fetch_frame, make_record_logger)
from strategies.proper_barrier import BarrierConfig
from strategies.proper_barrier.controls import (LEGACY_V1_DEFAULTS, ControlConfig, alpha_watch, brier_window,
                                                daily_loss_breached, loss_streak, loss_streak_blocked, regime_blocked,
                                                utc_day)
from strategies.proper_barrier.predictive import (FEATURES, LN2, ModelState, Prediction, PredictiveConfig,
                                                  barrier_outcome,
                                                  decide, forget, predict, resolve, sensory_step,
                                                  volatility_shock)
from strategies.proper_barrier.revalidate import RevalidationConfig, params_of, revalidate
from strategies.proper_barrier.strategy import total_friction_pct

ENGINE = "predictive_barrier_paper_v1"
ROLLING_WINDOW = 50
MODE = "PUBLIC_PAPER_ONLY"


def _drop_legacy_watch(old: dict) -> dict:
    """Forget v1 watch margins when they are still the defaults (they were never a CLI flag)."""
    controls = old.get("controls")
    if isinstance(controls, dict) and all(controls.get(k) == v for k, v in LEGACY_V1_DEFAULTS.items()):
        old = {**old, "controls": {k: v for k, v in controls.items() if k not in LEGACY_V1_DEFAULTS}}
    return old


def _extends(old: object, new: object) -> bool:
    """True when ``new`` only adds keys to ``old`` (a book written before new settings existed)."""
    if isinstance(old, dict) and isinstance(new, dict):
        return all(k in new and _extends(v, new[k]) for k, v in old.items())
    return old == new


class PredictiveBook:
    """SQLite paper account plus the persistent internal model and its forecast ledger."""

    def __init__(self, path: Path, cfg: BarrierConfig, capital: float,
                 pcfg: PredictiveConfig | None = None, ccfg: ControlConfig | None = None,
                 rcfg: RevalidationConfig | None = None) -> None:
        cfg.validate()
        pcfg = (pcfg or PredictiveConfig()).validate()
        ccfg = (ccfg or ControlConfig()).validate()
        rcfg = (rcfg or RevalidationConfig()).validate()
        capital = _positive(capital, "capital")
        if cfg.max_notional_usd > capital * 0.20:
            raise ValueError("max_notional_exceeds_symbol_cap")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "engine" not in tables:
            raise ValueError("db_belongs_to_other_runner_use_new_db")
        self.db.execute("CREATE TABLE IF NOT EXISTS engine (name TEXT PRIMARY KEY)")
        engine = self.db.execute("SELECT name FROM engine").fetchone()
        if engine and engine["name"] != ENGINE:
            raise ValueError("db_belongs_to_other_runner_use_new_db")
        self.db.execute("INSERT OR IGNORE INTO engine VALUES (?)", (ENGINE,))
        self.db.execute("CREATE TABLE IF NOT EXISTS config (symbol TEXT PRIMARY KEY, capital REAL NOT NULL, cfg TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS model (symbol TEXT PRIMARY KEY, state TEXT NOT NULL, last_bar_ms INTEGER, last_sensory TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS predictions (symbol TEXT NOT NULL, bar_ms INTEGER NOT NULL, source TEXT NOT NULL, entry_close REAL NOT NULL, features TEXT NOT NULL, p_base REAL NOT NULL, p_model REAL NOT NULL, p_point REAL NOT NULL, logit_sd REAL NOT NULL, p_sd REAL NOT NULL, regime TEXT NOT NULL, funding_rate REAL NOT NULL, status TEXT NOT NULL, outcome INTEGER, resolved_bar_ms INTEGER, p_at_update REAL, surprise_model REAL, surprise_base REAL, error REAL, decision TEXT, PRIMARY KEY (symbol, bar_ms))")
        self.db.execute("CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, bar_ms INTEGER NOT NULL, entry_ms INTEGER NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL, notional REAL NOT NULL, entry_price REAL NOT NULL, entry_fee REAL NOT NULL, entry_mark REAL NOT NULL, p_model REAL NOT NULL, expected_net_pnl REAL NOT NULL, status TEXT NOT NULL, exit_ms INTEGER, exit_price REAL, exit_reason TEXT, net_pnl REAL, pnl_error REAL)")
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS trade_signal ON trades(symbol,bar_ms)")
        self.db.execute("CREATE TABLE IF NOT EXISTS halt (symbol TEXT PRIMARY KEY, reason TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS bars (symbol TEXT NOT NULL, bar_ms INTEGER NOT NULL, close REAL NOT NULL, PRIMARY KEY (symbol, bar_ms))")
        self.db.execute("CREATE TABLE IF NOT EXISTS controls (symbol TEXT PRIMARY KEY, state TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS days (symbol TEXT NOT NULL, day TEXT NOT NULL, start_equity REAL NOT NULL, tripped INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (symbol, day))")
        self.db.execute("CREATE TABLE IF NOT EXISTS active_params (symbol TEXT PRIMARY KEY, params TEXT NOT NULL, since_bar_ms INTEGER NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS revalidations (symbol TEXT NOT NULL, bar_ms INTEGER NOT NULL, status TEXT NOT NULL, report TEXT NOT NULL, PRIMARY KEY (symbol, bar_ms))")
        cfg_json = json.dumps({"engine": ENGINE, "symbol": cfg.symbol, "barrier_pct": cfg.barrier_pct,
                               "max_hold_bars": cfg.max_hold_bars, "max_notional_usd": cfg.max_notional_usd,
                               "predictive": asdict(pcfg), "controls": asdict(ccfg),
                               "revalidation": asdict(rcfg)}, sort_keys=True)
        other = self.db.execute("SELECT symbol FROM config LIMIT 1").fetchone()
        if other and other["symbol"] != cfg.symbol:
            raise ValueError("one_symbol_per_paper_db")
        prior = self.db.execute("SELECT capital,cfg FROM config WHERE symbol=?", (cfg.symbol,)).fetchone()
        self.upgraded = False
        if prior and prior["capital"] != capital:
            raise ValueError("paper_book_config_changed_use_new_db")
        if prior and prior["cfg"] != cfg_json:
            # A book made before these settings existed keeps its model and ledger; any
            # change to a setting it already had still requires a new DB.
            if not _extends(_drop_legacy_watch(json.loads(prior["cfg"])), json.loads(cfg_json)):
                raise ValueError("paper_book_config_changed_use_new_db")
            self.db.execute("UPDATE config SET cfg=? WHERE symbol=?", (cfg_json, cfg.symbol))
            self.upgraded = True
        self.db.execute("INSERT OR IGNORE INTO config VALUES (?,?,?)", (cfg.symbol, capital, cfg_json))
        self.db.execute("INSERT OR IGNORE INTO model(symbol,state,last_bar_ms) VALUES (?,?,NULL)",
                        (cfg.symbol, json.dumps(ModelState.initial(pcfg).to_dict())))
        self.db.commit()
        self.cfg, self.pcfg, self.ccfg, self.rcfg, self.capital = cfg, pcfg, ccfg, rcfg, capital
        self.friction = total_friction_pct(cfg)

    # ------------------------------------------------------------------ state
    def halted(self) -> bool:
        return bool(self.db.execute("SELECT 1 FROM halt WHERE symbol=?", (self.cfg.symbol,)).fetchone())

    def _load_model(self) -> tuple[ModelState, int | None]:
        row = self.db.execute("SELECT state,last_bar_ms FROM model WHERE symbol=?", (self.cfg.symbol,)).fetchone()
        return ModelState.from_dict(json.loads(row["state"])), row["last_bar_ms"]

    def model_state(self) -> ModelState:
        return self._load_model()[0]

    def active_pcfg(self) -> PredictiveConfig:
        """Startup settings with any learning settings a passed re-validation swapped in."""
        row = self.db.execute("SELECT params FROM active_params WHERE symbol=?", (self.cfg.symbol,)).fetchone()
        return replace(self.pcfg, **json.loads(row["params"])).validate() if row else self.pcfg

    # --------------------------------------------------------------- learning
    def _learn(self, frame: MarketFrame) -> dict:
        """Run every newly closed bar through sense -> resolve -> forget -> predict, in time order."""
        state, last_bar = self._load_model()
        pcfg = self.active_pcfg()
        closes, n = frame.closes, len(frame.closes)
        start = pcfg.lookback + 2
        stats = {"bars_processed": 0, "resolved_now": 0, "voided": 0, "gap": False}
        sensory = None

        def bar_end(k: int) -> int:
            return frame.closed_bar_ms - (n - 1 - k) * HOUR_MS

        if last_bar is None:
            first = start
        else:
            if (frame.closed_bar_ms - last_bar) % HOUR_MS:
                raise ValueError("bar_alignment_mismatch")
            if last_bar >= frame.closed_bar_ms:
                return stats
            first = n - 1 - (frame.closed_bar_ms - last_bar - HOUR_MS) // HOUR_MS
            if first < start:
                # Missed more history than the feed window holds: pending labels can no
                # longer be settled honestly, so they are voided rather than guessed.
                stats["gap"] = True
                stats["voided"] = self.db.execute(
                    "UPDATE predictions SET status='VOID' WHERE symbol=? AND status='PENDING'",
                    (self.cfg.symbol,)).rowcount
                first = start
        for t in range(first, n):
            bar = bar_end(t)
            history = closes[:t + 1]
            sensory = sensory_step(state, history, pcfg)
            pending = self.db.execute("SELECT * FROM predictions WHERE symbol=? AND status='PENDING' AND bar_ms<? ORDER BY bar_ms",
                                      (self.cfg.symbol, bar)).fetchall()
            for row in pending:
                elapsed = (bar - row["bar_ms"]) // HOUR_MS
                outcome = barrier_outcome(row["entry_close"], closes[t], elapsed,
                                          barrier_pct=self.cfg.barrier_pct, max_hold_bars=self.cfg.max_hold_bars)
                if outcome is None:
                    continue
                res = resolve(state, json.loads(row["features"]), row["p_base"], row["p_model"], outcome,
                              weight=1.0 / max(1, elapsed), regime=row["regime"])
                self.db.execute("UPDATE predictions SET status='RESOLVED',outcome=?,resolved_bar_ms=?,p_at_update=?,surprise_model=?,surprise_base=?,error=? WHERE symbol=? AND bar_ms=?",
                                (outcome, bar, res.p_now, res.surprise_model, res.surprise_base, res.error,
                                 self.cfg.symbol, row["bar_ms"]))
                stats["resolved_now"] += 1
            forget(state, pcfg)
            live = t == n - 1
            funding = frame.funding_rate if live else 0.0
            pred = predict(state, history, funding_rate=funding, lookback=pcfg.lookback)
            self.db.execute("INSERT OR IGNORE INTO predictions (symbol,bar_ms,source,entry_close,features,p_base,p_model,p_point,logit_sd,p_sd,regime,funding_rate,status,decision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?)",
                            (self.cfg.symbol, bar, "live" if live else "replay", closes[t], json.dumps(pred.features),
                             pred.p_base, pred.p_model, pred.p_point, pred.logit_sd, pred.p_sd, pred.regime,
                             funding, None if live else "replay"))
            stats["bars_processed"] += 1
        self.db.execute("UPDATE model SET state=?,last_bar_ms=?,last_sensory=COALESCE(?,last_sensory) WHERE symbol=?",
                        (json.dumps(state.to_dict()), frame.closed_bar_ms,
                         json.dumps(asdict(sensory)) if sensory else None, self.cfg.symbol))
        return stats

    def scoreboard(self, window: int = ROLLING_WINDOW) -> dict:
        rows = self.db.execute("SELECT surprise_model,surprise_base,outcome,p_model,p_base FROM predictions WHERE symbol=? AND status='RESOLVED' ORDER BY resolved_bar_ms DESC, bar_ms DESC LIMIT ?",
                               (self.cfg.symbol, window)).fetchall()
        total = self.db.execute("SELECT COUNT(*) FROM predictions WHERE symbol=? AND status='RESOLVED'",
                                (self.cfg.symbol,)).fetchone()[0]
        if not rows:
            return {"resolved_total": total, "rolling_n": 0}
        k = len(rows)
        model = sum(r["surprise_model"] for r in rows) / k
        base = sum(r["surprise_base"] for r in rows) / k
        brier = sum((r["outcome"] - r["p_model"]) ** 2 for r in rows) / k
        brier_base = sum((r["outcome"] - r["p_base"]) ** 2 for r in rows) / k
        return {"resolved_total": total, "rolling_n": k,
                "rolling_surprise_model": round(model, 6), "rolling_surprise_base": round(base, 6),
                "rolling_surprise_coin": round(LN2, 6), "rolling_brier_model": round(brier, 6),
                "rolling_brier_base": round(brier_base, 6),
                "model_beats_coin": model < LN2, "model_beats_base": model < base}

    # ------------------------------------------------- offline re-validation
    def _store_bars(self, frame: MarketFrame) -> None:
        n = len(frame.closes)
        self.db.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?)",
                            [(self.cfg.symbol, frame.closed_bar_ms - (n - 1 - k) * HOUR_MS, c)
                             for k, c in enumerate(frame.closes)])
        keep = 2 * self.rcfg.max_history
        self.db.execute("DELETE FROM bars WHERE symbol=? AND bar_ms<?",
                        (self.cfg.symbol, frame.closed_bar_ms - keep * HOUR_MS))

    def stored_history(self) -> list[float]:
        """Newest contiguous run of stored closes, oldest first, at most max_history bars."""
        rows = self.db.execute("SELECT bar_ms,close FROM bars WHERE symbol=? ORDER BY bar_ms DESC LIMIT ?",
                               (self.cfg.symbol, self.rcfg.max_history)).fetchall()
        run: list[float] = []
        prev = None
        for row in rows:
            if prev is not None and prev - row["bar_ms"] != HOUR_MS:
                break
            run.append(row["close"])
            prev = row["bar_ms"]
        return run[::-1]

    def _maybe_revalidate(self, frame: MarketFrame) -> dict:
        if not self.rcfg.enabled:
            return {"status": "disabled"}
        last = self.db.execute("SELECT MAX(bar_ms) FROM revalidations WHERE symbol=?", (self.cfg.symbol,)).fetchone()[0]
        due = None if last is None else last + self.rcfg.every_bars * HOUR_MS
        if due is not None and frame.closed_bar_ms < due:
            return {"status": "not_due", "next_due_bar_ms": due}
        closes = self.stored_history()
        if len(closes) < self.rcfg.min_history:
            return {"status": "waiting_history", "history_bars": len(closes), "needed": self.rcfg.min_history}
        report, new_state, new_cfg = revalidate(closes, self.active_pcfg(), self.rcfg,
                                                barrier_pct=self.cfg.barrier_pct,
                                                max_hold_bars=self.cfg.max_hold_bars)
        self.db.execute("INSERT OR REPLACE INTO revalidations VALUES (?,?,?,?)",
                        (self.cfg.symbol, frame.closed_bar_ms, report.status, json.dumps(report.to_dict(), sort_keys=True)))
        if report.status == "swap" and new_state is not None and new_cfg is not None:
            # The replayed state learned from the same past bars under the new settings,
            # so it replaces the live belief; pending forecasts resolve into it as usual.
            self.db.execute("UPDATE model SET state=? WHERE symbol=?", (json.dumps(new_state.to_dict()), self.cfg.symbol))
            self.db.execute("INSERT OR REPLACE INTO active_params VALUES (?,?,?)",
                            (self.cfg.symbol, json.dumps(params_of(new_cfg), sort_keys=True), frame.closed_bar_ms))
        return {"status": report.status, "reason": report.reason, "bars": report.bars, "samples": report.samples,
                "chosen": report.chosen, "oos_select": report.oos_select, "oos_current": report.oos_current}

    # ---------------------------------------------------------- guardrails
    def _resolved_window(self, limit: int, regime: str | None = None) -> list[tuple[int, float, float]]:
        """Latest resolved live forecasts; warm-up replays are learned from but not judged."""
        sql = "SELECT outcome,p_model,p_base FROM predictions WHERE symbol=? AND status='RESOLVED' AND source='live'"
        args: list = [self.cfg.symbol]
        if regime is not None:
            sql += " AND regime=?"
            args.append(regime)
        sql += " ORDER BY resolved_bar_ms DESC, bar_ms DESC LIMIT ?"
        args.append(limit)
        return [(r["outcome"], r["p_model"], r["p_base"]) for r in self.db.execute(sql, args)]

    def _day_row(self, now_ms: int, equity: float) -> sqlite3.Row:
        day = utc_day(now_ms)
        self.db.execute("INSERT OR IGNORE INTO days(symbol,day,start_equity) VALUES (?,?,?)",
                        (self.cfg.symbol, day, equity))
        return self.db.execute("SELECT * FROM days WHERE symbol=? AND day=?", (self.cfg.symbol, day)).fetchone()

    def _controls(self, pred_row: sqlite3.Row, frame: MarketFrame, now_ms: int, day_tripped: bool) -> dict:
        """Evaluate every entry gate; the first one that blocks wins."""
        ccfg = self.ccfg
        row = self.db.execute("SELECT state FROM controls WHERE symbol=?", (self.cfg.symbol,)).fetchone()
        saved = json.loads(row["state"]) if row else {"alpha_paused": False, "changed_bar_ms": None}
        watch = alpha_watch(brier_window(self._resolved_window(ccfg.watch_window), ccfg.watch_overlap),
                            saved["alpha_paused"], ccfg)
        if watch.changed or row is None:
            saved = {"alpha_paused": watch.paused,
                     "changed_bar_ms": frame.closed_bar_ms if watch.changed else saved.get("changed_bar_ms")}
            self.db.execute("INSERT OR REPLACE INTO controls VALUES (?,?)", (self.cfg.symbol, json.dumps(saved)))
        regime = pred_row["regime"]
        rwin = brier_window(self._resolved_window(ccfg.regime_window, regime), ccfg.watch_overlap)
        regime_block = regime_blocked(rwin, ccfg)
        closed = self.db.execute("SELECT net_pnl,exit_ms FROM trades WHERE symbol=? AND status='CLOSED' ORDER BY exit_ms DESC, id DESC LIMIT ?",
                                 (self.cfg.symbol, ccfg.max_consecutive_losses + 1)).fetchall()
        streak = loss_streak([r["net_pnl"] for r in closed])
        last_exit = closed[0]["exit_ms"] if closed else None
        streak_block = loss_streak_blocked(streak, last_exit, now_ms, ccfg)
        block = None
        if day_tripped:
            block = "daily_loss_limit"
        elif streak_block:
            block = "loss_streak_cooldown"
        elif watch.paused:
            block = "alpha_decay_pause"
        elif regime_block:
            block = "regime_sit_out:" + regime
        win = watch.window
        return {
            "block": block,
            "alpha_paused": watch.paused, "alpha_reason": watch.reason,
            "alpha_since_bar_ms": saved.get("changed_bar_ms") if watch.paused else None,
            "watch_n": win.n if win else 0, "watch_brier_model": win.model if win else None,
            "watch_brier_base": win.base if win else None,
            "watch_t_vs_coin": win.t_vs_coin if win else None, "watch_t_vs_base": win.t_vs_base if win else None,
            "regime": regime, "regime_blocked": regime_block, "regime_n": rwin.n if rwin else 0,
            "regime_brier_model": rwin.model if rwin else None,
            "regime_worst_t": rwin.worst_t if rwin else None,
            "loss_streak": streak, "loss_streak_blocked": streak_block,
            "daily_loss_tripped": day_tripped,
        }

    # ---------------------------------------------------------------- trading
    def _unrealized(self, trade: sqlite3.Row, frame: MarketFrame) -> float:
        price = execution_price(Side(trade["side"]), frame, entry=False)
        direction = 1 if trade["side"] == Side.BUY.value else -1
        pnl = direction * trade["qty"] * (price - trade["entry_price"])
        pnl -= trade["entry_fee"] + trade["qty"] * price * FEE_PER_SIDE
        return pnl - trade["notional"] * self.cfg.expected_funding_bps / 10_000

    def _exit(self, trade: sqlite3.Row, frame: MarketFrame, now_ms: int, reason: str) -> float:
        price = execution_price(Side(trade["side"]), frame, entry=False)
        pnl = self._unrealized(trade, frame)
        self.db.execute("UPDATE trades SET status='CLOSED',exit_ms=?,exit_price=?,exit_reason=?,net_pnl=?,pnl_error=? WHERE id=?",
                        (now_ms, price, reason, pnl, pnl - trade["expected_net_pnl"], trade["id"]))
        return pnl

    def _open_trade(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM trades WHERE symbol=? AND status='OPEN'", (self.cfg.symbol,)).fetchone()

    def _realized(self) -> float:
        return self.db.execute("SELECT COALESCE(SUM(net_pnl),0) FROM trades WHERE symbol=? AND status='CLOSED'",
                               (self.cfg.symbol,)).fetchone()[0]

    def tick(self, frame: MarketFrame, now_ms: int) -> dict:
        frame.validate(now_ms)
        if frame.symbol != self.cfg.symbol:
            raise ValueError("paper_book_symbol_mismatch")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.halted():
                raise RuntimeError("paper_book_halted")
            learning = self._learn(frame)
            self._store_bars(frame)
            revalidation = self._maybe_revalidate(frame)
            state, _ = self._load_model()
            pred_row = self.db.execute("SELECT * FROM predictions WHERE symbol=? AND bar_ms=?",
                                       (self.cfg.symbol, frame.closed_bar_ms)).fetchone()
            if pred_row is None:
                raise ValueError("insufficient_history_for_prediction")
            trade = self._open_trade()
            had_trade = trade is not None
            decision = None
            action, reason = ("HOLD" if trade else "WAIT"), ""
            if trade:
                direction = 1 if trade["side"] == Side.BUY.value else -1
                mark_move = direction * (frame.mark / trade["entry_mark"] - 1)
                if mark_move >= self.cfg.barrier_pct:
                    reason = "take_profit_mark"
                elif mark_move <= -self.cfg.barrier_pct:
                    reason = "stop_loss_mark"
                elif now_ms - trade["entry_ms"] >= self.cfg.max_hold_bars * HOUR_MS:
                    reason = "time_exit"
                if reason:
                    self._exit(trade, frame, now_ms, reason)
                    action, trade = "CLOSE", None
            # Daily loss kill switch: realized + unrealized since the day's first tick.
            realized = self._realized()
            unrealized = self._unrealized(trade, frame) if trade else 0.0
            equity = self.capital + realized + unrealized
            day = self._day_row(now_ms, equity)
            tripped = bool(day["tripped"])
            if not tripped and daily_loss_breached(equity, day["start_equity"], self.capital, self.ccfg):
                tripped = True
                self.db.execute("UPDATE days SET tripped=1 WHERE symbol=? AND day=?", (self.cfg.symbol, day["day"]))
                if trade:
                    self._exit(trade, frame, now_ms, "daily_loss_limit")
                    trade = None
                    action, reason = "CLOSE", "daily_loss_limit"
                elif not reason:
                    reason = "daily_loss_limit"
            controls = self._controls(pred_row, frame, now_ms, tripped)
            if had_trade:
                if pred_row["decision"] is None:
                    self._mark_decision(frame, "position_open")
            elif pred_row["decision"] is not None:
                reason = reason or "bar_already_evaluated"
            elif state.resolved < self.active_pcfg().min_resolved:
                reason = "model_still_learning"  # nothing to guard yet: the model may not act at all
                self._mark_decision(frame, reason)
            elif controls["block"]:
                reason = controls["block"]
                self._mark_decision(frame, reason)
            else:
                pred = _prediction_from_row(pred_row)
                decision = decide(state, pred, self.active_pcfg(), barrier_pct=self.cfg.barrier_pct,
                                  friction_pct=self.friction)
                reason = decision.reason
                if decision.action != "flat":
                    notional = max(self.cfg.min_notional_usd, round(decision.strength * self.cfg.max_notional_usd, 2))
                    notional = min(notional, self.cfg.max_notional_usd)
                    if symbol_weight_violation(notional, 0, self.capital):
                        reason = "symbol_weight_violation"
                    else:
                        side = Side.BUY if decision.action == "long" else Side.SELL
                        price = execution_price(side, frame, entry=True)
                        self.db.execute("INSERT INTO trades (symbol,bar_ms,entry_ms,side,qty,notional,entry_price,entry_fee,entry_mark,p_model,expected_net_pnl,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,'OPEN')",
                                        (self.cfg.symbol, frame.closed_bar_ms, now_ms, side.value, notional / price,
                                         notional, price, notional * FEE_PER_SIDE, frame.mark, pred.p_model,
                                         notional * decision.expected_return))
                        action = "OPEN"
                self._mark_decision(frame, decision.action if action == "OPEN" else reason)
            trade = self._open_trade()
            realized = self._realized()
            unrealized = self._unrealized(trade, frame) if trade else 0.0
            if drawdown_triggered(self.capital + realized + unrealized, self.capital):
                if trade:
                    realized += self._exit(trade, frame, now_ms, "drawdown_5pct")
                    unrealized, trade = 0.0, None
                    action, reason = "HALT_CLOSE", "drawdown_5pct"
                self.db.execute("INSERT OR IGNORE INTO halt VALUES (?, 'drawdown_5pct')", (self.cfg.symbol,))
            sensory = self.db.execute("SELECT last_sensory FROM model WHERE symbol=?", (self.cfg.symbol,)).fetchone()[0]
            state, _ = self._load_model()
            equity = self.capital + realized + unrealized
            record = {
                "mode": MODE, "engine": ENGINE, "action": action, "reason": reason,
                "symbol": self.cfg.symbol, "bar_ms": frame.closed_bar_ms, "observed_ms": now_ms,
                "quote_ms": frame.quote_ms, "bid": frame.bid, "ask": frame.ask, "mark": frame.mark,
                "funding_rate": frame.funding_rate,
                "p_base": pred_row["p_base"], "p_model": pred_row["p_model"], "p_point": pred_row["p_point"],
                "logit_sd": pred_row["logit_sd"], "regime": pred_row["regime"],
                "weights": dict(zip(FEATURES, (round(w, 4) for w in state.weights))),
                "precision": dict(zip(FEATURES, (round(q, 2) for q in state.precision))),
                "regime_offset": {r: round(v, 4) for r, v in state.regime_offset.items()},
                "sensory": json.loads(sensory) if sensory else None,
                "z2_ewma": round(state.z2_ewma, 4), "volatility_shock": volatility_shock(state, self.active_pcfg()),
                "learning": learning, **self.scoreboard(),
                "controls": controls, "revalidation": revalidation, "active_params": params_of(self.active_pcfg()),
                "day": {"day": day["day"], "start_equity_usd": round(day["start_equity"], 4),
                        "pnl_today_usd": round(equity - day["start_equity"], 4)},
                "equity_est_usd": round(equity, 4),
                "realized_est_usd": round(realized, 4), "unrealized_est_usd": round(unrealized, 4),
                "open": bool(trade), "open_side": trade["side"] if trade else None,
                "halted": self.halted(),
            }
            if decision is not None:
                record.update(g_long=decision.g_long, g_short=decision.g_short, ambiguity=decision.ambiguity,
                              p_conservative=decision.p_conservative, decision=decision.action)
            self.db.commit()
            return record
        except Exception:
            self.db.rollback()
            raise

    def _mark_decision(self, frame: MarketFrame, decision: str) -> None:
        self.db.execute("UPDATE predictions SET decision=? WHERE symbol=? AND bar_ms=? AND decision IS NULL",
                        (decision, self.cfg.symbol, frame.closed_bar_ms))


def _prediction_from_row(row: sqlite3.Row) -> Prediction:
    return Prediction(tuple(json.loads(row["features"])), row["p_base"], row["p_model"], row["p_point"],
                      row["logit_sd"], row["p_sd"], row["regime"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Predictive-processing barrier paper; public Bybit mainnet data only")
    parser.add_argument("--symbol", choices=("BTCUSDT", "ETHUSDT"), default="BTCUSDT")
    parser.add_argument("--capital", type=float, default=1000)
    parser.add_argument("--max-notional", type=float, default=50.0)
    parser.add_argument("--barrier-pct", type=float, default=0.02)
    parser.add_argument("--ambiguity-k", type=float, default=1.0,
                        help="weight of belief uncertainty in expected free energy")
    parser.add_argument("--min-resolved", type=int, default=30,
                        help="resolved forecasts required before the model may act")
    parser.add_argument("--daily-loss-pct", type=float, default=0.02,
                        help="kill switch: close and stop entries for the UTC day at this loss of capital")
    parser.add_argument("--max-loss-streak", type=int, default=3,
                        help="kill switch: losing trades in a row before entries freeze")
    parser.add_argument("--loss-cooldown-bars", type=int, default=24,
                        help="hours entries stay frozen after the losing streak")
    parser.add_argument("--revalidate-every", type=int, default=24,
                        help="bars between offline walk-forward re-validations")
    parser.add_argument("--no-revalidation", action="store_true",
                        help="never swap learning settings (guardrails and alpha watch still run)")
    parser.add_argument("--interval", type=int, default=30, help="poll seconds, minimum 15")
    parser.add_argument("--db", type=Path, default=Path(".paper/predictive_barrier.sqlite3"))
    parser.add_argument("--log", type=Path, default=Path(".paper/predictive-barrier.jsonl"),
                        help="rotated detailed JSONL (20 MB x 5 files = 100 MB max)")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if args.interval < 15:
        parser.error("interval must be >=15 seconds")
    cfg = BarrierConfig(symbol=args.symbol, barrier_pct=args.barrier_pct, max_notional_usd=args.max_notional)
    try:
        pcfg = PredictiveConfig(ambiguity_k=args.ambiguity_k, min_resolved=args.min_resolved)
        ccfg = ControlConfig(daily_loss_limit_pct=args.daily_loss_pct, max_consecutive_losses=args.max_loss_streak,
                             loss_streak_cooldown_bars=args.loss_cooldown_bars)
        rcfg = RevalidationConfig(enabled=not args.no_revalidation, every_bars=args.revalidate_every)
        book = PredictiveBook(args.db, cfg, args.capital, pcfg, ccfg, rcfg)
    except ValueError as exc:
        parser.error(str(exc))
    logger = make_record_logger(args.log)
    while True:
        if book.halted():
            emit_record({"mode": MODE, "engine": ENGINE, "action": "HALT", "reason": "drawdown_5pct",
                         "observed_ms": int(time.time() * 1000)}, logger)
            return 2
        try:
            frame = fetch_frame(args.symbol, int(time.time() * 1000))
            result = book.tick(frame, int(time.time() * 1000))
            emit_record(result, logger)
            if result["halted"]:
                return 2
        except (OSError, ValueError, KeyError, IndexError, RuntimeError, sqlite3.Error) as exc:
            emit_record({"mode": MODE, "engine": ENGINE, "action": "DATA_ERROR", "reason": str(exc),
                         "observed_ms": int(time.time() * 1000)}, logger)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())

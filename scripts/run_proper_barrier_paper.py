#!/usr/bin/env python3
"""Mainnet public-data proper_barrier paper trader; never authenticates or sends orders."""
from __future__ import annotations

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.models import Side
from harness.risk import drawdown_triggered, symbol_weight_violation
from strategies.proper_barrier import BarrierConfig, predict_barrier_up_prob, propose_intent, validate_brier_edge

BASE = "https://api.bybit.com"
HOUR_MS = 3_600_000
MAX_QUOTE_AGE_MS = 60_000
FEE_PER_SIDE = 0.00055  # 11 bps round trip, VIP-0 assumption
SLIP_PER_SIDE = 0.0005  # 10 bps round trip, conservative model
LOG_SEGMENT_BYTES = 20_000_000
LOG_BACKUPS = 4  # current + four backups = at most 100,000,000 bytes
ALERT_THRESHOLD = 0.55
ALERT_COOLDOWN_MS = 30 * 60 * 1000
PAPER_ENTRY_THRESHOLD = 0.541  # paper-only long entry; Brier remains diagnostic


def make_record_logger(path: Path, *, segment_bytes: int = LOG_SEGMENT_BYTES,
                       backups: int = LOG_BACKUPS) -> logging.Logger:
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"proper_barrier_paper:{path.resolve()}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for old in logger.handlers:
        old.close()
        logger.removeHandler(old)
    handler = RotatingFileHandler(path, maxBytes=segment_bytes, backupCount=backups,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    return logger


def emit_record(record: dict, logger: logging.Logger) -> None:
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    logger.info(line)
    print(line, flush=True)


def send_discord_alert(channel_id: str, message: str) -> str:
    """Send using the runtime's bot credential; require a Discord message receipt."""
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not token:
        raise RuntimeError("discord_bot_token_missing")
    if not channel_id.isdecimal():
        raise ValueError("invalid_alert_channel_id")
    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    payload = json.dumps({"content": message, "allowed_mentions": {"parse": []}}).encode()
    request = urllib.request.Request(url, data=payload, method="POST", headers={
        "Authorization": f"Bot {token}", "Content-Type": "application/json",
        "User-Agent": "termux-proper-barrier-paper/1"})
    with urllib.request.urlopen(request, timeout=15) as response:
        receipt = json.load(response)
    message_id = receipt.get("id")
    if not isinstance(message_id, str) or not message_id.isdecimal():
        raise RuntimeError("discord_receipt_missing")
    return message_id


def _positive(value: object, name: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("invalid_" + name)
    return number


@dataclass(frozen=True)
class MarketFrame:
    symbol: str
    quote_ms: int
    closed_bar_ms: int
    closes: tuple[float, ...]
    bid: float
    ask: float
    mark: float
    funding_rate: float

    def validate(self, now_ms: int) -> None:
        if abs(now_ms - self.quote_ms) > MAX_QUOTE_AGE_MS:
            raise ValueError("stale_quote")
        if self.closed_bar_ms > now_ms or now_ms - self.closed_bar_ms > 2 * HOUR_MS:
            raise ValueError("stale_closed_bar")
        if len(self.closes) < 100 or any(not math.isfinite(p) or p <= 0 for p in self.closes):
            raise ValueError("insufficient_or_invalid_closes")
        if not 0 < self.bid <= self.ask or not math.isfinite(self.bid + self.ask):
            raise ValueError("invalid_book")
        _positive(self.mark, "mark")
        if not math.isfinite(self.funding_rate):
            raise ValueError("invalid_funding_rate")


def _public_get(path: str, params: dict[str, str]) -> dict:
    request = urllib.request.Request(BASE + path + "?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": "termux-proper-barrier-paper/1"})
    with urllib.request.urlopen(request, timeout=15) as response:
        data = json.load(response)
    if data.get("retCode") != 0:
        raise RuntimeError("bybit_public_error:" + str(data.get("retCode")))
    return data


def fetch_frame(symbol: str, now_ms: int) -> MarketFrame:
    ticker = _public_get("/v5/market/tickers", {"category": "linear", "symbol": symbol})
    candles = _public_get("/v5/market/kline", {"category": "linear", "symbol": symbol,
                                               "interval": "60", "limit": "200"})
    rows = ticker["result"]["list"]
    if len(rows) != 1 or rows[0].get("symbol") != symbol:
        raise ValueError("ticker_missing_or_mismatch")
    item = rows[0]
    # Bybit returns the newest candle first. Exclude the still-forming hourly bar.
    closed = sorted((int(row[0]), _positive(row[4], "close"))
                    for row in candles["result"]["list"] if int(row[0]) + HOUR_MS <= now_ms)
    if not closed:
        raise ValueError("closed_candles_missing")
    return MarketFrame(symbol, int(ticker["time"]), closed[-1][0] + HOUR_MS,
                       tuple(price for _, price in closed), _positive(item["bid1Price"], "bid"),
                       _positive(item["ask1Price"], "ask"), _positive(item["markPrice"], "mark"),
                       float(item["fundingRate"]))


def execution_price(side: Side, frame: MarketFrame, *, entry: bool) -> float:
    # Cross the spread; charge an additional modeled 5 bps per side.
    if (side == Side.BUY) == entry:
        return frame.ask * (1 + SLIP_PER_SIDE)
    return frame.bid * (1 - SLIP_PER_SIDE)


class PaperBook:
    """SQLite-backed one-position paper account; one signal per closed candle."""

    def __init__(self, path: Path, cfg: BarrierConfig, capital: float) -> None:
        cfg.validate()
        capital = _positive(capital, "capital")
        if cfg.max_notional_usd > capital * 0.20:
            raise ValueError("max_notional_exceeds_symbol_cap")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS config (symbol TEXT PRIMARY KEY, capital REAL NOT NULL, cfg TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, bar_ms INTEGER NOT NULL, entry_ms INTEGER NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL, notional REAL NOT NULL, entry_price REAL NOT NULL, entry_fee REAL NOT NULL, entry_mark REAL NOT NULL, status TEXT NOT NULL, exit_ms INTEGER, exit_price REAL, exit_reason TEXT, net_pnl REAL)")
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS trade_signal ON trades(symbol,bar_ms)")
        self.db.execute("CREATE TABLE IF NOT EXISTS halt (symbol TEXT PRIMARY KEY, reason TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS alerts (symbol TEXT PRIMARY KEY, sent_ms INTEGER NOT NULL, message_id TEXT NOT NULL)")
        cfg_json = json.dumps({"symbol": cfg.symbol, "rule": cfg.rule, "barrier_pct": cfg.barrier_pct,
                               "max_hold_bars": cfg.max_hold_bars, "max_notional_usd": cfg.max_notional_usd}, sort_keys=True)
        other = self.db.execute("SELECT symbol FROM config LIMIT 1").fetchone()
        if other and other["symbol"] != cfg.symbol:
            raise ValueError("one_symbol_per_paper_db")
        prior = self.db.execute("SELECT capital,cfg FROM config WHERE symbol=?", (cfg.symbol,)).fetchone()
        if prior and (prior["capital"] != capital or prior["cfg"] != cfg_json):
            raise ValueError("paper_book_config_changed_use_new_db")
        self.db.execute("INSERT OR IGNORE INTO config VALUES (?,?,?)", (cfg.symbol, capital, cfg_json))
        self.db.commit()
        self.cfg, self.capital = cfg, capital

    def maybe_alert(self, result: dict, channel_id: str,
                    sender=send_discord_alert) -> dict | None:
        """Only a successful send starts the persistent, per-symbol cooldown."""
        probability = result.get("p_up")
        if not isinstance(probability, (int, float)) or not math.isfinite(probability) or probability <= ALERT_THRESHOLD:
            return None
        now_ms = result["observed_ms"]
        prior = self.db.execute("SELECT sent_ms FROM alerts WHERE symbol=?", (self.cfg.symbol,)).fetchone()
        if prior and 0 <= now_ms - prior["sent_ms"] < ALERT_COOLDOWN_MS:
            return None
        message = (f"베리어 페이퍼 상승확률 {probability * 100:.2f}% ({self.cfg.symbol}) · 55% 초과\n"
                   f"Brier 게이트 {'통과' if result['brier_passed'] else '미통과'} · "
                   f"모의 동작 {result['action']} · 실거래 신호가 아닙니다.")
        message_id = sender(channel_id, message)
        self.db.execute("INSERT INTO alerts(symbol,sent_ms,message_id) VALUES (?,?,?) "
                        "ON CONFLICT(symbol) DO UPDATE SET sent_ms=excluded.sent_ms,message_id=excluded.message_id",
                        (self.cfg.symbol, now_ms, message_id))
        self.db.commit()
        return {"mode": "PUBLIC_PAPER_ONLY", "action": "ALERT_SENT", "symbol": self.cfg.symbol,
                "observed_ms": now_ms, "discord_message_id": message_id}

    def halted(self) -> bool:
        return bool(self.db.execute("SELECT 1 FROM halt WHERE symbol=?", (self.cfg.symbol,)).fetchone())

    def _exit(self, trade: sqlite3.Row, frame: MarketFrame, now_ms: int, reason: str) -> float:
        price = execution_price(Side(trade["side"]), frame, entry=False)
        direction = 1 if trade["side"] == Side.BUY.value else -1
        pnl = direction * trade["qty"] * (price - trade["entry_price"])
        pnl -= trade["entry_fee"] + trade["qty"] * price * FEE_PER_SIDE
        # Expected funding charge is provisioned once, not misreported as actual settlement.
        pnl -= trade["notional"] * self.cfg.expected_funding_bps / 10_000
        self.db.execute("UPDATE trades SET status='CLOSED',exit_ms=?,exit_price=?,exit_reason=?,net_pnl=? WHERE id=?",
                        (now_ms, price, reason, pnl, trade["id"]))
        return pnl

    def tick(self, frame: MarketFrame, now_ms: int) -> dict:
        frame.validate(now_ms)
        if frame.symbol != self.cfg.symbol:
            raise ValueError("paper_book_symbol_mismatch")
        # Keep the Brier and original strategy estimate observable; neither gates
        # this paper-only probability-threshold experiment.
        report = validate_brier_edge(frame.closes, barrier_pct=self.cfg.barrier_pct,
                                     max_hold_bars=self.cfg.max_hold_bars)
        estimate = predict_barrier_up_prob(frame.closes, funding_rate=frame.funding_rate)
        shadow_intent = propose_intent(estimate.p_up, self.cfg,
                                       idempotency_key=f"paper-{self.cfg.symbol}-{frame.closed_bar_ms}")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.halted():
                raise RuntimeError("paper_book_halted")
            trade = self.db.execute("SELECT * FROM trades WHERE symbol=? AND status='OPEN'", (self.cfg.symbol,)).fetchone()
            action, reason = "HOLD" if trade else "WAIT", ""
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
            else:
                prior = self.db.execute("SELECT 1 FROM trades WHERE symbol=? AND bar_ms=?", (self.cfg.symbol, frame.closed_bar_ms)).fetchone()
                if prior:
                    reason = "bar_already_evaluated"
                else:
                    if estimate.p_up < PAPER_ENTRY_THRESHOLD:
                        reason = "probability_below_entry_threshold"
                    else:
                        # Preserve the original Brier sizing above its no-bet zone;
                        # use the minimum notional at the new 54.1% boundary.
                        notional = max(self.cfg.min_notional_usd,
                                       round(2 * (estimate.p_up - 0.5) * self.cfg.max_notional_usd, 2))
                        if symbol_weight_violation(notional, 0, self.capital):
                            reason = "symbol_weight_violation"
                        else:
                            price = execution_price(Side.BUY, frame, entry=True)
                            qty = notional / price
                            fee = notional * FEE_PER_SIDE
                            self.db.execute("INSERT INTO trades (symbol,bar_ms,entry_ms,side,qty,notional,entry_price,entry_fee,entry_mark,status) VALUES (?,?,?,?,?,?,?,?,?,'OPEN')",
                                            (self.cfg.symbol, frame.closed_bar_ms, now_ms, Side.BUY.value,
                                             qty, notional, price, fee, frame.mark))
                            action, reason = "OPEN", "probability_threshold_met"
            trade = self.db.execute("SELECT * FROM trades WHERE symbol=? AND status='OPEN'", (self.cfg.symbol,)).fetchone()
            realized = self.db.execute("SELECT COALESCE(SUM(net_pnl),0) FROM trades WHERE symbol=? AND status='CLOSED'", (self.cfg.symbol,)).fetchone()[0]
            unrealized = 0.0
            if trade:
                price = execution_price(Side(trade["side"]), frame, entry=False)
                direction = 1 if trade["side"] == Side.BUY.value else -1
                unrealized = direction * trade["qty"] * (price - trade["entry_price"])
                unrealized -= trade["entry_fee"] + trade["qty"] * price * FEE_PER_SIDE
                unrealized -= trade["notional"] * self.cfg.expected_funding_bps / 10_000
            equity = self.capital + realized + unrealized
            if drawdown_triggered(equity, self.capital):
                if trade:
                    realized += self._exit(trade, frame, now_ms, "drawdown_5pct")
                    unrealized = 0.0
                    trade = None
                    action, reason = "HALT_CLOSE", "drawdown_5pct"
                self.db.execute("INSERT OR IGNORE INTO halt VALUES (?, 'drawdown_5pct')", (self.cfg.symbol,))
            self.db.commit()
            return {"mode": "PUBLIC_PAPER_ONLY", "action": action, "reason": reason,
                    "symbol": self.cfg.symbol, "bar_ms": frame.closed_bar_ms,
                    "observed_ms": now_ms, "quote_ms": frame.quote_ms,
                    "bid": frame.bid, "ask": frame.ask, "mark": frame.mark,
                    "funding_rate": frame.funding_rate,
                    "p_up": estimate.p_up, "regime": estimate.regime,
                    "entry_policy": "paper_long_p_up_ge_0.541",
                    "trend_z": estimate.trend_z, "fade_z": estimate.fade_z,
                    "funding_tilt": estimate.funding_tilt,
                    "shadow_side": shadow_intent.side.value if shadow_intent else None,
                    "shadow_notional_usd": shadow_intent.notional_usd if shadow_intent else None,
                    "brier_samples": report.samples, "brier_model_score": report.model_brier,
                    "brier_baseline_score": report.baseline_brier, "brier_gap": report.brier_gap,
                    "brier_passed": report.passed,
                    "equity_est_usd": round(self.capital + realized + unrealized, 4),
                    "realized_est_usd": round(realized, 4), "unrealized_est_usd": round(unrealized, 4),
                    "open": bool(trade), "halted": self.halted()}
        except Exception:
            self.db.rollback()
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Proper Barrier realtime paper; public Bybit mainnet data only")
    parser.add_argument("--symbol", choices=("BTCUSDT", "ETHUSDT"), default="BTCUSDT")
    parser.add_argument("--capital", type=float, default=1000)
    parser.add_argument("--max-notional", type=float, default=50.0)
    parser.add_argument("--barrier-pct", type=float, default=0.02)
    parser.add_argument("--interval", type=int, default=30, help="poll seconds, minimum 15")
    parser.add_argument("--db", type=Path, default=Path(".paper/proper_barrier.sqlite3"))
    parser.add_argument("--log", type=Path, default=Path(".paper/proper-barrier.jsonl"),
                        help="rotated detailed JSONL (20 MB x 5 files = 100 MB max)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--alert-channel-id", default=os.environ.get("PAPER_ALERT_CHANNEL_ID", ""),
                        help="Discord channel for p_up >55%% alerts; empty disables alerts")
    args = parser.parse_args(argv)
    if args.interval < 15:
        parser.error("interval must be >=15 seconds")
    if args.alert_channel_id and not args.alert_channel_id.isdecimal():
        parser.error("alert-channel-id must be numeric")
    cfg = BarrierConfig(symbol=args.symbol, barrier_pct=args.barrier_pct, max_notional_usd=args.max_notional)
    try:
        book = PaperBook(args.db, cfg, args.capital)
    except ValueError as exc:
        parser.error(str(exc))
    logger = make_record_logger(args.log)
    while True:
        if book.halted():
            emit_record({"mode": "PUBLIC_PAPER_ONLY", "action": "HALT", "reason": "drawdown_5pct",
                         "observed_ms": int(time.time() * 1000)}, logger)
            return 2
        try:
            now_ms = int(time.time() * 1000)
            frame = fetch_frame(args.symbol, now_ms)
            result = book.tick(frame, int(time.time() * 1000))
            emit_record(result, logger)
            if args.alert_channel_id:
                try:
                    alert = book.maybe_alert(result, args.alert_channel_id)
                    if alert:
                        emit_record(alert, logger)
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    # Discord errors must not stop market-data evaluation or paper accounting.
                    emit_record({"mode": "PUBLIC_PAPER_ONLY", "action": "ALERT_ERROR",
                                 "reason": type(exc).__name__, "observed_ms": int(time.time() * 1000)}, logger)
            if result["halted"]:
                return 2
        except (OSError, ValueError, KeyError, IndexError, RuntimeError) as exc:
            emit_record({"mode": "PUBLIC_PAPER_ONLY", "action": "DATA_ERROR", "reason": str(exc),
                         "observed_ms": int(time.time() * 1000)}, logger)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())

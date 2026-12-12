"""Offline regression for live-data paper bookkeeping and safety boundaries."""
from __future__ import annotations

import math
import json

import pytest

from scripts.run_proper_barrier_paper import HOUR_MS, MarketFrame, PaperBook, fetch_frame, make_record_logger, send_discord_alert
from scripts.report_proper_barrier_paper import brier_summary
from strategies.proper_barrier import BarrierConfig

NOW = 1_800_000_000_000


def frame(*, mark=100.0, bid=99.99, ask=100.01, quote_ms=NOW, closed_bar_ms=NOW):
    closes = tuple(100 + math.sin(i * 0.45) * 3 for i in range(199))
    return MarketFrame("BTCUSDT", quote_ms, closed_bar_ms, closes, bid, ask, mark, 0.0)


def test_restarts_do_not_duplicate_signal_and_mark_stop_exits(tmp_path):
    db = tmp_path / "book.db"
    cfg = BarrierConfig(max_notional_usd=100)
    book = PaperBook(db, cfg, 1000)
    first = book.tick(frame(), NOW)
    assert first["action"] == "OPEN"
    assert book.tick(frame(), NOW)["action"] == "HOLD"
    book.db.close()
    book = PaperBook(db, cfg, 1000)
    # Oscillating fixture produces a short; adverse mark movement crosses the SL.
    adverse = frame(mark=103, bid=102.99, ask=103.01)
    closed = book.tick(adverse, NOW)
    assert closed["action"] == "CLOSE"
    assert closed["reason"] == "stop_loss_mark"
    assert closed["realized_est_usd"] < 0
    assert book.tick(adverse, NOW)["reason"] == "bar_already_evaluated"
    assert book.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def test_stale_quote_rejected_without_book_mutation(tmp_path):
    book = PaperBook(tmp_path / "book.db", BarrierConfig(), 1000)
    with pytest.raises(ValueError, match="stale_quote"):
        book.tick(frame(quote_ms=NOW - 61_000), NOW)
    assert book.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


def test_drawdown_latches_halt_and_prevents_restart(tmp_path):
    db = tmp_path / "book.db"
    cfg = BarrierConfig(max_notional_usd=200)
    book = PaperBook(db, cfg, 1000)
    assert book.tick(frame(), NOW)["action"] == "OPEN"
    # Price gap beyond the stop: fill is at the observed ask, not the stop threshold.
    result = book.tick(frame(mark=250, bid=249.99, ask=250.01), NOW)
    assert result["halted"] is True
    assert result["open"] is False
    book.db.close()
    book = PaperBook(db, cfg, 1000)
    assert book.halted()
    with pytest.raises(RuntimeError, match="paper_book_halted"):
        book.tick(frame(), NOW)


def test_new_candle_required_before_reentry(tmp_path):
    book = PaperBook(tmp_path / "book.db", BarrierConfig(max_notional_usd=100), 1000)
    assert book.tick(frame(), NOW)["action"] == "OPEN"
    book.tick(frame(mark=103, bid=102.99, ask=103.01), NOW)
    next_frame = frame(quote_ms=NOW + HOUR_MS, closed_bar_ms=NOW + HOUR_MS)
    assert book.tick(next_frame, NOW + HOUR_MS)["action"] == "OPEN"


def test_public_fetch_uses_closed_candle_only(monkeypatch):
    from scripts import run_proper_barrier_paper as mod
    start = NOW - HOUR_MS
    calls = []

    def fake_get(path, params):
        calls.append(path)
        if path.endswith("tickers"):
            return {"retCode": 0, "time": NOW, "result": {"list": [{"symbol": "BTCUSDT", "bid1Price": "99", "ask1Price": "101", "markPrice": "100", "fundingRate": "0.0001"}]}}
        return {"retCode": 0, "result": {"list": [[str(NOW), "0", "0", "0", "999", "0", "0"],
                                                 [str(start), "0", "0", "0", "100", "0", "0"]]}}

    monkeypatch.setattr(mod, "_public_get", fake_get)
    result = fetch_frame("BTCUSDT", NOW)
    assert result.closes == (100.0,)
    assert calls == ["/v5/market/tickers", "/v5/market/kline"]


def test_separate_symbol_requires_separate_account_db(tmp_path):
    path = tmp_path / "book.db"
    PaperBook(path, BarrierConfig(symbol="BTCUSDT"), 1000).db.close()
    with pytest.raises(ValueError, match="one_symbol_per_paper_db"):
        PaperBook(path, BarrierConfig(symbol="ETHUSDT"), 1000)


def test_blocked_gate_still_records_funding_aware_shadow_probability(tmp_path):
    book = PaperBook(tmp_path / "book.db", BarrierConfig(), 1000)
    flat = MarketFrame("BTCUSDT", NOW, NOW, (100.0,) * 199,
                       99.99, 100.01, 100.0, 0.001)
    result = book.tick(flat, NOW)
    assert result["action"] == "WAIT"
    assert result["reason"] == "brier_gate_blocked"
    assert result["brier_passed"] is False
    assert result["p_up"] < 0.5  # live funding tilt is still evaluated
    assert result["shadow_side"] == "sell"
    assert result["brier_samples"] >= 10
    assert book.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


def test_detailed_log_rotates_under_total_budget(tmp_path):
    path = tmp_path / "paper.jsonl"
    logger = make_record_logger(path, segment_bytes=200, backups=4)
    for n in range(30):
        logger.info(json.dumps({"n": n, "padding": "x" * 70}))
    for handler in logger.handlers:
        handler.flush()
        handler.close()
    files = list(tmp_path.glob("paper.jsonl*"))
    assert len(files) <= 5
    assert sum(p.stat().st_size for p in files) <= 1000
    assert json.loads(path.read_text().splitlines()[-1])["n"] == 29


def test_brier_report_interprets_negative_score_direction():
    record = {"brier_model_score": -0.263562, "brier_baseline_score": -0.25,
              "brier_gap": -0.013562, "brier_samples": 32, "brier_passed": False}
    figures, judgment = brier_summary(record)
    assert "-0.263562" in figures and "-0.250000" in figures
    assert "-0.013562" in figures and "32건" in figures
    assert "낫지 않아" in judgment and "미통과" in judgment
    record.update(brier_model_score=-0.24, brier_gap=0.01, brier_passed=True)
    _, judgment = brier_summary(record)
    assert "기준보다 나아" in judgment and "게이트 통과" in judgment


def test_discord_alert_strict_threshold_cooldown_and_restart(tmp_path):
    path = tmp_path / "book.db"
    cfg = BarrierConfig()
    book = PaperBook(path, cfg, 1000)
    sent = []

    def sender(channel, message):
        sent.append((channel, message))
        return str(len(sent))

    def result(probability, when):
        return {"p_up": probability, "observed_ms": when,
                "brier_passed": False, "action": "WAIT"}

    assert book.maybe_alert(result(0.55, NOW), "123", sender) is None
    assert book.maybe_alert(result(0.550001, NOW), "123", sender)["action"] == "ALERT_SENT"
    assert "Brier 게이트 미통과" in sent[0][1]
    assert book.maybe_alert(result(0.7, NOW + 1_799_999), "123", sender) is None
    book.db.close()
    book = PaperBook(path, cfg, 1000)
    assert book.maybe_alert(result(0.7, NOW + 1_799_999), "123", sender) is None
    assert book.maybe_alert(result(0.7, NOW + 1_800_000), "123", sender)
    assert len(sent) == 2


def test_failed_discord_alert_does_not_start_cooldown(tmp_path):
    book = PaperBook(tmp_path / "book.db", BarrierConfig(), 1000)
    result = {"p_up": 0.56, "observed_ms": NOW, "brier_passed": True, "action": "WAIT"}

    def fail(*_args):
        raise OSError("delivery failed")

    with pytest.raises(OSError):
        book.maybe_alert(result, "123", fail)
    assert book.db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 0
    assert book.maybe_alert(result, "123", lambda *_args: "42")


def test_discord_sender_uses_configured_channel_and_no_mentions(monkeypatch):
    from scripts import run_proper_barrier_paper as mod
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self, *_args):
            return b'{"id":"999"}'

    def fake_open(request, timeout):
        assert request.full_url.endswith("/channels/123/messages")
        assert request.get_header("Authorization") == "Bot test-token"
        assert json.loads(request.data)["allowed_mentions"] == {"parse": []}
        assert timeout == 15
        return Response()

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_open)
    assert send_discord_alert("123", "paper alert") == "999"

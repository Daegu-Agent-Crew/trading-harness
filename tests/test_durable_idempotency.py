from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
import pytest
from harness.idempotency import DurableIntentStore, IntentConflictError
from harness.models import OrderIntent


def intent():
    return OrderIntent('carry','BTCUSDT','buy',100,50,'2026-12-31T00:00:00Z','event-1')


def test_restart_does_not_authorize_second_submission(tmp_path):
    path=tmp_path/'intents.db'
    first=DurableIntentStore(path,'paper-account').reserve(intent())
    again=DurableIntentStore(path,'paper-account').reserve(intent())
    assert first.is_new and not again.is_new
    assert first.client_order_id == again.client_order_id
    assert len(first.client_order_id) <= 36


def test_concurrent_reservation_has_one_winner(tmp_path):
    path=tmp_path/'intents.db'
    DurableIntentStore(path,'paper')
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows=list(pool.map(lambda _:DurableIntentStore(path,'paper').reserve(intent()),range(16)))
    assert sum(x.is_new for x in rows)==1
    assert len({x.client_order_id for x in rows})==1


def test_changed_payload_is_not_silent_retry(tmp_path):
    store=DurableIntentStore(tmp_path/'db','paper');store.reserve(intent())
    with pytest.raises(IntentConflictError): store.reserve(replace(intent(),notional_usd=200))
    assert not store.reserve(intent()).is_new


def test_accounts_are_separate(tmp_path):
    path=tmp_path/'db'
    a=DurableIntentStore(path,'paper').reserve(intent())
    b=DurableIntentStore(path,'testnet').reserve(intent())
    assert a.is_new and b.is_new and a.client_order_id!=b.client_order_id


def test_invalid_intent_not_reserved(tmp_path):
    store=DurableIntentStore(tmp_path/'db','paper')
    with pytest.raises(ValueError): store.reserve(replace(intent(),notional_usd=-1))
    assert store.reserve(intent()).is_new


def test_unavailable_store_fails_closed(tmp_path):
    with pytest.raises(sqlite3.OperationalError): DurableIntentStore(tmp_path/'missing'/'db','paper')


def test_memory_only_store_rejected():
    with pytest.raises(ValueError): DurableIntentStore(':memory:','paper')

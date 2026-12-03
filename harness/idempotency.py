"""Durable intent reservation. No exchange calls; ambiguous sends never auto-retry.

One database per account/environment, shared by all local submitting processes.
Only the caller that receives is_new=True may submit, AFTER other gates pass.
An existing reservation requires exchange reconciliation, not another submit.
"""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import sqlite3

from harness.models import OrderIntent


class IntentConflictError(ValueError):
    pass


@dataclass(frozen=True)
class Reservation:
    client_order_id: str
    is_new: bool


class DurableIntentStore:
    def __init__(self, path: str | Path, namespace: str):
        if str(path) == ':memory:' or not str(path):
            raise ValueError('persistent database path required')
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError('account/environment namespace required')
        self.path = str(path)
        self.namespace = namespace
        db = self._connect()
        try:
            db.execute('CREATE TABLE IF NOT EXISTS intents ('
                       'namespace TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, '
                       'client_order_id TEXT NOT NULL UNIQUE, PRIMARY KEY(namespace,key))')
            db.commit()
        finally:
            db.close()

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute('PRAGMA synchronous=FULL')
        return db

    def reserve(self, intent: OrderIntent) -> Reservation:
        # Normalize through the contract without mutating caller-owned objects.
        normalized = OrderIntent.from_json(intent.to_json())
        payload = normalized.to_json()
        key = normalized.idempotency_key
        token = sha256((self.namespace + '\0' + key).encode()).hexdigest()[:30]
        client_id = 'cle2-' + token  # 35 ASCII chars; pair legs need distinct intents/keys.
        db = self._connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT payload, client_order_id FROM intents WHERE namespace=? AND key=?', (self.namespace,key)).fetchone()
            if row:
                if row[0] != payload:
                    raise IntentConflictError('idempotency key reused with different payload')
                db.commit()
                return Reservation(row[1],False)
            db.execute('INSERT INTO intents VALUES (?,?,?,?)', (self.namespace,key,payload,client_id))
            db.commit()  # Reservation is durable BEFORE any exchange operation.
            return Reservation(client_id,True)
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

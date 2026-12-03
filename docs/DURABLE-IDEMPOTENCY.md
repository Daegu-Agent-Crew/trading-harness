# P0-4: durable reservations (review candidate)
작성: 레노버(AI) · CLE2 #175 · 2026-12-03

`harness.idempotency.DurableIntentStore` adds SQLite-backed key → client_order_id mapping.
This does not replace the existing in-memory guard or enable any exchange adapter.

```python
store = DurableIntentStore('/persistent/account-paper.sqlite', 'paper-account-1')
# Only after contract, expiry, risk, halt and filter checks:
reservation = store.reserve(intent)
if reservation.is_new:
    # Future adapter: use reservation.client_order_id to submit exactly this intent.
    pass
else:
    # Reconcile with exchange by the SAME client_order_id. Never blindly resubmit.
    pass
```

- One persistent database per account/environment, shared by all submitting processes on one host.
- SQLite transaction serializes competing reservations. Commit occurs before caller may send.
- Changed payload with same key is rejected, not silently interpreted as a retry.
- Process crash after reservation/before send leaves an uncertain reservation. Availability is sacrificed to avoid double submission. An operator/adapter must reconcile; this API has no auto-expiry/delete.
- A database failure propagates; never fall back to an empty memory guard.
- Two pair legs need distinct intents/keys. Never use this parent mapping for both legs.
- Backup and retain database across deployment; deleting/restoring old state defeats deduplication.
- Multiple hosts require a shared transactional service. This is NOT a distributed exactly-once guarantee.
- Exchange-side ID uniqueness/status lookup, pair rollback, HALT lock, and risk/expiry orchestration remain open. No live integration claimed.

## Verification / falsification
Expected: restarting or concurrent reservations cannot authorize a second submission.
Counterexample: second `is_new=True`, changed payload accepted, or I/O failure returns permission.
Tests cover restart, 16 concurrent submissions/8 threads, account namespaces, altered payload, invalid intents, inaccessible DB, memory-only rejection. Run `python -m pytest -q`.

## Existing policy discrepancy (unchanged)
CLE2 #175 mentions leverage 1x while current `risk.py` uses 3x. No cap was raised or chosen here. Resolve the applicable signed risk policy before any live integration.

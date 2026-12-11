# Gates: barrier paper shadow probability and bounded logs

OWNS: scripts/run_proper_barrier_paper.py, tests/test_proper_barrier_paper.py, docs/PROPER-BARRIER-PAPER.md, GATES.md

Scope: Record the BTC/ETH barrier-up forecast on every valid public-data poll regardless of the Brier entry gate, retain paper-only behavior, and cap detailed JSONL logs at 100,000,000 bytes.

- [x] G1: Brier-blocked ticks still emit a finite p_up while leaving the book unchanged
  CHECK: python3 -m pytest tests/test_proper_barrier_paper.py -q
  EXPECT: 8 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=0f858df05ef20d479f37324bf63700b297fc066e24475697630a48d7c03dc428; exit=0; EXPECT=matched; output-sha256=70c4f4bb4d018c0a3e7a4462aed9a1cd84dca1dcb114909b3ccc01de4c33b57b; output-bytes=716; shell=/bin/sh; cwd=/data/data/com.termux/files/home/.openclaw/workspace/trading-harness; path=788d07997a18/6 entries

- [x] G2: The project suite passes apart from its pre-existing fixed-time live-runner failure
  CHECK: python3 -m pytest tests/ -q --deselect=tests/test_live_safety_review.py::test_runner_entry_goes_through_engine_once_per_bar
  EXPECT: 414 passed, 1 deselected
  EVIDENCE: automatic-evidence=v1; definition-sha256=ae25884f0d63aaf22b79bd095ae61438f5d91e9ba376b4d21cb130fa80dd57cf; exit=0; EXPECT=matched; output-sha256=1d4a0441730787377da20ab68482612ea75c345615708c6561d88ec33c883619; output-bytes=1132; shell=/bin/sh; cwd=/data/data/com.termux/files/home/.openclaw/workspace/trading-harness; path=788d07997a18/6 entries

- [x] G3: A public-data once run writes detailed JSONL and reports a probability
  EVIDENCE: `--once --db .paper/shadow-smoke.sqlite3 --log .paper/shadow-smoke.jsonl` completed on Bybit public data; JSONL action=WAIT, p_up=0.489008, brier_passed=false.

- [x] G4: The restarted background process continues polling and the total rotated JSONL size stays within 100,000,000 bytes
  EVIDENCE: gateway session ember-falcon emitted two 30-second-separated records at observed_ms 1797015769430 and 1797015799773; JSONL had 2 records, 1 file, 1,289 bytes; SQLite trade count 0. Rotation is separately exercised in G1 test suite.

# Gates: barrier paper shadow probability and bounded logs

OWNS: scripts/run_proper_barrier_paper.py, scripts/run_proper_barrier.py, tests/test_proper_barrier_paper.py, docs/PROPER-BARRIER-PAPER.md, GATES.md

Scope: Record the BTC/ETH barrier-up forecast on every valid public-data poll regardless of the Brier entry gate, retain paper-only behavior, and cap detailed JSONL logs at 100,000,000 bytes. Wire the existing optional runner clock into its engine so the fixed-time regression test remains deterministic; live default timing is unchanged.

- [x] G1: Brier-blocked ticks still emit a finite p_up while leaving the book unchanged
  CHECK: python3 -m pytest tests/test_proper_barrier_paper.py -q
  EXPECT: 8 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=0f858df05ef20d479f37324bf63700b297fc066e24475697630a48d7c03dc428; exit=0; EXPECT=matched; output-sha256=70c4f4bb4d018c0a3e7a4462aed9a1cd84dca1dcb114909b3ccc01de4c33b57b; output-bytes=716; shell=/bin/sh; cwd=/data/data/com.termux/files/home/.openclaw/workspace/trading-harness; path=788d07997a18/6 entries

- [x] G2: The complete project suite passes, including the fixed-time live-runner regression
  CHECK: python3 -m pytest tests/ -q
  EXPECT: 415 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=b40784f7ac1cb06b79db148296a61efb2dd41f87cabd6734586dfaab7600b7fd; exit=0; EXPECT=matched; output-sha256=2ce3e237229ba645118f09457a5e472a167adb8373e85633c22f3f60fed064f6; output-bytes=1118; shell=/bin/sh; cwd=/data/data/com.termux/files/home/.openclaw/workspace/trading-harness; path=788d07997a18/6 entries

- [x] G3: A public-data once run writes detailed JSONL and reports a probability
  EVIDENCE: `--once --db .paper/shadow-smoke.sqlite3 --log .paper/shadow-smoke.jsonl` completed on Bybit public data; JSONL action=WAIT, p_up=0.489008, brier_passed=false.

- [x] G4: The restarted background process continues polling and the total rotated JSONL size stays within 100,000,000 bytes
  EVIDENCE: gateway session ember-falcon emitted two 30-second-separated records at observed_ms 1797015769430 and 1797015799773; JSONL had 2 records, 1 file, 1,289 bytes; SQLite trade count 0. Rotation is separately exercised in G1 test suite.

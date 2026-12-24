# Fresh Clone Setup — End-to-End Verification

*Korean edition: [ko/FRESH_CLONE_SETUP.md](ko/FRESH_CLONE_SETUP.md)*

> Scope: disposable development setup. Do not run reset commands against the production adjudication ledger. The dated smoke record at the end is historical evidence, not a fresh-clone run or a current service-health guarantee.

Use this procedure for a first install, a reinstall or contributor onboarding. It exercises a local installation with live market sources. GitHub Actions uses a seeded database for its browser suite. [CI and testing](ARCHITECTURE.md#cicd-pipeline-main-ci-cdyml)

> **When to run**: after a fresh clone, after resetting the environment, after a major dependency upgrade, and as a quarterly health check. Do not run it on every PR. The network work takes 20-30 minutes, and the results depend on the state of external APIs.

---

## 1. Prerequisites

| Item | Required version | Installation |
|------|----------|---------|
| Python | 3.12 | `brew install python@3.12` |
| uv | latest | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| TA-Lib (C lib) | latest | `brew install ta-lib` |
| Node.js | `^22.22.2 \|\| ^24.15.0 \|\| >=26.0.0` | `brew install node@22` |
| Git | any | Probably already installed |

**Expected runtime (on an M2 Pro)**:

- `make setup`: 2-3 min (deps install + DB init)
- `make universe-sync-us`: 10-20 s (Wikipedia scrape)
- `make universe-sync-kr`: 10-30 s (FDR/KRX fetch; skipped when the network is unstable)
- `make collect-universe`: 15-20 min (yfinance in parallel for the US universe + pykrx sequentially for KR)
- `make validate-universe`: 3-5 s (includes the live fetch; the DB-only check is `make validate-universe-cache`)

**Total expected**: 20-30 min (depends on network + API state).

---

## 2. Fresh Clone Commands (Exact Order)

```bash
# 0. Clone + branch
git clone https://github.com/researcherhojin/nuri-quant.git
cd nuri-quant
git checkout main

# 1. Environment + DB initialization
cp config/portfolio.example.yaml config/portfolio.yaml  # make setup imports it (fails if missing; gitignored)
make setup                       # venv + deps + DB schema + portfolio import
cd frontend && npm ci && cd ..   # frontend deps

# 2. Universe sync (optional — can be skipped with the default universe.yaml)
make universe-sync-us            # dry-run: check the Wikipedia S&P 500 diff
make universe-sync-kr            # dry-run: KOSPI 200 diff (finance-datareader is a default dependency)
make universe-sync-apply         # apply to the actual universe.yaml (additions only)

# 3. Data collection
make collect-universe            # US + KR prices/fundamentals/wallstreet/estimates (~15 min)
# Optional: fetch 1y OHLCV for technical analysis (required after P1 A)
make collect-universe-1y         # backfill 1 year of price history (~10-15 min)

# 4. Validation
.venv/bin/python scripts/doc/validate_universe.py         # coverage gate: 5 DB checks + 1 per successful upstream fetch (up to 7)
.venv/bin/python scripts/doc/validate_universe.py --no-fetch  # for CI (skips the network)
make validate-portfolio                                   # check each portfolio.yaml ticker in the DB

# 5. Start the servers (visual check)
make start                       # API :8001 + Dashboard :3000
# Open http://localhost:3000 in a browser
```

---

## 3. Expected Success Signals

These are the outputs to check after each step completes. If a success signal does not appear, follow the triage in section 4.

With `make start` running, check the API from another terminal and open the dashboard in a browser. The API should return `{"status":"ok"}`. Use the dashboard's freshness view to check whether collection populated the data it needs. [Dashboard overview](OVERVIEW.md)

```bash
curl -fsS http://localhost:8001/api/health
```

| Step | Success signal | Failure signal |
|------|----------|----------|
| `make setup` | `=== Sync complete: -N +M ===` (the closing message of `scripts/ops/import_portfolio.py`) | ModuleNotFoundError / sqlite error |
| `make universe-sync-us` | `S&P 500: N종목 fetched` log line (N ≈ 500) + diff summary | Wikipedia 403 / HTTP error |
| `make universe-sync-kr` | `KOSPI 200: N종목 fetched` log line (N ≈ 200), or, if FDR is not installed or the KRX source fails, a `KR sync 건너뜀` warning + `KR KOSPI 200: ⏭️  건너뜀` | unexpected traceback |
| `make collect-universe` | `prices [universe]: 100%\|` tqdm completion + `수집 결과: ... 성공 / ... 실패` summary | silent hang > 5 min / 500 lines of ERROR |
| `make collect-universe-1y` | SPY rows in `prices` ≥ 200 (`SELECT COUNT(*) FROM prices WHERE ticker='SPY'`) | rows < 50 |
| `validate_universe.py` | every executed check PASS → exit 0 (7/7 when both upstream fetches succeed; `--no-fetch`: 5/5) | any FAIL check, or `exit 1` |

**5/5 PASS thresholds** (measured 2026-04-15):

- prices ≥ 95% (measured 99%)
- fundamentals ≥ 80% (measured 99%)
- analyst_ratings ≥ 70% (measured 97%)
- insider_trades ≥ 50% (measured 97%)
- superinvestors ≥ 80% (measured 97%)

---

## 4. Failure Triage

| Symptom | Possible cause | Fix |
|------|----------|------|
| `FileNotFoundError: config/universe.yaml 가 없습니다` | the tracked file was deleted (`make setup` does not create it) | `git checkout main -- config/universe.yaml` |
| `YAML 파싱 실패` | manual editing error | `git checkout main -- config/universe.yaml` |
| Wikipedia 403 / timeout | User-Agent blocked | Retry after 10 minutes. If it keeps failing, run KR only (`.venv/bin/python -m nuri.collectors.universe_sync --market kr`) |
| pykrx stall / hang after 60 tickers | KR rate-limit | Normal behavior. Sequential fetching + a 0.1s sleep are already applied, so wait 15-30 minutes |
| many yfinance 404s | ticker delisting (normal) | Failures of up to 5-10% are acceptable. The summary shows them |
| a FAIL check in `validate_universe.py` | coverage below the threshold for a specific table | Rerun the corresponding collector (`make wallstreet`, etc.) |
| Dashboard 500 error | API server not running | Start `make api` on its own + check the logs |
| OOM during `make collect-universe-1y` | too many parallel workers | The default is 10 threads. Adjust `max_workers=10` in `nuri/collectors/stock.py` |

**Debugging**: Check the latest report in `data/reports/YYYY-MM-DD/`. `scripts/doc/validate_universe.py` prints a detailed table (supported flags: `--no-fetch`, `--format {table,json}`; the default is table).

---

## 5. Cleanup / Reset (Preparing a Rerun)

```bash
# Level 1: reset only the DB (fast)
rm data/portfolio.db
make setup                       # schema + portfolio re-import

# Level 2: include build artifacts
make clean-all                   # __pycache__ + build + token cache

# Level 3: full reset (deps must be reinstalled)
make clean-deep                  # clean-all + delete frontend node_modules/.next + .venv; asks for interactive confirmation
# Afterwards: make setup && cd frontend && npm ci
```

**Caution**: `config/portfolio.yaml` holds the user's real data and is gitignored. Back it up before deleting anything. To return to a saved DB instead of starting over, follow the [restore procedure](../scripts/README.md#db-복원).

---

## Note — Phase 5 QA Scope

This document is for a manual smoke test. The negative tests included in PR CI are:

- `tests/collectors/test_universe_sync.py::TestPhase5NegativeGuardrails` — missing/malformed/empty `universe.yaml` graceful error
- `tests/integration/test_universe_sync_real.py` — real network integration (marker `integration`; runs only through `make test-integration`)

**Out of scope** (candidates for separate PRs):

- Tests for API-key-based collectors (every current path is keyless)
- An automated quarterly live smoke CI job
- Dependency drift detection

---

## 2026-04-29 re-smoke record

Historical result, not a current health check. It looked for coverage regressions after the 17 PRs (#479-#502) merged since the 2026-04-15 baseline. The run used the existing working repository, not a fresh clone.

| Check | Result |
|---|---|
| Negative tests (`TestPhase5NegativeGuardrails`) | 3/3 passed; the error messages name the recovery command |
| `make validate-universe-cache` (DB only) | 5/5 passed: prices 99%, fundamentals 99%, analyst_ratings 97%, insider_trades 97%, superinvestors 97% |
| `make validate-universe` (with network fetch) | 7/7 passed: the five above, plus us_sp500 100% and kr_kospi200 99% |
| `make universe-sync-us` (dry run) | 0 additions, 40 removal candidates, all kept because removal requires `--allow-removal` |
| `make universe-sync-kr` (dry run) | 2 additions, 5 removal candidates kept |
| Production scheduler log | No critical failures. The ARK CSV download returned 404. A `strategy_memory` retention warning came from a policy that named a missing column; #1786 removed that policy |

Repeat the checks quarterly or when dependencies change.

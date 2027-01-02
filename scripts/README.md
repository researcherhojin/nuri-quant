# scripts/ — Operational + dev tooling index

nuri-quant 의 shell · Python 스크립트 색인. 스크립트는 카테고리별 하위 디렉터리에 둔다 (#557).

첫 설치와 로컬 실행은 [새 클론 설정 가이드](../docs/ko/FRESH_CLONE_SETUP.md)에 있다.
어떤 검사가 병합 조건인지 확인하려면 [기여 가이드](../CONTRIBUTING.md#checks)를 참고한다.

## 구조

```
scripts/
├── _common.sh           # shared bash helper (sourced by other .sh)
├── README.md            # this file
│
├── verify/              # check + lint + drift verification
├── deploy/              # deploy + sync + autopull receiver
├── db/                  # DB migration + maintenance + backup
├── ops/                 # operational + health + import + run
├── analysis/            # one-off analysis (comparison)
├── dev/                 # dev tooling (setup, ci_local, codex review)
├── doc/                 # doc count sync + portfolio/universe validation
├── ci/                  # CI helpers (test duration merge, patch coverage, cache cleanup, catch-up)
├── episodes/            # historical experiments (e3_*/e4_*/pr_f_*)
├── launchd/             # macOS plist + LaunchAgent/LaunchDaemon install
├── hooks/               # Git hooks and Antigravity PreToolUse guard
└── _archive/            # retired scripts, not maintained
```

## verify/ — pre-commit + CI checks

| Script | Purpose | Use |
|---|---|---|
| `verify_all.sh` | tests + backend API/logic/backtest + frontend build + import integrity (lint is a separate gate) | `make verify-all` |
| `verify.py` | full functional verification (analysis run + `data/reports/` save) | `make verify-fast` (`--skip-backtest`) / `make verify` (full) |
| `verify_doc_counts.sh` | doc count drift check (CI-enforced) | `make verify-doc-counts` |
| `check_drift.py` | uncommitted working-tree changes vs committed files | `.venv/bin/python scripts/verify/check_drift.py` (pre-push gate Section 1) |
| `check_atomic.sh` | commit atomicity (1 logical change/commit) | `bash scripts/verify/check_atomic.sh` |
| `check_privacy_leak.py` | block personal financial data + personal-identifier shapes | pre-push hook + PreToolUse hook + CI `Privacy Leak Scan` |
| `check_universe_coverage.py` | universe.yaml coverage validate | `.venv/bin/python scripts/verify/check_universe_coverage.py` |
| `check_lock_major_bump.py` | `uv.lock` · `frontend/package-lock.json` major-version boundary check | CI `uv.lock Major Boundary` · `package-lock.json Major Boundary` + `dependabot-auto-merge.yml` |
| `check_orphan_imports.py` | first-party import 가 실제 모듈을 가리키는지 검사 | `verify_all.sh` 내부 |
| `check_pyright_diff.py` | push 가 추가·변경한 줄의 pyright 오류만 검사 | `pre_push_check.sh` Section 2e |
| `pre_push_check.sh` | pre-push gate (drift + lint + shellcheck + doc counts + spellcheck + pyright + test + privacy) | git pre-push hook (`--skip-tests`) / 수동 전체 실행 |
| `gate_check.py` | pre-stage gate validation (Makefile 단계 실행 전 호출) | `make regime` / `make recommend` 내부 |

### 13F

#### 공개 공시 수집과 저장

`scripts.ops.refresh_13f`는 명시한 기존 DB의 버크셔 검증 표에 쓴다. 자동 등록은 없다.
기존 일요일 수집과 독립적이며 `superinvestors`, 판단·포트폴리오 입력은 변경하지 않는다.
최초 반영 전에는 아래 오프라인 검증과 복원 연습을 마치고 별도 승인을 받는다.

1. 데이터 담당자가 원문의 CUSIP·증권 종류와 과거 이관 시 확정한 티커를 대조한다.
   저장소 밖의 접근 제한 폴더에 CUSIP을 키, 티커를 값으로 하는 JSON 객체를 버전별로 보관한다.
   저장소 관리자가 검토·승인한 파일의 SHA-256은 파일과 별도로 고정한다. 런타임에 자동 산출하지 않는다.
2. 마이그레이션 82가 적용된 격리 DB에서 이관분과 같은 매핑으로 먼저 실행한다.
   기존 지문과 행이 일치하고 반복 실행 결과가 `unchanged`인지 확인한다.
   `TARGET`은 소유자 본인의 일반 파일을 가리키는 심볼릭 링크 없는 절대 경로다.
3. 승인된 대상에서 다음 명령을 한 번 실행한다. 표준 출력을 접근 제한된 JSON Lines 기록으로 보존한다.

```sh
python -m scripts.ops.refresh_13f --db "$TARGET" --mapping "$MAPPING" --mapping-sha256 "$MAPPING_PIN"
```

[SEC 접근 지침](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)에 따라
기존 `EDGAR_IDENTITY`를 쓰고 요청마다 0.5초 대기한다. 같은 매핑 파일을 사용하는 실행은
[파일 잠금](https://docs.python.org/3/library/fcntl.html#fcntl.flock)으로 다운로드를 직렬화한다.
별도 예약 승인 후에도 다른 SEC 작업과 시각을 분리하고 전체 요청을 초당 10회 이하로 유지한다.
수집 전후의 13F 목록, 전체 원문 크기·접수 시각, 아래 검증을 모두 통과해야 저장한다.
임시 원문은 실행이 끝나면 남지 않는다.

- `updated`와 `unchanged`는 종료 코드 0이다. `added`는 트랜잭션에서 추가한 접수번호 수다.
- `failed`는 종료 코드 1과 실패 단계를 남긴다. `cusip_review`가 있으면 담당자가 검토하고
  새 매핑과 지문 승인을 받은 뒤 다시 실행한다. 기존 지문 충돌을 강제로 덮어쓰지 않는다.
- 예약은 별도 승인 후 같은 명령과 매핑을 독립 작업으로 등록한다. 실패나 기록 누락 시
  이 작업만 중단하고 아래 원복 절차를 따른다.

#### 오프라인 검증

`python -m scripts.verify.rehearse_13f "$ARCHIVE" --manifest-sha256 "$PIN"`은
버크셔 공개 공시만 새 임시 SQLite에서 검증한다. 네트워크, 기존 DB, 백업, 예약 작업을 사용하지 않는다.
실패 시 단계만 출력한다. 입력은 소유자만 접근할 수 있는 실제 경로에 둔다.

- `submissions.json`은 [SEC 기관별 제출 목록](https://data.sec.gov/submissions/CIK0001067983.json) 원본이다.
  2023년 1분기부터의 이력이 `recent` 범위를 벗어나면 중단한다.
- `<accession>.txt`에는 각 13F-HR과 13F-HR/A의 전체 제출 원문 바이트를 그대로 둔다.
  [SEC 공시 예시](https://www.sec.gov/Archives/edgar/data/1067983/000119312526463399/0001193125-26-463399-index.htm)의
  Complete submission text file에 해당한다.
- `manifest.json`은 `cik`(`0001067983`), `investor`(`Warren Buffett`), `value_unit`(`USD`),
  `submissions_sha256`, `filings`(접수번호 → 원문 SHA-256), `mapping`(CUSIP → 검토한 티커)을 담는다.
  `PIN`은 별도로 확인한 매니페스트의 SHA-256이다. 지문만으로 자료의 최신성이나 티커의 정확성을 보장할 수 없다.

[SEC FAQ 36·58](https://www.sec.gov/rules-regulations/staff-guidance/frequently-asked-questions-about-form-13f)에 따라
X0202의 달러 금액과 주식 수량(SH)만 처리한다. 접수 시각 순으로 개정을 검증하고 같은 접수일의 모든 분기를
함께 반영한다. `full_archive=True`는 명시한 DB에서 쓰기 잠금을 잡고 기존 접수번호 누락을 거부하며
커밋 전에 원문 지문·행·비중을 다시 대조한다. 마지막에 같은 입력을 반복한다.

#### 원복

누락, 충돌, 대조 실패 시 새 작업을 중단한다.
실패한 트랜잭션은 원복된다. 이미 커밋했다면 새 쓰기를 멈추고 해당 기관의 검증 표 세 개를
같은 시점의 검증본과 호환 코드로 함께 복원한다. 한 트랜잭션에서 해당 CIK의 비중과 원문 행,
보고서 순으로 되돌릴 행을 비운 뒤 보고서, 원문 행, 비중 순으로 이전 행을 넣는다.
`verify_filings`로 이전 원문과 모두 일치하는지 확인한 뒤 커밋한다. 기존 수집과 판단 경로는 계속 유지한다.

## deploy/ — deploy + sync between machines

![개발 환경, GitHub CI, Mac mini 자동 배포 흐름](../.github/assets/deployment.svg)

자동 배포는 같은 커밋의 main CI 성공을 확인한 뒤 변경된 영역을 반영한다. [배포 프로세스](../docs/ko/ARCHITECTURE.md#프로세스와-배포)

| Script | Purpose | Use |
|---|---|---|
| `deploy_remote.sh` | generic SSH push (rsync) | `make deploy` |
| `deploy_to_mini.sh` | MBP → Mac mini 1-command (7 steps) | `make deploy-mini` |
| `ssh_dev2.sh` | 원격 ssh helper (IPv4 강제 + `.local` 해석 실패 시 fallback) | `deploy_to_mini.sh` · Makefile 내부 |
| `thesis_remote.sh` | Discord `/thesis` → MBP `make thesis-progress` → 로컬 Strata B 팔. 최신 replica DB와 허용 목록 JSONL 진행 이벤트 사용 | `make thesis-remote ticker=X` (봇) |
| `verify_head_sync.sh` | 로컬 · 원격 git HEAD 일치 판정 | `deploy_to_mini.sh` 내부 |
| `autopull_receiver.sh` | Mac mini receiver (5min cron, NOT push) | launchd `com.nuri-quant.autopull` |
| `build_frontend.sh` | frontend rebuild when code is newer than `.next` — backup/rollback + dashboard bounce; shared by autopull and deploy_to_mini (#1462) | `bash scripts/deploy/build_frontend.sh` |
| `pre_deploy_check.sh` | safety check before deploy | `make pre-deploy` |
| `sync_dev.sh` | low-level rsync state (push/pull) | `bash scripts/deploy/sync_dev.sh push` |
| `dev_sync.sh` | session start/end wrapper (uses sync_dev.sh) | `make sync-{start,end,status}` |
| `state_replicator.sh` | DR replica state sync | `bash scripts/deploy/state_replicator.sh {primary,replica,verify}` |

## db/ — DB migration + maintenance

| Script | Purpose | Use |
|---|---|---|
| `migrate.py` | schema migration runner | `make migrate` (`--quiet`, `collect` · `quick-scan` · `full-scan` 이 먼저 부른다, #1828) · `make setup` 내부 |
| `maintenance.py` | WAL checkpoint + VACUUM; deletes no rows (the tables it once pruned are append-only, #1786) | apscheduler weekly (Sun 03:00) |
| `backup.sh` | SQLite online backup → `data/backups/` (`integrity_check` + `.sha256`, 30일 보관) | `make backup` · 스케줄러 `backup` job (매일 00:00) |
| `restore.sh` | 검증한 백업으로 DB 복원 ([절차](#db-복원), #2294) | `bash scripts/db/restore.sh [백업 파일명]` |
| `pull_backup.sh` | 서버 최신 백업 1벌을 개발 머신으로 복사 + sha256 대조 | `bash scripts/db/pull_backup.sh` |

### DB 복원

1. 대상 DB를 쓰는 서비스를 모두 중지한다. DB가 사용 중이거나 잠겨 있으면 스크립트가 복원을 거부한다.
2. `bash scripts/db/restore.sh [백업 파일명]` 을 실행한다. 파일명을 생략하면 저장소의 `data/backups/` 에서 가장 최근 `portfolio_*.db` 를 쓴다. 대상은 `NURI_DB_PATH`(상대 경로는 저장소 루트 기준)이고 기본값은 `data/portfolio.db` 다.
3. 출력에서 `✅ 복원 완료` 메시지를 확인하고 서비스를 다시 시작한다. 그 앞의 출력은 복원 전 대상 DB의 상태에 따라 다르다.
   - 정상 DB를 교체한 경우: `현재 DB 백업:` 뒤에 사전 백업 파일명(`data/backups/` 안의 `pre_restore_*.db`)이 나온다.
   - 손상된 DB를 교체한 경우: `격리 보관 경로:` 뒤에 DB 옆 `.restore_corrupt_*` 디렉터리 경로(기본 위치면 `data/.restore_corrupt_*`)가 나온다. 사전 백업은 만들지 않는다.
   - 대상 DB가 없던 경우: 사전 백업 파일명이나 격리 경로 없이 복원 완료 메시지가 나온다.

| 상황 | 동작 |
|---|---|
| 백업 검증 | `.sha256` 이 다르거나 `integrity_check` 에 실패하면 중단한다. `.sha256` 파일이 없으면 경고하고 해시 대조만 건너뛴다 |
| 대상 DB가 정상 | WAL 모드를 해제하고 현재 DB를 `data/backups/pre_restore_YYYYMMDD_HHMMSS_*.db` 로 저장한 뒤 SQLite backup API로 덮어쓴다 |
| 대상 DB가 손상 | DB와 사이드카(`-wal`·`-shm`·`-journal`)를 DB 옆 `.restore_corrupt_YYYYMMDD_HHMMSS_*/` 로 옮긴 뒤 복원한다 |
| DB는 없고 사이드카만 있음 | 복원을 거부한다. 사이드카를 보존하고 상태를 먼저 점검한다 |

백업 이후 Discord가 이미 받은 알림이 다시 대기열에 오를 수 있다. 디스패처를 재시작하기 전 확인할 내용은 [발송 이력](../docs/ko/ARCHITECTURE.md#시스템-흐름)에 있다.

## ops/ — operational + health

| Script | Purpose | Use |
|---|---|---|
| `health_check.sh` | schema version + table existence | Discord `/health` on-demand (cron 미설치 — #939) |
| `import_portfolio.py` | YAML → DB portfolio import | `make setup` 내부 (`$(PYTHON) scripts/ops/import_portfolio.py`) |
| `notify_scan_result.py` | Discord scan result publish | `make full-scan` 마지막 단계 |
| `ports.sh` | check + kill running services | `bash scripts/ops/ports.sh [kill]` |
| `run_phase2_chain.py` | #529 Phase 2 4-actor chain end-to-end | `make phase2-chain ticker=X` |
| `discord_embed_smoke.py` | Discord embed format smoke test | dev only |
| `gen_cspell_tickers.py` | `.cspell/tickers.txt` 생성 (universe.yaml 기반) | `make cspell-tickers` |
| `gen_kr_names.py` | `config/kr_ticker_names.json` KR 종목명 캐시 생성 | `make kr-names` |
| `reconcile_toss.py` | 브로커 보유 내역 → portfolio diff. 국내 종목은 시장을 조회해 KOSPI `.KS`, KOSDAQ `.KQ` 로 붙인다. 시장을 확정하지 못하면 dry-run은 diff를 보류하고 `--apply` 는 종료 코드 2로 거부한다 (#2298) | `make reconcile-toss` (dry-run) · 반영은 `python scripts/ops/reconcile_toss.py --apply` |
| `reap_orphan_runs.py` | 완료 보고 없이 남은 `agent_run_ledger` 행 정리 (기본 dry-run) | `python scripts/ops/reap_orphan_runs.py [--apply]` |
| `backfill_regime_labels.py` | `recommendations.regime` 진단용 라벨 백필 | `python scripts/ops/backfill_regime_labels.py [--dry-run]` |
| `backfill_decision_regime.py` | `decisions.regime` 백필 (`agent_verdicts` 에서 복사) | `python scripts/ops/backfill_decision_regime.py [--dry-run]` |
| `machine_alive.sh` | 머신 생존 신호 (스케줄러 heartbeat 와 별개) | launchd `system/com.nuri-quant.machine-alive.plist` |

## analysis/ — one-off analysis

| Script | Purpose |
|---|---|
| `compare_buy_candidates.py` | candidate diff between snapshots |
| `placeholder_vote_impact.py` | 자리표시자 verdict 를 가중 투표에서 뺐을 때의 판정 변화 (읽기 전용) |
| `stage1_classifier_plausibility.py` | Stage 1 classifier plausibility check |

## dev/ — developer tooling

| Script | Purpose | Use |
|---|---|---|
| `setup.sh` | TA-Lib, venv + deps, data dirs, `.env` template (DB init is a separate `make setup` step) | `make setup` |
| `start.sh` | API + Dashboard start | `make start` |
| `demo.sh` | demo workflow run | `bash scripts/dev/demo.sh` |
| `ci_local.sh` | local CI parity (6.4s smoke / full) | `bash scripts/dev/ci_local.sh [--lint\|--quick]` |
| `codex_review.sh` | Codex CLI 리뷰 실행 + 프롬프트·응답을 `data/llm_consults/codex-only/PR<pr>-round<round>-<timestamp>.md` 에 보관. 프롬프트 초안은 같은 디렉터리의 `prompts/`, 제한 시간은 `CODEX_TIMEOUT`(기본 300초) (#2280) | `bash scripts/dev/codex_review.sh <pr> <round> ["prompt"]` (프롬프트를 생략하면 stdin) |
| `install_hooks.sh` | git hooks install | `make setup-hooks` |
| `seed_e2e_db.py` | e2e 용 합성 seed DB 생성 | CI `Frontend E2E` (`--db` 필수) |
| `llm_consult.py` | codex + local-LLM dual-archive consult (public/synthetic prompts only; private context requires `--local-only`, which refuses a non-loopback URL) | `make llm-consult slug=X prompt=path` |
| `agent_loop.py` | agent loop orchestrator skeleton (#577/#578, file-based transcript) | dev only |
| `llm_ab_eval.py` | 로컬 모델 A/B — 동결 프롬프트 50개, 결정론적 채점 (LLM judge 없음) | `python scripts/dev/llm_ab_eval.py --model-a X --model-b Y` |
| `llm_ab_stats.py` | A/B 판정 — Clopper-Pearson exact CI + McNemar exact (stdlib only) | `llm_ab_eval.py` 가 import |
| `llm_ab_rescore.py` | 저장된 출력 재채점 (모델 호출 없음) — 채점기 수정의 영향 확인용 | `python scripts/dev/llm_ab_rescore.py --show-failures` |

## doc/ — documentation maintenance

| Script | Purpose | Use |
|---|---|---|
| `sync_doc_counts.sh` | sync doc counts (tests/files/tables/etc) | `make sync-doc-counts` |
| `validate_portfolio.py` | portfolio config validation | `make validate-portfolio` |
| `validate_universe.py` | universe.yaml validation | `make validate-universe` |
| `round_test_durations.py` | `.test_durations` 소수 자릿수를 4자리로 고정 | `make sync-test-durations` 내부 |

## ci/ — CI helpers

| Script | Purpose | Use |
|---|---|---|
| `merge_test_durations.py` | CI shard 별 duration 파일 병합 | `make sync-test-durations-from-ci` |
| `patch_coverage_gate.py` | PR 의 patch coverage 를 `codecov.yml` target 으로 판정 (#1766) | CI `Patch Coverage` |
| `main_ci_catchup.sh` | `main` HEAD 에 main CI 런이 없을 때 `workflow_dispatch` 로 보충 실행 (#1812) | `main-ci-catchup.yml` |
| `prune_superseded_main_caches.sh` | `main` 의 세대 교체된 구 캐시 정리 (10GB 한도 관리, #1901) | `cache-cleanup.yml` |
| `sweep_closed_pr_caches.sh` | 닫힌 PR 의 `refs/pull/N/merge` 캐시 일괄 정리 (#1812) | `cache-cleanup.yml` |

## episodes/ — historical experiments (archived)

PR · 이슈 단위로 한 번 실행한 backfill / counterfactual / amplifier replay 스크립트. 이력 보존용이며 새 작업은 추가하지 않는다.

| Script | Origin |
|---|---|
| `e3_3_backfill.py` | E3 Phase 3 backfill |
| `e3_3b_stage2_counterfactual.py` | E3 Stage 2 counterfactual analysis |
| `e3_amplifier_paired_replay.py` | E3 amplifier paired replay |
| `e3_amplifier_stage0_audit.py` | E3 amplifier Stage 0 precondition |
| `e4_0a_api_smoke.py` | E4 Phase 0a API smoke test |
| `pr_f_atr_validation.py` | PR F ATR rule validation |

## launchd/ — macOS launch agents (cron)

`launchd/*.plist` 는 사용자 도메인 LaunchAgent, `launchd/system/*.plist` 는 시스템 도메인 LaunchDaemon 이다.

| Plist | Schedule | Action |
|---|---|---|
| `com.nuri-quant.autopull.plist` | 5min | Mac mini autopull receiver |
| `com.nuri-quant.scheduler.plist` | continuous | apscheduler daemon |
| `com.nuri-quant.api.plist` | continuous (KeepAlive) | FastAPI :8001 (#838) |
| `com.nuri-quant.dashboard.plist` | continuous (KeepAlive) | Next.js dashboard :3000 (#838) |
| `com.nuri-quant.discord-bot.plist` | continuous | Discord bot daemon |
| `com.nuri-quant.health-check.plist` | hourly | health_check.sh — prod 미설치 (#939: 고유 검사는 SRE detector 로 이식) |
| `com.nuri-quant.heartbeat-watchdog.plist` | 15min | scheduler heartbeat watchdog + 자동 재시작 (#778/#779) |
| `com.nuri-quant.state-replicator.plist` | hourly | state_replicator.sh — 7일 넘은 `snapshot_*.db` 정리 포함 (#1576) |
| `com.nuri-quant.sre-scan.plist` | hourly | SREIncidentAgent.scan |
| `system/com.nuri-quant.machine-alive.plist` | 10min | machine_alive.sh (부팅 직후 로드, 로그인 무관 — #1443) |

Install (LaunchAgent): `bash scripts/launchd/install_crons.sh [--only X] [--exclude Y] [--dry]`

Install (LaunchDaemon): `sudo bash scripts/launchd/install_daemons.sh`

Uninstall: `bash scripts/launchd/uninstall_crons.sh [--only X]`

## hooks/ — Git과 Antigravity 훅

| Hook | Action |
|---|---|
| `pre-commit` | 스테이지된 `.py` 에 `ruff check --fix` + `ruff format`, `frontend/` 의 JS/TS 에 `eslint --fix` 후 재스테이징. 비차단 |
| `pre-push` | `scripts/verify/pre_push_check.sh --skip-tests` 실행. 실패 시 push 차단 |
| `agy_pre_tool_guard.py` | Antigravity의 `PreToolUse` 훅. 일부 파괴적 Git 명령과 보호 파일 열람·편집을 차단하고, 편집 내용의 코드·개인정보 규칙을 검사. `edit_file` 은 `Replacement` 와 `Edits` 의 모든 항목을 합쳐 검사하고, 형식이 잘못된 `Edits` 는 차단한다 (#2302). `.agents/hooks.json` 의 명령은 저장소 루트·`python3`·스크립트를 못 찾거나 가드가 실패·무출력이면 exit 0 + deny 를 출력한다 (Antigravity 워크스페이스 훅은 non-zero exit 에서 fail open). timeout(10초)은 여전히 fail open |

Git 훅은 `make setup-hooks`로 설치한다.

## 추가 가이드

- 하위 디렉터리의 Python 스크립트는 저장소 루트를 `Path(__file__).resolve().parents[2]` 로 구한다. `parents[1]` 은 `scripts/` 를 가리킨다 (#2290 · #2292)
- `_common.sh` 는 root 유지 (모든 sub-dir 의 .sh 가 `source ../_common.sh` 로 참조)
- 신규 script 추가 시: 카테고리 결정 → 해당 sub-dir 에 추가 → 본 README table 갱신
- 일회성 실험은 `episodes/` (다른 PR 후 reuse 안 할 것)
- 파일명 컨벤션: snake_case, verb_noun (예: `migrate.py`, `verify_all.sh`)
- shell scripts: 첫 줄 `#!/usr/bin/env bash`, `set -euo pipefail`

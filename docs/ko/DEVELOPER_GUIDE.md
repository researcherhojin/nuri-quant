# Developer Experience Guide

*English (official) edition: [../DEVELOPER_GUIDE.md](../DEVELOPER_GUIDE.md)*

이 저장소에서 시간을 가장 많이 잃게 한 실패 패턴과, push 전에 그 패턴을 잡는 검사를 정리한다. 게이트의 정의는 [CONTRIBUTING: Checks](../../CONTRIBUTING.md#checks)에, 모든 script 의 목록은 [스크립트 색인](../../scripts/README.md)에 있다.

## 매 push 전

```bash
bash scripts/verify/pre_push_check.sh --skip-tests
make spellcheck
```

변경의 영향을 받는 테스트도 실행한다. pre-push hook 이 첫 명령을 다시 실행하며, `--skip-tests` 없이 실행하면 전체 테스트가 더해진다. 철자 검사는 Git 인덱스를 읽으므로 새 파일을 먼저 stage 한다.

## 실패 패턴과 검사

| 패턴 | 검사 | 할 일 |
|---|---|---|
| **Drift**: 커밋하지 않은 파일 덕분에 로컬 검사는 통과하지만 CI 는 커밋된 버전을 실행한다 | 세션을 시작할 때 `.venv/bin/python scripts/verify/check_drift.py` (`--strict` 는 exit 1) | PR 범위 밖 파일을 커밋하거나 치운다. 미커밋 파일이 5개를 넘으면 경고한다 |
| **낡은 lint 설정** | `ruff check` 와, 미커밋 `pyproject.toml` 을 감지하는 drift 검사 | 설정을 그 설정이 필요한 코드와 함께 커밋한다 |
| **테스트 격리**: 단독으로는 통과하고 병렬 실행이나 Linux 에서만 실패한다 | `bash scripts/dev/ci_local.sh` (`-n auto` 전체 suite) | 테스트에 전용 fixture 와 `db_path` 를 준다. [ARCHITECTURE: 테스트](ARCHITECTURE.md#테스트) 참조 |
| **원자적이지 않은 커밋**: commit 2 가 고쳐야 commit 1 이 통과해 bisect 가 깨진다 | `bash scripts/verify/check_atomic.sh` (기본 범위 `origin/main..HEAD`, pre-push 게이트에는 없음) | 커밋마다 단독으로 통과하도록 순서를 바꾸거나 합친다 |
| **CI 로 디버깅**: push, 대기, 실패, 수정을 반복한다 | `bash scripts/dev/ci_local.sh` | 다시 push 하기 전에 로컬에서 실패를 재현한다 |
| **스코프 팽창**: "fix X" 가 "fix X + refactor Y" 로 커진다 | [pull request template](../../.github/pull_request_template.md) | issue 하나에 PR 하나, 커밋 최대 3개. 새 발견은 새 issue 로 옮긴다 |

`ci_local.sh --lint` 는 `ruff` 만, `ci_local.sh --quick` 은 테스트 수집과 핵심 테스트 파일 2개만 실행한다.

## Git hook

```bash
make setup-hooks     # `make setup` 에 포함: pre-commit + pre-push 심볼릭 링크
```

`scripts/hooks/*` 를 `.git/hooks/` 에 링크하므로 `git pull` 이 hook 도 갱신한다. `.git/hooks/pre-push` 를 손으로 만들지 않는다. 수동 hook 은 새 clone 에 따라오지 않는다(#1070). `git push --no-verify` 는 hook 을 우회하지만 CI 는 자체 검사를 그대로 실행한다.

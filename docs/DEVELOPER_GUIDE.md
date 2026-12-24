# Developer Experience Guide

*Korean edition: [ko/DEVELOPER_GUIDE.md](ko/DEVELOPER_GUIDE.md)*

This guide maps the failure patterns that have cost the most time in this repository to the check that catches each one before a push. The gates themselves are defined in [CONTRIBUTING: Checks](../CONTRIBUTING.md#checks), and every script is listed in the [scripts index](../scripts/README.md).

## Before every push

```bash
bash scripts/verify/pre_push_check.sh --skip-tests
make spellcheck
```

Also run the tests affected by the change. The pre-push hook runs the first command again, and running the script without `--skip-tests` adds the full test suite. Stage new files first, because the spelling check reads the Git index.

## Failure patterns and checks

| Pattern | Check | What to do |
|---|---|---|
| **Drift**: uncommitted files make local checks pass while CI runs the committed version | `.venv/bin/python scripts/verify/check_drift.py` at the start of a session (`--strict` exits 1) | Commit or set aside files outside the PR; the report warns above 5 uncommitted files |
| **Stale lint configuration** | `ruff check` and the drift check, which detects an uncommitted `pyproject.toml` | Commit the configuration with the code that needs it |
| **Test isolation**: a test passes alone and fails in parallel, or on Linux only | `bash scripts/dev/ci_local.sh` (full suite with `-n auto`) | Give the test its own fixtures and `db_path`; see [ARCHITECTURE: Testing](ARCHITECTURE.md#testing) |
| **Non-atomic commits**: commit 1 fails until commit 2 repairs it, which breaks bisect | `bash scripts/verify/check_atomic.sh` (default range `origin/main..HEAD`; not part of the pre-push gate) | Reorder or squash so that each commit passes alone |
| **Debugging through CI**: push, wait, fail, fix | `bash scripts/dev/ci_local.sh` | Reproduce the failure locally before pushing again |
| **Scope creep**: "fix X" becomes "fix X + refactor Y" | The [pull request template](../.github/pull_request_template.md) | One issue, one PR, at most 3 commits; new findings go to a new issue |

`ci_local.sh --lint` runs only `ruff`, and `ci_local.sh --quick` runs test collection plus two core test files.

## Git hooks

```bash
make setup-hooks     # included in `make setup`: pre-commit + pre-push symlinks
```

This links `scripts/hooks/*` into `.git/hooks/`, so `git pull` also updates the hooks. Do not create `.git/hooks/pre-push` by hand: a manual hook does not carry over to a new clone (#1070). `git push --no-verify` bypasses the hooks; CI still runs its own checks.

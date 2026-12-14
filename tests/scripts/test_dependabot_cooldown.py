"""Dependabot `cooldown` 이 설정된 생태계 전부에 걸려 있는지 잠근다 (#2191).

cooldown 이 없으면 공개 직후의 서드파티 새 버전이 제안 → patch/minor 자동 병합 →
mini autopull 로 사람 검토 없이 운영 머신에서 실행될 수 있다. 새 생태계를 추가하면서
cooldown 을 빠뜨리면 이 테스트가 FAIL 한다.

스키마 근거: GitHub 문서 `dependabot-options-reference#cooldown` — 일수는 1~90,
`semver-*-days` 는 SemVer 를 지원하는 패키지 매니저(uv, npm 등)에만 있고
GitHub Actions 는 `default-days` 만 지원한다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPENDABOT_CONFIG = REPO_ROOT / ".github" / "dependabot.yml"

DEFAULT_DAYS = 7
SEMVER_MAJOR_DAYS = 30
# 문서상 semver-*-days 를 지원하지 않는 생태계 (default-days 만).
DEFAULT_DAYS_ONLY = {"github-actions"}
ALLOWED_KEYS = {
    "default-days",
    "semver-major-days",
    "semver-minor-days",
    "semver-patch-days",
    "include",
    "exclude",
}


def _updates() -> list[dict]:
    return yaml.safe_load(DEPENDABOT_CONFIG.read_text())["updates"]


def test_config_has_entries():
    """카나리아 — updates 가 비면 아래 parametrize 가 공허하게 통과한다."""
    assert {u["package-ecosystem"] for u in _updates()} >= {"uv", "npm", "github-actions"}


@pytest.mark.parametrize("entry", _updates(), ids=lambda u: u["package-ecosystem"])
def test_every_ecosystem_has_cooldown(entry):
    cooldown = entry.get("cooldown")
    assert isinstance(cooldown, dict), f"{entry['package-ecosystem']}: cooldown 없음"
    assert set(cooldown) <= ALLOWED_KEYS, f"알 수 없는 키: {set(cooldown) - ALLOWED_KEYS}"
    assert cooldown["default-days"] == DEFAULT_DAYS
    for key, days in cooldown.items():
        if key.endswith("-days"):
            assert isinstance(days, int) and 1 <= days <= 90, f"{key}={days} (1~90 밖)"


@pytest.mark.parametrize("entry", _updates(), ids=lambda u: u["package-ecosystem"])
def test_semver_major_cooldown_where_supported(entry):
    cooldown = entry["cooldown"]
    semver_keys = {k for k in cooldown if k.startswith("semver-")}
    if entry["package-ecosystem"] in DEFAULT_DAYS_ONLY:
        assert not semver_keys, f"{entry['package-ecosystem']} 는 semver-*-days 미지원"
    else:
        assert cooldown.get("semver-major-days") == SEMVER_MAJOR_DAYS

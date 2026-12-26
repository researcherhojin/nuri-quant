#!/usr/bin/env bash
# pytest 수집 결과를 전체, fast, slow, integration 순으로 반환한다.
live_tests_be() {
    [ -x .venv/bin/python ] || { echo ""; return; }
    PYTEST_ADDOPTS='' "$PYTHON" - <<'PY'
import contextlib
import io
import pytest

class Counts:
    deselected = False

    def pytest_deselected(self, items):
        if items:
            self.deselected = True

    def pytest_collection_finish(self, session):
        self.total = len(session.items)
        self.integration = sum(bool(item.get_closest_marker("integration")) for item in session.items)
        self.slow = sum(bool(item.get_closest_marker("slow")) and not item.get_closest_marker("integration")
                        for item in session.items)

counts = Counts()
with contextlib.redirect_stdout(io.StringIO()) as output:
    status = pytest.main(["tests/", "--collect-only", "-q", "-m", ""], plugins=[counts])
if status:
    output.seek(0)
    raise SystemExit(output.read())
if counts.deselected or not counts.total:
    raise SystemExit("Incomplete pytest collection")
print(counts.total, f"{counts.total - counts.slow - counts.integration:,}", counts.slow, counts.integration)
PY
}

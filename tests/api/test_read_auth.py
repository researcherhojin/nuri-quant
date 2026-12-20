"""읽기 라우트 인증 (#2192).

API_AUTH_ENABLED=true 이면 /api 전 라우터와 /docs · /redoc · /openapi.json 이 Bearer 를
요구하고, false (기본) 이면 동작이 그대로여야 한다. 인증 밖에 두는 것은 health 와
token 발급뿐이다.
"""

import pytest
from fastapi.routing import APIRoute

from nuri.api.auth import require_auth

# 대표 읽기 라우트 — 보유 내역 · 매매 기록 · 리스크
READ_PATHS = ["/api/portfolio", "/api/portfolio/export", "/api/trades", "/api/risk"]
DOC_PATHS = ["/docs", "/redoc", "/openapi.json"]
# 인증 없이 열려 있어야 하는 /api 라우트 (헬스체크 · 로그인)
PUBLIC_API_PATHS = {"/api/health", "/api/auth/token"}


def _depends_on_require_auth(dependant) -> bool:
    """dependant 트리 어딘가에 require_auth 가 있는지 재귀로 확인."""
    if dependant.call is require_auth:
        return True
    return any(_depends_on_require_auth(d) for d in dependant.dependencies)


@pytest.fixture()
def auth_on(monkeypatch):
    monkeypatch.setattr("nuri.api.auth._AUTH_ENABLED", True)
    monkeypatch.setattr("nuri.api.auth._API_KEY", "test-api-key")


class TestReadRoutesRequireAuth:
    @pytest.mark.parametrize("path", READ_PATHS + DOC_PATHS)
    def test_auth_on_without_token_is_401(self, client, auth_on, path):
        assert client.get(path).status_code == 401

    @pytest.mark.parametrize("path", READ_PATHS + DOC_PATHS)
    def test_auth_on_with_invalid_token_is_401(self, client, auth_on, path):
        assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401

    @pytest.mark.parametrize("path", READ_PATHS + DOC_PATHS)
    def test_auth_on_with_api_key_is_served(self, client, auth_on, path):
        assert client.get(path, headers={"Authorization": "Bearer test-api-key"}).status_code == 200

    @pytest.mark.parametrize("path", READ_PATHS + DOC_PATHS)
    def test_auth_off_is_unchanged(self, client, monkeypatch, path):
        # 운영 기본값 (API_AUTH_ENABLED=false) — 토큰 없이 그대로 응답해야 대시보드가 깨지지 않는다
        monkeypatch.setattr("nuri.api.auth._AUTH_ENABLED", False)
        assert client.get(path).status_code == 200

    def test_public_paths_stay_open_with_auth_on(self, client, auth_on):
        assert client.get("/api/health").status_code == 200
        # token 발급은 인증 없이 도달해야 한다 (비밀번호 미설정 → 503, 401 아님)
        assert client.post("/api/auth/token", json={"password": "x"}).status_code != 401

    def test_openapi_schema_lists_api_routes_when_authorized(self, client, auth_on):
        resp = client.get("/openapi.json", headers={"Authorization": "Bearer test-api-key"})
        assert "/api/portfolio" in resp.json()["paths"]


class TestWriteAndStreamWithAuthOn:
    """대시보드가 쓰는 쓰기 · SSE 도 같은 Bearer 로 동작해야 한다 (보안 점검 H-1).

    Next 서버가 로그인 쿠키가 유효한 /api 요청에 API 키를 붙인다 (frontend/src/proxy.ts).
    """

    TRADE = {"ticker": "AAA", "action": "BUY", "executed_at": "2026-12-01", "entry_price": 10.0, "shares": 1}

    @pytest.fixture()
    def finite_stream(self, monkeypatch):
        # 실제 생성기는 30초 주기로 끝없이 돈다 — 이벤트 하나로 끝나는 생성기로 바꾼다
        async def one_event():
            yield 'data: {"regime": "test"}\n\n'

        monkeypatch.setattr("nuri.api.routes.stream._event_generator", one_event)

    def test_write_without_token_is_401(self, client, auth_on):
        assert client.post("/api/trades", json=self.TRADE).status_code == 401

    def test_write_with_api_key_is_served(self, client, auth_on):
        resp = client.post("/api/trades", json=self.TRADE, headers={"Authorization": "Bearer test-api-key"})
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_stream_without_token_is_401(self, client, auth_on, finite_stream):
        assert client.get("/api/stream").status_code == 401

    def test_stream_with_api_key_is_served(self, client, auth_on, finite_stream):
        resp = client.get("/api/stream", headers={"Authorization": "Bearer test-api-key"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert "regime" in resp.text


class TestEveryApiRouteIsCovered:
    """새 라우터를 require_auth 없이 붙이면 FAIL. allowlist 의 낡은 항목도 FAIL (양방향)."""

    def _api_routes(self):
        from nuri.api.main import app

        return [r for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api")]

    def test_every_api_route_except_allowlist_depends_on_require_auth(self):
        uncovered = {
            r.path
            for r in self._api_routes()
            if r.path not in PUBLIC_API_PATHS and not _depends_on_require_auth(r.dependant)
        }
        assert uncovered == set()

    def test_allowlist_entries_exist_and_are_actually_public(self):
        by_path = {r.path: r for r in self._api_routes()}
        assert PUBLIC_API_PATHS <= set(by_path)
        assert not any(_depends_on_require_auth(by_path[p].dependant) for p in PUBLIC_API_PATHS)

    def test_doc_routes_depend_on_require_auth(self):
        from nuri.api.main import app

        docs = {r.path: r for r in app.routes if isinstance(r, APIRoute) and r.path in DOC_PATHS}
        assert set(docs) == set(DOC_PATHS)
        assert all(_depends_on_require_auth(r.dependant) for r in docs.values())

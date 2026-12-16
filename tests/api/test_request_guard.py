"""API 전역 요청 가드 — Host 허용 목록 + 상태 변경 요청의 출처 검증."""

import os
import re
import subprocess
import sys

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from nuri.api.request_guard import RequestGuardMiddleware

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
DASHBOARD_ORIGINS = ["http://localhost:3000", "http://127.0.0.1:3000"]
FOREIGN = "https://foreign.example"


def _write_routes() -> list[tuple[str, str]]:
    """실제 app 에 붙은 상태 변경 라우트 전부 (method, 더미로 채운 path)."""
    from nuri.api.main import app

    found = {
        (method, re.sub(r"\{[^}]+\}", "1", context.path or ""))
        for context in iter_route_contexts(app.routes)
        if isinstance(context.original_route, APIRoute)
        for method in (context.methods or set()) - SAFE_METHODS
    }
    return sorted(found)


@pytest.fixture()
def snapshot_calls(client, monkeypatch):
    """POST /api/memory/snapshot 핸들러가 실제로 실행됐는지 센다."""
    import nuri.trading.engine.memory as memory

    calls: list[int] = []
    monkeypatch.setattr(memory, "save_snapshot", lambda *a, **k: calls.append(1))
    return calls


class TestWholeApp:
    """실제 app 에 걸려 있는지 — 미들웨어 등록을 지우면 여기서 실패한다."""

    def test_write_routes_are_discovered(self):
        assert ("POST", "/api/memory/snapshot") in _write_routes()
        assert ("POST", "/api/auth/token") in _write_routes()
        assert ("POST", "/api/portfolio/import") in _write_routes()

    def test_every_write_route_rejects_a_foreign_origin(self, client):
        statuses = {
            (method, path): client.request(method, path, headers={"Origin": FOREIGN}).status_code
            for method, path in _write_routes()
        }
        assert set(statuses.values()) == {403}, statuses

    def test_unknown_path_is_covered_too(self, client):
        assert client.post("/api/not-a-route", headers={"Origin": FOREIGN}).status_code == 403

    def test_foreign_origin_does_not_reach_the_handler(self, client, snapshot_calls):
        assert client.post("/api/memory/snapshot", headers={"Origin": FOREIGN}).status_code == 403
        assert snapshot_calls == []

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Origin": "http://localhost:3000"},
            {"Origin": "http://mybox.local:3000", "X-Forwarded-Host": "mybox.local:3000"},
        ],
        ids=["no-origin-script", "cors-origin", "proxied-dashboard"],
    )
    def test_legitimate_writes_reach_the_handler(self, client, snapshot_calls, headers):
        assert client.post("/api/memory/snapshot", headers=headers).status_code == 200
        assert snapshot_calls == [1]

    @pytest.mark.parametrize("path", ["/api/health", "/api/portfolio", "/openapi.json", "/docs", "/"])
    def test_unlisted_host_is_rejected_on_reads(self, client, path):
        resp = client.get(path, headers={"Host": "foreign.example:8001"}, follow_redirects=False)
        assert resp.status_code == 400
        assert "foreign.example" not in resp.text

    def test_rejections_carry_security_headers(self, client):
        resp = client.post("/api/memory/snapshot", headers={"Origin": FOREIGN})
        assert resp.headers["X-Content-Type-Options"] == "nosniff"

    def test_page_script_cannot_add_a_forwarded_host(self, client):
        """X-Forwarded-Host 를 믿는 근거 — 외부 페이지가 붙이려면 preflight 가 필요하고 거부된다.

        CORS 허용 출처여도 allow_headers 에 없으므로 거부된다. 넣으면 이 가정이 깨진다.
        """
        for origin in (FOREIGN, "http://localhost:3000"):
            resp = client.options(
                "/api/memory/snapshot",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "x-forwarded-host",
                },
            )
            assert resp.status_code == 400

    def test_default_host_list_does_not_include_the_test_client(self):
        """`testserver` 는 tests/conftest.py 가 env 로만 허용한다."""
        assert _client(base_url="http://testserver").get("/read").status_code == 400

    @pytest.mark.parametrize("env", ["NURI_API_ALLOWED_HOSTS", "NURI_API_HOST"])
    def test_env_hosts_reach_the_guard(self, env):
        """main.py 가 두 env 를 실제로 읽는지 — 새 프로세스에서 확인한다 (모듈은 import 때 한 번만 읽는다)."""
        code = (
            "from fastapi.testclient import TestClient; from nuri.api.main import app; "
            "c = TestClient(app); "
            "print([c.get('/api/health', headers={'Host': h}).status_code "
            "for h in ('mybox.example:8001', 'other.example:8001')])"
        )
        base = {k: v for k, v in os.environ.items() if k not in ("NURI_API_ALLOWED_HOSTS", "NURI_API_HOST")}
        out = subprocess.run(
            [sys.executable, "-c", code],
            env={**base, env: "mybox.example"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert out.stdout.strip() == "[200, 400]"


def _client(base_url: str = "http://localhost:8001", hosts=(), origins=DASHBOARD_ORIGINS) -> TestClient:
    """가드만 걸린 최소 앱 — 허용 목록을 테스트마다 바꿀 수 있다."""
    mini = FastAPI()
    mini.add_middleware(RequestGuardMiddleware, allowed_hosts=hosts, allowed_origins=origins)

    @mini.get("/read")
    @mini.post("/write")
    def _handler():
        return {"ok": True}

    @mini.websocket("/ws")
    async def _ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.close()

    return TestClient(mini, base_url=base_url)


class TestHost:
    @pytest.mark.parametrize(
        "host",
        [
            "localhost",
            "localhost:8001",
            "LOCALHOST:8001",
            "localhost.:8001",
            "127.0.0.1:8001",
            "[::1]",
            "[::1]:8001",
            "[0:0:0:0:0:0:0:1]:8001",
            "192.0.2.10:8001",  # NURI_API_HOST=0.0.0.0 으로 열고 IP 로 접속
            "mybox.example",
            "MyBox.Example:8001",
        ],
    )
    def test_allowed(self, host):
        assert _client(hosts=["mybox.example:8001"]).get("/read", headers={"Host": host}).status_code == 200

    @pytest.mark.parametrize(
        "host",
        [
            "",
            "foreign.example",
            "localhost.foreign.example",
            "notlocalhost",
            "localhost-foreign.example",
            "127.0.0.1.foreign.example",
            "127.0.0.1.foreign.example:8001",
            "sub.mybox.example",
            "mybox.example.foreign.example",
            "xmybox.example",
            "foreign.example@localhost",
            "localhost@foreign.example",
            "localhost:8001@foreign.example",
            "localhost/foreign.example",
            "localhost foreign.example",
            "localhost, foreign.example",
            "localhost:port",
            "::1",
            "[::1",
            "[::g]:8001",
            "[:::::]:8001",
        ],
    )
    def test_rejected(self, host):
        assert _client(hosts=["mybox.example"]).get("/read", headers={"Host": host}).status_code == 400

    def test_duplicate_host_headers_are_rejected(self):
        headers = [("Host", "localhost"), ("Host", "foreign.example")]
        assert _client().get("/read", headers=headers).status_code == 400

    def test_forwarded_host_does_not_replace_the_host_check(self):
        headers = {"Host": "foreign.example", "X-Forwarded-Host": "localhost"}
        assert _client().get("/read", headers=headers).status_code == 400

    def test_invalid_setting_is_ignored_with_a_warning(self, caplog):
        client = _client(hosts=["*", "http://foreign.example"])
        assert client.get("/read").status_code == 200
        assert client.get("/read", headers={"Host": "foreign.example"}).status_code == 400
        assert "무시" in caplog.text


class TestOrigin:
    def _post(self, headers, **kwargs) -> int:
        return _client(**kwargs).post("/write", headers=headers).status_code

    @pytest.mark.parametrize(
        ("origin", "forwarded_host"),
        [
            # next build + next start 를 거쳐 API 가 실제로 받은 조합 (API 의 Host 는 늘 localhost)
            ("http://localhost:3000", "localhost:3000"),
            ("http://[::1]:3000", "[::1]:3000"),
            ("http://192.0.2.10:3000", "192.0.2.10:3000"),
            ("http://mybox:3000", "mybox:3000"),
            ("http://mybox.local:3000", "mybox.local:3000"),
            ("http://mybox.tail0000.ts.net:3000", "mybox.tail0000.ts.net:3000"),
            # 표기 차이
            ("http://MyBox.local:3000", "mybox.LOCAL:3000"),
            ("http://[0:0::1]:3000", "[::1]:3000"),
            ("http://mybox.local", "mybox.local:80"),
            ("https://mybox.tail0000.ts.net", "mybox.tail0000.ts.net"),
            ("https://mybox.tail0000.ts.net:443", "mybox.tail0000.ts.net"),
        ],
    )
    def test_dashboard_through_the_proxy(self, origin, forwarded_host):
        assert self._post({"Origin": origin, "X-Forwarded-Host": forwarded_host}) == 200

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Sec-Fetch-Site": "none"},
            {"Sec-Fetch-Site": "same-origin"},
            {"Origin": "http://localhost:8001"},  # /docs 의 Try it out
            {"Origin": "http://127.0.0.1:3000", "Sec-Fetch-Site": "cross-site"},  # CORS_ORIGINS
            {"Origin": "HTTP://LocalHost:3000"},
        ],
    )
    def test_direct_calls(self, headers):
        assert self._post(headers) == 200

    @pytest.mark.parametrize(
        "origin",
        [
            "",
            "null",
            FOREIGN,
            "http://localhost",
            "http://localhost:3001",
            "http://localhost:80010",
            "https://localhost:3000",
            "http://localhost:3000.foreign.example",
            "http://localhost.foreign.example:3000",
            "http://notlocalhost:3000",
            "http://localhost.:3000",
            "http://localhost:3000@foreign.example",
            "http://localhost:3000/",
            "http://[::1]:3000",
            "localhost:3000",
            "file://",
            "ftp://localhost:8001",
        ],
    )
    def test_foreign_origin_direct(self, origin):
        assert self._post({"Origin": origin}) == 403

    @pytest.mark.parametrize(
        "origin",
        [
            "null",
            FOREIGN,
            "http://mybox.local",
            "http://mybox.local:8001",
            "http://localhost:8001",  # API 자신의 주소여도 대시보드 주소와 다르면 외부 출처다
            "http://mybox.local.foreign.example:3000",
            "http://xmybox.local:3000",
        ],
    )
    def test_foreign_origin_through_the_proxy(self, origin):
        assert self._post({"Origin": origin, "X-Forwarded-Host": "mybox.local:3000"}) == 403

    @pytest.mark.parametrize(
        "forged",
        [
            {"X-Forwarded-Proto": "https"},
            {"X-Forwarded-For": "127.0.0.1"},
            {"X-Forwarded-Port": "443"},
            {"X-Forwarded-Server": "foreign.example"},
            {"X-Original-Host": "foreign.example"},
            {"Forwarded": "host=foreign.example;proto=https"},
            {"X-Forwarded-Host": ""},
            {"X-Forwarded-Host": "localhost:3000, foreign.example"},
            {"X-Forwarded-Host": "foreign.example, localhost:3000"},
            {"Referer": "http://localhost:3000/"},
            {"Sec-Fetch-Site": "same-origin"},
        ],
    )
    def test_other_headers_cannot_vouch_for_a_foreign_origin(self, forged):
        assert self._post({"Origin": FOREIGN, **forged}) == 403

    def test_repeated_headers_are_rejected(self):
        same = ("X-Forwarded-Host", "foreign.example")
        client = _client()
        for headers in (
            [("Origin", FOREIGN), same, ("X-Forwarded-Host", "localhost:3000")],
            [("Origin", "http://localhost:3000"), ("Origin", FOREIGN)],
        ):
            assert client.post("/write", headers=headers).status_code == 403

    @pytest.mark.parametrize("site", ["cross-site", "same-site"])
    def test_fetch_metadata_rejects_even_without_an_origin(self, site):
        assert self._post({"Sec-Fetch-Site": site}) == 403

    def test_fetch_metadata_rejects_a_scheme_change_on_the_same_name(self):
        headers = {"Origin": "http://mybox.local", "X-Forwarded-Host": "mybox.local", "Sec-Fetch-Site": "cross-site"}
        assert self._post(headers) == 403

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "PURGE"])
    def test_every_state_changing_method(self, method):
        assert _client().request(method, "/write", headers={"Origin": FOREIGN}).status_code == 403

    def test_reads_are_left_to_cors(self):
        assert _client().get("/read", headers={"Origin": FOREIGN}).status_code == 200

    def test_cors_wildcard_keeps_its_meaning(self):
        assert self._post({"Origin": FOREIGN}, origins=["*"]) == 200

    def test_empty_cors_list_still_allows_the_dashboard(self):
        assert self._post({"Origin": "http://mybox:3000", "X-Forwarded-Host": "mybox:3000"}, origins=[]) == 200
        assert self._post({"Origin": "http://localhost:3000"}, origins=[]) == 403

    def test_websocket_handshake_is_checked(self):
        client = _client()
        with client.websocket_connect("ws://localhost:8001/ws", headers={"Origin": "http://localhost:3000"}):
            pass
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("ws://localhost:8001/ws", headers={"Origin": FOREIGN}):
                pass

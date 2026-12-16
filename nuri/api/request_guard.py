"""요청 가드 — Host 허용 목록 + 상태 변경 요청의 출처 검증.

`API_AUTH_ENABLED` 와 무관하게 앱 전체에 걸린다. 라우트 의존성이 아니라 미들웨어라
새 라우트가 빠질 수 없다.

- **Host** (모든 요청): loopback 이름 · IP 주소 · `NURI_API_ALLOWED_HOSTS` · `NURI_API_HOST`
  만 받는다. 그 밖의 이름은 400. IP 주소를 받는 이유: 막으려는 것은 DNS 이름을 다른 주소로
  돌리는 요청이고, IP 로 직접 연 페이지에는 그 문제가 없다.
- **출처** (GET/HEAD/OPTIONS 외): `Origin` 이 `CORS_ORIGINS` 에 있거나 요청을 받은 주소와
  같아야 한다. 아니면 403. `Origin` 이 없으면 브라우저가 아닌 호출(curl · 스크립트)로 보고 통과.

"요청을 받은 주소" 는 `X-Forwarded-Host` 가 있으면 그 값이다. Next.js rewrite 는 `Host` 를
API 주소로 바꾸고, 브라우저가 연 대시보드 주소를 `X-Forwarded-Host` 에 **덮어쓴다** — 그래서
대시보드 주소를 설정에 적지 않아도 된다. 웹 페이지가 API 에 직접 이 헤더를 붙이려면
preflight 가 필요하고 `allow_headers` 에 없어 거부된다. `X-Forwarded-Proto` · `-For` ·
`-Port` 는 클라이언트 값이 그대로 넘어오거나 실제 포트와 달라 판정에 쓰지 않는다.
"""

import ipaddress
import logging
import re
from collections.abc import Iterable
from typing import NamedTuple, Optional

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
# userinfo(`@`) · 경로 · 공백 · 쉼표(값 여러 개)가 섞인 값은 여기서 걸러진다
_AUTHORITY = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::([0-9]{1,5}))?")


class Authority(NamedTuple):
    host: str
    port: Optional[int]


class Origin(NamedTuple):
    scheme: str
    host: str
    port: Optional[int]


def parse_authority(value: str) -> Optional[Authority]:
    """`host[:port]` 를 정규화한다 (소문자 · IPv6 축약). 형식이 아니면 None."""
    match = _AUTHORITY.fullmatch(value.lower())
    if match is None:
        return None
    host, port = match.groups()
    if host.startswith("["):
        try:
            host = str(ipaddress.IPv6Address(host[1:-1]))
        except ValueError:
            return None
    return Authority(host, int(port) if port else None)


def parse_origin(value: str) -> Optional[Origin]:
    """`scheme://host[:port]` 를 정규화한다. `null` 을 포함해 형식이 아니면 None."""
    scheme, separator, rest = value.partition("://")
    authority = parse_authority(rest)
    if not separator or authority is None:
        return None
    scheme = scheme.lower()
    return Origin(scheme, authority.host, authority.port or _DEFAULT_PORTS.get(scheme))


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class RequestGuardMiddleware:
    """허용하지 않은 Host 와 외부 출처의 상태 변경 요청을 라우팅 전에 거부한다."""

    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str], allowed_origins: Iterable[str]) -> None:
        self.app = app
        self.allowed_hosts = {"localhost"}
        for value in allowed_hosts:
            authority = parse_authority(value)
            if authority is None:
                logger.warning("API 허용 호스트 설정에 호스트 이름이 아닌 값이 있어 무시합니다.")
            else:
                self.allowed_hosts.add(authority.host.removesuffix("."))
        origins = list(allowed_origins)
        # CORS_ORIGINS=* 는 "모든 출처 허용" 이라는 기존 의미를 유지한다
        self.allow_any_origin = "*" in origins
        self.allowed_origins = {parsed for o in origins if (parsed := parse_origin(o)) is not None}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = Headers(scope=scope)
            rejection = None
            if not self.host_allowed(headers):
                rejection = JSONResponse({"detail": "허용되지 않은 Host"}, status_code=400)
            # WebSocket 은 method 가 없다 — CORS 가 막아 주지 않으므로 상태 변경 요청처럼 검사한다
            elif scope.get("method") not in _SAFE_METHODS and not self.origin_allowed(headers):
                rejection = JSONResponse({"detail": "허용되지 않은 요청 출처"}, status_code=403)
            if rejection is not None:
                await rejection(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def host_allowed(self, headers: Headers) -> bool:
        values = headers.getlist("host")
        authority = parse_authority(values[0]) if len(values) == 1 else None
        if authority is None:
            return False
        # 끝점은 같은 DNS 이름이라 여기서만 뗀다 — 브라우저는 다른 출처로 보므로 출처 비교에서는 떼지 않는다
        host = authority.host.removesuffix(".")
        return host in self.allowed_hosts or _is_ip(host)

    def origin_allowed(self, headers: Headers) -> bool:
        if self.allow_any_origin:
            return True
        values = headers.getlist("origin")
        # Sec-Fetch-Site 는 거부에만 쓴다 — 브라우저는 http LAN 주소로는 이 헤더를 보내지 않는다
        browser_says_foreign = headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")
        if not values:
            return not browser_says_foreign
        origin = parse_origin(values[0]) if len(values) == 1 else None
        if origin is None:
            return False
        if origin in self.allowed_origins:
            return True
        if browser_says_foreign or origin.scheme not in _DEFAULT_PORTS:
            return False
        received = headers.getlist("x-forwarded-host") or headers.getlist("host")
        target = parse_authority(received[0]) if len(received) == 1 else None
        if target is None:
            return False
        # 프록시는 scheme 을 믿을 만하게 알려 주지 않는다 — 이름과 포트만 비교한다 (포트가 없으면 출처의 기본 포트)
        return (origin.host, origin.port) == (target.host, target.port or _DEFAULT_PORTS[origin.scheme])

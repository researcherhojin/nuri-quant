"""
Nuri-Quant FastAPI — Phase A~E 분석 결과를 JSON API로 제공.

사용법:
    python -m nuri.api.main
    uvicorn nuri.api.main:app --reload --port 8000

보안:
    API_AUTH_ENABLED=true → JWT/API 키 인증 활성화 (/api 전 라우터 + /docs·/redoc·/openapi.json)
    NURI_API_HOST=0.0.0.0 → __main__ 실행 시 LAN 노출 (기본 127.0.0.1)
    NURI_API_ALLOWED_HOSTS=name,... → localhost·IP 주소 외에 API 를 부를 수 있는 호스트 이름
    API_KEY=xxx → 간단한 API 키 인증
    API_SECRET_KEY=xxx → JWT 서명 키
"""

import logging
import os

from dotenv import load_dotenv

load_dotenv()  # .env → os.environ (CORS_ORIGINS 등)

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

from nuri.api.auth import require_auth
from nuri.api.request_guard import RequestGuardMiddleware
from nuri.api.routes import (
    actions,
    agents,
    alpha,
    dashboard,
    decisions,
    engine,
    evidence,
    external,
    learning_memory,
    pipeline,
    pipeline_refresh,
    portfolio,
    rebalance,
    regime,
    research,
    signals,
    stream,
    swing,
    targets,
    ticker,
    ticker_research,
    trades,
)
from nuri.core.log_hygiene import quiet_http_client_loggers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("nuri.api")
# yfinance 404/401 에러 로그 억제 (ETF/KS 종목에서 대량 발생)
logging.getLogger("yfinance").setLevel(logging.CRITICAL)
# httpx 요청 줄의 전체 URL(웹훅 토큰 경로 포함)을 INFO 로그에서 뺀다 (#2190)
quiet_http_client_loggers()

# ─── 보안 경고 ───
if not os.getenv("API_SECRET_KEY"):
    logger.warning("API_SECRET_KEY 미설정 — 재시작 시 JWT 무효화됩니다. .env에 설정하세요.")

# ─── Rate Limiter ───
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["60/minute"],  # 전역 기본: 읽기 60/min
)

app = FastAPI(
    title="Nuri-Quant API",
    description="Open-source quant investment platform API",
    version="0.1.0",
    # 기본 docs/openapi 는 인증 없이 열린다 — 끄고 아래에서 require_auth 를 건 라우트로 다시 연다
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]
app.add_middleware(SlowAPIMiddleware)

# ─── CORS 강화 ───
# 프로덕션: CORS_ORIGINS 환경변수로 허용 도메인 지정
_cors_origins_str = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000")
_cors_origins = [o.strip() for o in _cors_origins_str.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    # PUT 포함 필수 — portfolio/trades 수정 엔드포인트가 PUT. 목록은 3/27 작성,
    # PUT 엔드포인트는 #60 (3/31) 추가되며 미갱신 → cross-origin preflight 400.
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
    allow_credentials=True,
)

# ─── 요청 가드 (Host · 출처) ───
# CORS 보다 바깥, 보안 헤더보다 안쪽 — 모든 라우트와 404 를 덮고, 거부 응답에도 보안 헤더가 붙는다.
_api_hosts_str = f"{os.getenv('NURI_API_ALLOWED_HOSTS', '')},{os.getenv('NURI_API_HOST', '')}"

app.add_middleware(
    RequestGuardMiddleware,
    allowed_hosts=[h.strip() for h in _api_hosts_str.split(",") if h.strip()],
    allowed_origins=_cors_origins,
)


# ─── 보안 헤더 미들웨어 ───
@app.middleware("http")
async def security_headers(request: Request, call_next):
    """보안 응답 헤더 추가.

    X-Frame-Options: SAMEORIGIN — /evidence 페이지 (Next.js :3000) 가 Plotly
    HTML evidence 를 `/api/evidence/{chart_id}` iframe 으로 embed. Next.js proxy
    가 same-origin 으로 serve 하므로 SAMEORIGIN 정책이 허용. DENY 로 두면 chart
    iframe 이 blocked (2026-04-20 Playwright audit 에서 5 violations 검출).
    Cross-origin clickjacking 은 여전히 차단 — frontend/next.config.ts CSP
    `frame-ancestors 'self'` 와 일관.
    """
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


# ─── 라우터 등록 ───
# 읽기 라우트도 인증 대상 — 라우터 단위로 require_auth 를 건다. API_AUTH_ENABLED=false
# (기본) 이면 require_auth 가 그대로 통과하므로 동작은 바뀌지 않는다. 쓰기 라우트의
# require_write_auth 는 그대로 두며 이중으로 걸려도 결과는 같다.
# 인증 밖에 두는 것은 app 에 직접 붙은 /api/health · /api/auth/token · / 뿐이다.
_ROUTERS = (
    actions,
    portfolio,
    regime,
    signals,
    rebalance,
    engine,
    pipeline,
    pipeline_refresh,
    agents,
    swing,
    ticker,
    ticker_research,
    dashboard,
    stream,
    evidence,
    external,
    targets,
    trades,
    decisions,
    alpha,
    research,
    learning_memory,
)
for _module in _ROUTERS:
    app.include_router(_module.router, prefix="/api", dependencies=[Depends(require_auth)])


# ─── API 문서 (require_auth) ───
@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(require_auth)])
def openapi_schema() -> JSONResponse:
    return JSONResponse(app.openapi())


@app.get("/docs", include_in_schema=False, dependencies=[Depends(require_auth)])
def swagger_docs() -> HTMLResponse:
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - Swagger UI")


@app.get("/redoc", include_in_schema=False, dependencies=[Depends(require_auth)])
def redoc_docs() -> HTMLResponse:
    return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")


# ─── 인증 엔드포인트 ───
@app.post("/api/auth/token")
@limiter.limit("5/15minutes")
async def login(request: Request):
    """JWT 토큰 발급. Body: {"password": "xxx"}."""
    from nuri.api.auth import _constant_time_compare, create_token, verify_password

    dashboard_pw = os.getenv("DASHBOARD_PASSWORD", "")
    if not dashboard_pw:
        return JSONResponse({"error": "DASHBOARD_PASSWORD 미설정"}, status_code=503)

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "잘못된 요청 형식"}, status_code=400)

    if not isinstance(body, dict):
        return JSONResponse({"error": "잘못된 요청 형식"}, status_code=400)

    password = body.get("password")
    if not isinstance(password, str):
        return JSONResponse({"error": "잘못된 요청 형식"}, status_code=400)

    # bcrypt 해시면 해시 검증만 허용 (평문 == 해시 우회 금지), 평문이면 상수시간 비교
    if dashboard_pw.startswith("$2"):
        try:
            valid = verify_password(password, dashboard_pw)
        except ValueError:
            valid = False
    else:
        valid = _constant_time_compare(password, dashboard_pw)

    if valid:
        token = create_token(subject="dashboard")
        return {"access_token": token, "token_type": "bearer"}

    return JSONResponse({"error": "인증 실패"}, status_code=401)


@app.get("/")
def root():
    """API root → redirect to docs."""
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/docs")


@app.get("/api/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import os

    import uvicorn

    port = int(os.getenv("API_PORT", "8001"))
    # 기본은 loopback — LAN 노출은 NURI_API_HOST=0.0.0.0 으로 명시적으로 켠다
    host = os.getenv("NURI_API_HOST", "127.0.0.1")
    uvicorn.run("nuri.api.main:app", host=host, port=port, reload=True)

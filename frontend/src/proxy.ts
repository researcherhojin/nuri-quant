import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import { verifyAuthToken } from "@/lib/auth-token";
import { backendAuthHeaders } from "@/lib/backend-auth";

/**
 * Dashboard 인증 proxy (Next 16 에서 `middleware` 파일 규칙이 `proxy` 로 바뀌었다, #1806).
 * proxy 는 항상 Node.js runtime 에서 돈다 — runtime 설정은 넣으면 빌드가 실패한다.
 * DASHBOARD_PASSWORD 설정 시 활성화. 미설정이면 개발 모드에서는 공개, production 에서는 전부 503 (fail-closed).
 * 쿠키의 서명과 발급 후 7일 경과 여부를 매 요청 검사한다 (`@/lib/auth-token`).
 * 쿠키가 유효한 /api/* 요청에는 백엔드 API 키 Bearer 를 붙여 rewrite 로 넘긴다
 * (`@/lib/backend-auth`). 요청 헤더로만 넘기므로 브라우저 응답에는 나가지 않는다.
 */
export async function proxy(request: NextRequest) {
  const password = process.env.DASHBOARD_PASSWORD;

  // 비밀번호 미설정 → production 은 모든 경로 차단 (설정 누락으로 대시보드가 공개되지 않게), 개발 모드는 통과
  if (!password) {
    if (process.env.NODE_ENV === "production") {
      return NextResponse.json({ error: "DASHBOARD_PASSWORD not configured" }, { status: 503 });
    }

    return NextResponse.next();
  }

  // 로그인 페이지 + auth API는 통과
  const { pathname } = request.nextUrl;

  if (pathname === "/login" || pathname === "/api/auth") {
    return NextResponse.next();
  }

  // 서명이 맞고 만료되지 않은 쿠키만 통과
  const authCookie = request.cookies.get("nuri-auth")?.value;

  if (authCookie && await verifyAuthToken(authCookie, password)) {
    // rewrite 는 대소문자를 구분하지 않는다 (/API/... 도 백엔드로 간다)
    return pathname.toLowerCase().startsWith("/api/") ? withBackendAuth(request) : NextResponse.next();
  }

  // 미인증 → API는 401 JSON, 페이지 라우트는 로그인 페이지로 리다이렉트
  if (pathname.startsWith("/api/")) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  return NextResponse.redirect(new URL("/login", request.url));
}

/** 브라우저가 보낸 Authorization 은 덮어쓴다. 키가 없으면 요청을 그대로 넘긴다. */
function withBackendAuth(request: NextRequest) {
  const { Authorization: authorization } = backendAuthHeaders();

  if (!authorization) return NextResponse.next();

  const headers = new Headers(request.headers);

  headers.set("authorization", authorization);

  return NextResponse.next({ request: { headers } });
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};

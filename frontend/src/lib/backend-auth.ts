/**
 * 백엔드 API 키 Bearer 헤더 — Next 서버 측 전용.
 *
 * 백엔드가 API_AUTH_ENABLED=true 이면 /api 라우트와 문서가 Bearer 를 요구한다
 * (nuri/api/auth.py). 브라우저는 키를 모르고, Next 서버가 대신 붙인다:
 *   - 브라우저 → /api/* rewrite: proxy.ts 가 로그인 쿠키를 확인한 요청에만 붙인다.
 *   - Server Component → API_BASE 직접 호출: fetchAPI 등이 붙인다. 그 페이지 요청은
 *     이미 proxy.ts 의 쿠키 검사를 통과했다.
 *
 * 키는 frontend/.env.local 의 API_KEY (NEXT_PUBLIC_ 접두사 없음 — 클라이언트 번들에
 * 인라인되지 않는다). DASHBOARD_PASSWORD 가 없으면 대시보드 로그인이 꺼져 누구나
 * 페이지를 열 수 있으므로 키를 붙이지 않는다.
 * Test: src/__tests__/lib/backend-auth.test.ts
 */
export type BackendAuthHeaders = { Authorization: string } | Record<string, never>;

export function backendAuthHeaders(): BackendAuthHeaders {
  const key = process.env.API_KEY;

  if (!key || !process.env.DASHBOARD_PASSWORD) return {};

  return { Authorization: `Bearer ${key}` };
}

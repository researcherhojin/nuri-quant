import { describe, it, expect, vi, beforeEach } from "vitest";

interface CookieEntry {
  value: string;
  httpOnly?: boolean;
  secure?: boolean;
  sameSite?: string;
  path?: string;
  maxAge?: number;
  [key: string]: unknown;
}

interface MockCookies {
  _store: Record<string, CookieEntry>;
  set(name: string, value: string, opts: Record<string, unknown>): void;
}

interface MockResponse {
  body: unknown;
  status: number;
  cookies: MockCookies;
}

// next/server 모킹 — NextResponse.json 만 사용. default 도 노출해
// 현재 vitest 의 mock 해석 동작에 견고하게 대응한다.
vi.mock("next/server", () => {
  const NextResponse = {
    json: (body: unknown, init?: { status?: number }): MockResponse => ({
      body,
      status: init?.status || 200,
      cookies: {
        _store: {},
        set(name: string, value: string, opts: Record<string, unknown>) {
          this._store[name] = { value, ...opts };
        },
      },
    }),
  };

  return { __esModule: true, NextResponse, default: { NextResponse } };
});

describe("POST /api/auth — branch coverage", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  // password 필드 자체가 없는 요청 → isString(body.password) false → 400.
  it("returns 400 when password field is absent", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "correct");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({}), // password 누락
    });

    const resp = await POST(req);
    expect(resp.status).toBe(400);
    expect(resp.body).toEqual({ error: "Invalid request body" });
  });

  // 잘못된 JSON → catch 브랜치 → 400.
  it("returns 400 on invalid JSON", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "correct");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: "not-json",
    });

    const resp = await POST(req);
    expect(resp.status).toBe(400);
    expect(resp.body).toEqual({ error: "Invalid request body" });
  });

  // 배열 등 non-object JSON → isPlainObject(body) false → 400.
  it("returns 400 when body is not a plain object", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "correct");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify(["not", "object"]),
    });

    const resp = await POST(req);
    expect(resp.status).toBe(400);
    expect(resp.body).toEqual({ error: "Invalid request body" });
  });

  // expected 미설정 → 첫 guard (line 8) truthy-arm.
  it("returns 401 when DASHBOARD_PASSWORD is unset", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password: "anything" }),
    });

    const resp = await POST(req);
    expect(resp.status).toBe(401);
    expect(resp.body).toEqual({ error: "Auth not configured" });
  });

  // 잘못된 비밀번호 → timingSafeEqual false → line 13 truthy-arm.
  it("returns 401 with a wrong password", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "correct");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password: "wrong" }),
    });

    const resp = await POST(req);
    expect(resp.status).toBe(401);
    expect(resp.body).toEqual({ error: "Invalid password" });
  });

  // Secure 는 NODE_ENV 가 아니라 요청 scheme 으로 정한다 (#2221). production 이어도
  // plain http 요청이면 Secure 를 붙이지 않는다 — 브라우저가 쿠키를 버리기 때문이다.
  async function loginCookie(url: string, headers: Record<string, string> = {}) {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    vi.stubEnv("NODE_ENV", "production");
    const { POST } = await import("@/app/api/auth/route");

    const resp = await POST(
      new Request(url, { method: "POST", headers, body: JSON.stringify({ password: "secret123" }) }),
    );

    expect(resp.status).toBe(200);
    expect(resp.body).toEqual({ ok: true });
    const cookie = (resp.cookies as unknown as MockCookies)._store["nuri-auth"];
    expect(cookie).toBeDefined();
    // 나머지 속성은 scheme 과 무관하게 그대로다.
    expect(cookie.httpOnly).toBe(true);
    expect(cookie.sameSite).toBe("strict");
    expect(cookie.path).toBe("/");
    expect(cookie.maxAge).toBe(60 * 60 * 24 * 7);

    return cookie;
  }

  it("sets a non-secure cookie for a plain http request even in production", async () => {
    expect((await loginCookie("http://localhost:3000/api/auth")).secure).toBe(false);
    expect((await loginCookie("http://192.0.2.10:3000/api/auth")).secure).toBe(false);
  });

  it("sets a secure cookie for an https request", async () => {
    expect((await loginCookie("https://dashboard.example/api/auth")).secure).toBe(true);
  });

  it("sets a secure cookie when a proxy forwards X-Forwarded-Proto: https", async () => {
    const url = "http://localhost:3000/api/auth";

    expect((await loginCookie(url, { "x-forwarded-proto": "https" })).secure).toBe(true);
    expect((await loginCookie(url, { "x-forwarded-proto": "http" })).secure).toBe(false);
  });
});

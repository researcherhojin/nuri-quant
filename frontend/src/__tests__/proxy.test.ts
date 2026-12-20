import { describe, it, expect, vi, beforeEach } from "vitest";
import type { NextRequest } from "next/server";

// Mock next/server
vi.mock("next/server", () => {
  const next = vi.fn(() => ({ type: "next" }));
  const redirect = vi.fn((url: URL) => ({ type: "redirect", url: url.toString() }));

  const json = vi.fn((body: unknown, init?: { status?: number }) => ({
    type: "json",
    body,
    status: init?.status ?? 200,
  }));

  return {
    NextResponse: { next, redirect, json },
  };
});

describe("proxy", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it("passes through when no DASHBOARD_PASSWORD set", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/" },
      cookies: { get: () => undefined },
      url: "http://localhost:3000/",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "next" });
  });

  // #2237 (M-4): production 에서 비밀번호가 빠지면 공개가 아니라 503 으로 막는다
  it.each(["/", "/login", "/api/auth", "/api/portfolio"])(
    "fails closed with 503 on %s in production when DASHBOARD_PASSWORD is unset",
    async (pathname) => {
      vi.stubEnv("NODE_ENV", "production");
      vi.stubEnv("DASHBOARD_PASSWORD", "");
      const { proxy } = await import("@/proxy");

      const request = {
        nextUrl: { pathname },
        cookies: { get: () => undefined },
        url: `http://localhost:3000${pathname}`,
      };

      const result = await proxy(request as unknown as NextRequest);
      expect(result).toEqual({
        type: "json",
        body: { error: "DASHBOARD_PASSWORD not configured" },
        status: 503,
      });
    },
  );

  it("passes through in development when DASHBOARD_PASSWORD is unset", async () => {
    vi.stubEnv("NODE_ENV", "development");
    vi.stubEnv("DASHBOARD_PASSWORD", "");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/" },
      cookies: { get: () => undefined },
      url: "http://localhost:3000/",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "next" });
  });

  it("passes through for /login path", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/login" },
      cookies: { get: () => undefined },
      url: "http://localhost:3000/login",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "next" });
  });

  it("passes through for /api/auth path", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/api/auth" },
      cookies: { get: () => undefined },
      url: "http://localhost:3000/api/auth",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "next" });
  });

  it("redirects to /login when no auth cookie", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/dashboard" },
      cookies: { get: () => undefined },
      url: "http://localhost:3000/dashboard",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result.type).toBe("redirect");
  });

  it("passes through with valid auth cookie", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    // #1136: 앰비언트 환경에 기대지 않는다 — AUTH_SECRET 을 명시 stub 해야
    // 러너 환경에 AUTH_SECRET 이 있어도(래퍼 프로세스 등) 결과가 갈리지 않는다.
    vi.stubEnv("AUTH_SECRET", "test-auth-secret");
    const { proxy } = await import("@/proxy");

    const { createAuthToken } = await import("@/lib/auth-token");
    const validToken = await createAuthToken("secret123");

    const request = {
      nextUrl: { pathname: "/dashboard" },
      cookies: { get: (name: string) => name === "nuri-auth" ? { value: validToken } : undefined },
      url: "http://localhost:3000/dashboard",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "next" });
  });

  it("passes through with valid auth cookie when AUTH_SECRET is empty", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    vi.stubEnv("AUTH_SECRET", "");
    const { proxy } = await import("@/proxy");

    const { createAuthToken } = await import("@/lib/auth-token");
    const validToken = await createAuthToken("secret123");

    const request = {
      nextUrl: { pathname: "/dashboard" },
      cookies: { get: (name: string) => name === "nuri-auth" ? { value: validToken } : undefined },
      url: "http://localhost:3000/dashboard",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "next" });
  });

  it("redirects with wrong auth cookie", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/dashboard" },
      cookies: { get: (name: string) => name === "nuri-auth" ? { value: "wrong-token" } : undefined },
      url: "http://localhost:3000/dashboard",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result.type).toBe("redirect");
  });

  it("returns 401 JSON for unauthenticated /api/ routes instead of redirecting", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/api/portfolio" },
      cookies: { get: () => undefined },
      url: "http://localhost:3000/api/portfolio",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "json", body: { error: "Unauthorized" }, status: 401 });
  });

  it("returns 401 JSON for /api/ routes with wrong auth cookie", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { proxy } = await import("@/proxy");

    const request = {
      nextUrl: { pathname: "/api/health" },
      cookies: { get: (name: string) => name === "nuri-auth" ? { value: "wrong-token" } : undefined },
      url: "http://localhost:3000/api/health",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "json", body: { error: "Unauthorized" }, status: 401 });
  });

  it("passes through /api/ routes with valid auth cookie", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    vi.stubEnv("AUTH_SECRET", "test-auth-secret");
    vi.stubEnv("API_KEY", "");
    const { proxy } = await import("@/proxy");

    const { createAuthToken } = await import("@/lib/auth-token");
    const validToken = await createAuthToken("secret123");

    const request = {
      nextUrl: { pathname: "/api/portfolio" },
      cookies: { get: (name: string) => name === "nuri-auth" ? { value: validToken } : undefined },
      url: "http://localhost:3000/api/portfolio",
    };

    const result = await proxy(request as unknown as NextRequest);
    expect(result).toEqual({ type: "next" });
  });

  // API_AUTH_ENABLED=true 백엔드용 (보안 점검 H-1): 로그인 쿠키가 유효한 /api 요청에만
  // 서버 측에서 API 키 Bearer 를 붙인다. 브라우저 응답 헤더로는 넘기지 않는다.
  describe("backend API key bearer", () => {
    async function proxyWith(pathname: string, cookie: string | undefined, headers: Record<string, string> = {}) {
      const { proxy } = await import("@/proxy");
      const { NextResponse } = await import("next/server");

      vi.mocked(NextResponse.next).mockClear();

      const request = {
        nextUrl: { pathname },
        cookies: { get: (name: string) => name === "nuri-auth" && cookie ? { value: cookie } : undefined },
        headers: new Headers(headers),
        url: `http://localhost:3000${pathname}`,
      };

      const result = await proxy(request as unknown as NextRequest);

      return { result, next: vi.mocked(NextResponse.next) };
    }

    async function validCookie() {
      const { createAuthToken } = await import("@/lib/auth-token");

      return createAuthToken("secret123");
    }

    beforeEach(() => {
      vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
      vi.stubEnv("AUTH_SECRET", "test-auth-secret");
      vi.stubEnv("API_KEY", "backend-key");
    });

    it("forwards Authorization upstream for /api/ with a valid cookie", async () => {
      const { result, next } = await proxyWith("/api/portfolio", await validCookie());

      expect(result).toEqual({ type: "next" });
      const init = next.mock.calls[0]?.[0] as { request: { headers: Headers }; headers?: unknown };
      expect(init.request.headers.get("authorization")).toBe("Bearer backend-key");
      // 응답 헤더 (브라우저로 가는 쪽) 에는 싣지 않는다
      expect(init.headers).toBeUndefined();
    });

    it("overwrites a browser-supplied Authorization and keeps other headers", async () => {
      const { next } = await proxyWith("/api/stream", await validCookie(), {
        authorization: "Bearer from-browser",
        accept: "text/event-stream",
      });

      const init = next.mock.calls[0]?.[0] as { request: { headers: Headers } };
      expect(init.request.headers.get("authorization")).toBe("Bearer backend-key");
      expect(init.request.headers.get("accept")).toBe("text/event-stream");
    });

    it("matches /api/ case-insensitively like the rewrite", async () => {
      const { next } = await proxyWith("/API/portfolio", await validCookie());

      expect(next).toHaveBeenCalledTimes(1);
      const init = next.mock.calls[0]?.[0] as { request: { headers: Headers } };
      expect(init.request.headers.get("authorization")).toBe("Bearer backend-key");
    });

    it("does not attach the key to page routes", async () => {
      const { result, next } = await proxyWith("/signals", await validCookie());

      expect(result).toEqual({ type: "next" });
      expect(next).toHaveBeenCalledTimes(1);
      expect(next.mock.calls[0]).toEqual([]);
    });

    it("does not attach the key without a valid cookie", async () => {
      const { result, next } = await proxyWith("/api/portfolio", "wrong-token");

      expect(result).toEqual({ type: "json", body: { error: "Unauthorized" }, status: 401 });
      expect(next).not.toHaveBeenCalled();
    });

    it("does not attach the key when dashboard login is off", async () => {
      vi.stubEnv("DASHBOARD_PASSWORD", "");
      const { result, next } = await proxyWith("/api/portfolio", undefined);

      expect(result).toEqual({ type: "next" });
      expect(next).toHaveBeenCalledTimes(1);
      expect(next.mock.calls[0]).toEqual([]);
    });

    it("passes the request unchanged when API_KEY is unset", async () => {
      vi.stubEnv("API_KEY", "");
      const { next } = await proxyWith("/api/portfolio", await validCookie());

      expect(next).toHaveBeenCalledTimes(1);
      expect(next.mock.calls[0]).toEqual([]);
    });
  });

  it("exports correct matcher config", async () => {
    const { config } = await import("@/proxy");
    expect(config.matcher).toBeDefined();
    expect(config.matcher.length).toBeGreaterThan(0);
  });
});

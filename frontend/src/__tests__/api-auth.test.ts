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

// Mock next/server
vi.mock("next/server", () => {
  return {
    NextResponse: {
      json: (body: unknown, init?: { status?: number }): MockResponse => {
        const resp: MockResponse = {
          body,
          status: init?.status || 200,
          cookies: {
            _store: {},
            set(name: string, value: string, opts: Record<string, unknown>) {
              this._store[name] = { value, ...opts };
            },
          },
        };

        return resp;
      },
    },
  };
});

describe("POST /api/auth", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
  });

  it("returns 401 when no DASHBOARD_PASSWORD set", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password: "test" }),
    });

    const resp = await POST(req);
    expect(resp.status).toBe(401);
  });

  it("returns 401 with wrong password", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "correct");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password: "wrong" }),
    });

    const resp = await POST(req);
    expect(resp.status).toBe(401);
  });

  it("returns ok and sets cookie with correct password", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password: "secret123" }),
    });

    const resp = await POST(req);
    expect(resp.status).toBe(200);
    expect(resp.body).toEqual({ ok: true });
    // Verify cookie was set — mock stores into _store
    expect((resp.cookies as unknown as MockCookies)._store["nuri-auth"]).toBeDefined();
    expect((resp.cookies as unknown as MockCookies)._store["nuri-auth"].httpOnly).toBe(true);
  });

  it("cookie value is a signed token, not plaintext", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "mypass");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password: "mypass" }),
    });

    const resp = await POST(req);
    const cookie = (resp.cookies as unknown as MockCookies)._store["nuri-auth"];
    expect(cookie.value).not.toContain("mypass");
    expect(cookie.value).toMatch(/^v2\.\d{13}\.[0-9a-f]{64}$/);
  });

  it("returns 400 on malformed JSON body", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: "{bad-json",
    });

    const resp = await POST(req);
    expect(resp.status).toBe(400);
  });

  it("returns 400 when password is not a string", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { POST } = await import("@/app/api/auth/route");

    const req = new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password: 12345 }),
    });

    const resp = await POST(req);
    expect(resp.status).toBe(400);
  });

  // 요청마다 헤더가 달라도 같은 한도를 쓴다 — 헤더를 키로 되돌리면 실패한다.
  it("rate limits after 5 attempts regardless of client-supplied headers", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
    const { POST } = await import("@/app/api/auth/route");

    const attempt = (n: number, password: string) =>
      POST(
        new Request("http://localhost:3000/api/auth", {
          method: "POST",
          headers: {
            "x-forwarded-for": `198.51.100.${n}`,
            "x-real-ip": `203.0.113.${n}`,
            forwarded: `for=192.0.2.${n}`,
            "user-agent": `agent-${n}`,
          },
          body: JSON.stringify({ password }),
        }),
      );

    for (let i = 1; i <= 5; i += 1) {
      expect((await attempt(i, "wrong")).status).toBe(401);
    }

    const blocked = await attempt(6, "secret123");
    expect(blocked.status).toBe(429);
    expect(blocked.body).toEqual({ error: "Too many login attempts" });
  });

  it("allows login again once the window has passed", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });

    try {
      vi.stubEnv("DASHBOARD_PASSWORD", "secret123");
      const { POST } = await import("@/app/api/auth/route");

      const attempt = (password: string) =>
        POST(
          new Request("http://localhost:3000/api/auth", {
            method: "POST",
            body: JSON.stringify({ password }),
          }),
        );

      const start = Date.now();

      for (let i = 0; i < 5; i += 1) {
        expect((await attempt("wrong")).status).toBe(401);
      }

      vi.setSystemTime(start + 15 * 60 * 1000 - 1);
      expect((await attempt("secret123")).status).toBe(429);

      // 막힌 시도는 기록되지 않으므로 창이 늘어나지 않는다.
      vi.setSystemTime(start + 15 * 60 * 1000);
      expect((await attempt("secret123")).status).toBe(200);
    } finally {
      vi.useRealTimers();
    }
  });
});

/**
 * 대시보드 로그인 쿠키 테스트 — 발급(POST /api/auth) → 검사(proxy) 를 실제 Next 요청/응답으로 잇고,
 * timingSafeEqual 의 분기를 따로 확인한다.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { NextRequest } from "next/server";

const DAY_MS = 24 * 60 * 60 * 1000;

const ISSUED_AT = Date.UTC(2026, 0, 1);

async function login(password: string) {
  const { POST } = await import("@/app/api/auth/route");

  const response = await POST(
    new Request("http://localhost:3000/api/auth", {
      method: "POST",
      body: JSON.stringify({ password }),
    }),
  );

  const cookie = response.cookies.get("nuri-auth");

  if (!cookie) throw new Error(`login failed: ${response.status}`);

  return cookie;
}

async function visit(path: string, token: string) {
  const { proxy } = await import("@/proxy");

  return proxy(
    new NextRequest(`http://localhost:3000${path}`, {
      headers: { cookie: `nuri-auth=${token}` },
    }),
  );
}

async function expectSignedIn(token: string) {
  expect((await visit("/decisions", token)).headers.get("x-middleware-next")).toBe("1");
  expect((await visit("/api/portfolio", token)).headers.get("x-middleware-next")).toBe("1");
}

async function expectSignedOut(token: string) {
  const page = await visit("/decisions", token);
  expect(page.status).toBe(307);
  expect(page.headers.get("location")).toBe("http://localhost:3000/login");

  const api = await visit("/api/portfolio", token);
  expect(api.status).toBe(401);
  expect(await api.json()).toEqual({ error: "Unauthorized" });
}

describe("auth-token", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllEnvs();
    vi.useFakeTimers({ toFake: ["Date"], now: ISSUED_AT });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  describe.each([
    ["with AUTH_SECRET", "test-auth-secret"],
    ["without AUTH_SECRET", ""],
  ])("session cookie %s", (_label, secret) => {
    beforeEach(() => {
      vi.stubEnv("DASHBOARD_PASSWORD", "password-1");
      vi.stubEnv("AUTH_SECRET", secret);
    });

    it("is accepted until just before 7 days and refused from then on", async () => {
      const { value, maxAge } = await login("password-1");
      await expectSignedIn(value);

      vi.setSystemTime(ISSUED_AT + 7 * DAY_MS - 1);
      await expectSignedIn(value);

      vi.setSystemTime(ISSUED_AT + 7 * DAY_MS);
      await expectSignedOut(value);

      // 브라우저 수명과 서버 수명이 같다.
      expect(maxAge).toBe((7 * DAY_MS) / 1000);
    });

    it("is refused after the password changes", async () => {
      const { value } = await login("password-1");

      // 환경 변수는 재시작해야 바뀌므로 모듈도 새로 불러온다.
      vi.resetModules();
      vi.stubEnv("DASHBOARD_PASSWORD", "password-2");
      await expectSignedOut(value);

      vi.resetModules();
      vi.stubEnv("DASHBOARD_PASSWORD", "password-1");
      await expectSignedIn(value);
    });

    it("is refused when its issue time is in the future", async () => {
      const { value } = await login("password-1");

      vi.setSystemTime(ISSUED_AT - 1);
      await expectSignedOut(value);
    });

    it("is refused when altered or malformed", async () => {
      const { value } = await login("password-1");
      const [version, issuedAt, signature] = value.split(".");
      const later = String(ISSUED_AT + DAY_MS);

      vi.setSystemTime(ISSUED_AT + 2 * DAY_MS);
      await expectSignedIn(value);

      const refused = [
        "",
        ".",
        "..",
        "%E0%A4%A",
        signature, // 옛 형식: 64자리 hex
        `${version}.${later}.${signature}`,
        `${version}.${issuedAt}.${"0".repeat(64)}`,
        `${version}.${issuedAt}.${signature.slice(1)}`,
        `${version}.${issuedAt}.`,
        `${version}..${signature}`,
        `${version}.NaN.${signature}`,
        `${version}.-${issuedAt}.${signature}`,
        `${version}.0${issuedAt}.${signature}`,
        `${version}.${"9".repeat(400)}.${signature}`,
        `v1.${issuedAt}.${signature}`,
        `${value}.`,
        `${value}0`,
        `${value}${"a".repeat(100_000)}`,
        "a".repeat(100_000),
      ];

      for (const token of refused) {
        await expectSignedOut(token);
      }
    });
  });

  it("differs per login and changes with AUTH_SECRET", async () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "password-1");
    vi.stubEnv("AUTH_SECRET", "test-auth-secret");
    const first = await login("password-1");

    vi.setSystemTime(ISSUED_AT + 1);
    expect((await login("password-1")).value).not.toBe(first.value);

    vi.resetModules();
    vi.stubEnv("AUTH_SECRET", "other-auth-secret");
    await expectSignedOut(first.value);
  });

  describe("isHttpsRequest", () => {
    async function check(url: string, forwardedProto?: string) {
      const { isHttpsRequest } = await import("@/lib/auth-token");
      const headers: Record<string, string> = forwardedProto ? { "x-forwarded-proto": forwardedProto } : {};

      return isHttpsRequest(new Request(url, { headers }));
    }

    it("is false for plain http without a forwarded scheme", async () => {
      expect(await check("http://localhost:3000/login")).toBe(false);
      expect(await check("http://192.0.2.10:3000/login")).toBe(false);
    });

    it("is true for an https request URL", async () => {
      expect(await check("https://dashboard.example/login")).toBe(true);
    });

    it("uses the first X-Forwarded-Proto value, case-insensitively", async () => {
      expect(await check("http://localhost:3000/login", "https")).toBe(true);
      expect(await check("http://localhost:3000/login", " HTTPS , http")).toBe(true);
      expect(await check("http://localhost:3000/login", "http, https")).toBe(false);
    });
  });

  describe("timingSafeEqual", () => {
    it("returns true for identical strings", async () => {
      const { timingSafeEqual } = await import("@/lib/auth-token");
      expect(timingSafeEqual("hello", "hello")).toBe(true);
      expect(timingSafeEqual("", "")).toBe(true);
    });

    it("returns false for different strings of equal length", async () => {
      const { timingSafeEqual } = await import("@/lib/auth-token");
      expect(timingSafeEqual("abc", "xyz")).toBe(false);
    });

    it("returns false for length mismatch without throwing", async () => {
      const { timingSafeEqual } = await import("@/lib/auth-token");
      expect(() => timingSafeEqual("short", "longer-string")).not.toThrow();
      expect(timingSafeEqual("short", "longer-string")).toBe(false);
      expect(timingSafeEqual("", "x")).toBe(false);
    });

    it("handles unicode strings correctly", async () => {
      const { timingSafeEqual } = await import("@/lib/auth-token");
      expect(timingSafeEqual("한글", "한글")).toBe(true);
      expect(timingSafeEqual("한글", "韓國")).toBe(false);
    });
  });
});

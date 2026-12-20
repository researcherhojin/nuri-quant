/**
 * 백엔드 API 키 Bearer (보안 점검 H-1). 키는 Next 서버 측 환경 변수 API_KEY 이며,
 * 대시보드 로그인 (DASHBOARD_PASSWORD) 이 켜져 있을 때만 붙는다.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { backendAuthHeaders } from "@/lib/backend-auth";
import { API_BASE, fetchAPI } from "@/lib/api";

describe("backendAuthHeaders", () => {
  beforeEach(() => {
    vi.stubEnv("DASHBOARD_PASSWORD", "pw");
    vi.stubEnv("API_KEY", "backend-key");
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("returns a Bearer header when the key and dashboard login are set", () => {
    expect(backendAuthHeaders()).toEqual({ Authorization: "Bearer backend-key" });
  });

  it("returns nothing without API_KEY", () => {
    vi.stubEnv("API_KEY", "");
    expect(backendAuthHeaders()).toEqual({});
  });

  it("returns nothing when dashboard login is off", () => {
    vi.stubEnv("DASHBOARD_PASSWORD", "");
    expect(backendAuthHeaders()).toEqual({});
  });

  it("fetchAPI sends the Bearer to the backend", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve({}) }));

    await fetchAPI("/api/portfolio");
    expect(fetch).toHaveBeenCalledWith(
      `${API_BASE}/api/portfolio`,
      expect.objectContaining({ headers: { Authorization: "Bearer backend-key" } }),
    );
  });

  it("fetchAPI sends no Authorization without the key", async () => {
    vi.stubEnv("API_KEY", "");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve({}) }));

    await fetchAPI("/api/portfolio");
    expect(fetch).toHaveBeenCalledWith(`${API_BASE}/api/portfolio`, expect.objectContaining({ headers: {} }));
  });
});

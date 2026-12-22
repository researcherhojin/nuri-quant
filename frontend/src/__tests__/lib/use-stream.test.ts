import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, act } from "@testing-library/react";

let pathname = "/";

vi.mock("next/navigation", () => ({ usePathname: () => pathname }));

// Mock EventSource
class MockEventSource {
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  close = vi.fn();
  url: string;

  constructor(url: string) {
    this.url = url;
    MockEventSource.instance = this;
    MockEventSource.opened += 1;
  }

  static instance: MockEventSource | null = null;
  static opened = 0;

  // Simulate receiving a message
  simulateMessage(data: string) {
    if (this.onmessage) {
      this.onmessage({ data } as MessageEvent);
    }
  }

  simulateError() {
    if (this.onerror) {
      this.onerror();
    }
  }
}

describe("useStream", () => {
  beforeEach(() => {
    MockEventSource.instance = null;
    MockEventSource.opened = 0;
    pathname = "/";
    vi.stubGlobal("EventSource", MockEventSource);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns null initially", async () => {
    const { useStream } = await import("@/lib/use-stream");
    const { result } = renderHook(() => useStream());
    expect(result.current).toBeNull();
  });

  it("updates data on message", async () => {
    const { useStream } = await import("@/lib/use-stream");
    const { result } = renderHook(() => useStream());

    await act(async () => {
      MockEventSource.instance?.simulateMessage(
        JSON.stringify({ regime: "bull_low_vol", vix: 15.5, macro_score: 72 })
      );
    });

    expect(result.current).not.toBeNull();
    expect(result.current?.regime).toBe("bull_low_vol");
    expect(result.current?.vix).toBe(15.5);
    expect(result.current?.macro_score).toBe(72);
  });

  it("handles invalid JSON gracefully", async () => {
    const { useStream } = await import("@/lib/use-stream");
    const { result } = renderHook(() => useStream());

    await act(async () => {
      MockEventSource.instance?.simulateMessage("not-json");
    });

    // Should remain null (parse error caught)
    expect(result.current).toBeNull();
  });

  it("handles error without crashing", async () => {
    const { useStream } = await import("@/lib/use-stream");
    const { result } = renderHook(() => useStream());

    await act(async () => {
      MockEventSource.instance?.simulateError();
    });

    expect(result.current).toBeNull();
  });

  it("closes EventSource on unmount", async () => {
    const { useStream } = await import("@/lib/use-stream");
    const { unmount } = renderHook(() => useStream());

    const instance = MockEventSource.instance;
    unmount();
    expect(instance?.close).toHaveBeenCalled();
  });

  it("does not connect on /login and connects once after leaving it", async () => {
    const { useStream } = await import("@/lib/use-stream");
    pathname = "/login";
    const { rerender } = renderHook(() => useStream());
    expect(MockEventSource.opened).toBe(0);

    pathname = "/";
    rerender();
    expect(MockEventSource.opened).toBe(1);
    expect(MockEventSource.instance?.url).toBe("/api/stream");
  });

  it("keeps the same connection across ordinary page navigation", async () => {
    const { useStream } = await import("@/lib/use-stream");
    const { rerender } = renderHook(() => useStream());
    const first = MockEventSource.instance;

    for (const next of ["/strategy", "/signals", "/"]) {
      pathname = next;
      rerender();
    }

    expect(MockEventSource.opened).toBe(1);
    expect(first?.close).not.toHaveBeenCalled();
  });

  it("closes and clears on return to /login, then reconnects after the next login", async () => {
    const { useStream } = await import("@/lib/use-stream");
    const { result, rerender } = renderHook(() => useStream());
    const first = MockEventSource.instance;
    act(() => first?.simulateMessage(JSON.stringify({ regime: "bull_low_vol" })));
    expect(result.current?.regime).toBe("bull_low_vol");

    pathname = "/login";
    rerender();
    expect(first?.close).toHaveBeenCalledTimes(1);
    expect(result.current).toBeNull();

    pathname = "/";
    rerender();
    expect(MockEventSource.opened).toBe(2);
  });
});

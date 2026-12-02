import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import ReportPage from "@/app/report/page";
import { ERRORS, REPORT } from "@/lib/strings";

// Mock @base-ui/react/button
vi.mock("@base-ui/react/button", () => ({
  Button: ({
    children,
    className,
    disabled,
    ...props
  }: {
    children: React.ReactNode;
    className?: string;
    disabled?: boolean;
    [key: string]: unknown;
  }) => (
    <button className={className} disabled={disabled} {...props}>
      {children}
    </button>
  ),
}));

// Mock API_BASE
vi.mock("@/lib/api", () => ({
  API_BASE: "http://localhost:8001",
  fetchAPI: vi.fn(),
}));

describe("ReportPage", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    [true, "리포트를 생성할 데이터가 부족합니다."],
    [false, ERRORS.REPORT_FAILED],
  ] as const)("shows the reason for an empty report (gate blocked: %s)", async (gateBlocked, message) => {
    global.fetch = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ context: "ctx" }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ report: null, gate_blocked: gateBlocked }) });

    render(<ReportPage />);
    fireEvent.click(screen.getByRole("button", { name: "Generate Report" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByText(REPORT.PLACEHOLDER)).not.toBeInTheDocument();
    expect(screen.queryByText("AI Generated Report (Ollama)")).not.toBeInTheDocument();
  });

  it("renders page title", () => {
    render(<ReportPage />);
    expect(screen.getByText("AI Investment Report")).toBeInTheDocument();
  });

  it("renders Generate Report button", () => {
    render(<ReportPage />);
    expect(screen.getByText("Generate Report")).toBeInTheDocument();
  });

  it("shows initial placeholder when no report generated", () => {
    render(<ReportPage />);
    expect(screen.getByText(/Generate Report 버튼을 눌러/)).toBeInTheDocument();
    expect(screen.getByText(/Ollama가 실행 중이어야 합니다/)).toBeInTheDocument();
  });

  it("shows loading state while generating", async () => {
    // Create promises that never resolve to keep loading state
    let resolveCtx: (value: unknown) => void;
    const ctxPromise = new Promise((resolve) => { resolveCtx = resolve; });

    global.fetch = vi.fn().mockReturnValue(ctxPromise);

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText("Generating...")).toBeInTheDocument();
    });

    // The button should be disabled during generation
    const button = screen.getByText("Generating...");
    expect(button).toBeDisabled();

    // Clean up
    resolveCtx!({ ok: true, json: () => Promise.resolve({ context: "test" }) });
  });

  it("displays context after fetch", async () => {
    global.fetch = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ context: "Portfolio: TSLA 33 shares, NVDA 20 shares" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ report: "Buy NVDA, Hold TSLA" }),
      });

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText("Data Context (LLM Input)")).toBeInTheDocument();
      expect(screen.getByText("Portfolio: TSLA 33 shares, NVDA 20 shares")).toBeInTheDocument();
    });
  });

  it("displays generated report", async () => {
    global.fetch = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ context: "context data" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ report: "## Market Analysis\nBullish regime detected." }),
      });

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText("AI Generated Report (Ollama)")).toBeInTheDocument();
      expect(screen.getByText(/Market Analysis/)).toBeInTheDocument();
    });
  });

  it("hides placeholder after report is generated", async () => {
    global.fetch = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ context: "ctx" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ report: "report text" }),
      });

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText("report text")).toBeInTheDocument();
    });

    // Placeholder should be gone
    expect(screen.queryByText(/Generate Report 버튼을 눌러/)).not.toBeInTheDocument();
  });

  it("shows error message on fetch failure", async () => {
    global.fetch = vi.fn().mockRejectedValue(new Error("Network error"));

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      // 원문 에러 대신 한국어 카피 (design-review F-002)
      expect(screen.getByText(ERRORS.REPORT_FAILED)).toBeInTheDocument();
    });
  });

  it("re-enables button after generation completes", async () => {
    global.fetch = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ context: "ctx" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ report: "done" }),
      });

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText("done")).toBeInTheDocument();
    });

    const btn = screen.getByText("Generate Report");
    expect(btn).not.toBeDisabled();
  });

  it("re-enables button after error", async () => {
    global.fetch = vi.fn().mockRejectedValue(new Error("fail"));

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText(ERRORS.REPORT_FAILED)).toBeInTheDocument();
    });

    const btn = screen.getByText("Generate Report");
    expect(btn).not.toBeDisabled();
  });

  it("calls correct API endpoints", async () => {
    global.fetch = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ context: "ctx" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ report: "done" }),
      });

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith("/api/report/context");
      expect(global.fetch).toHaveBeenCalledWith("/api/report");
    });
  });

  it("shows error without parsing JSON when /api/report/context returns non-ok", async () => {
    const ctxJson = vi.fn();
    global.fetch = vi.fn().mockResolvedValueOnce({ ok: false, status: 500, json: ctxJson });

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText(ERRORS.REPORT_FAILED)).toBeInTheDocument();
    });

    expect(ctxJson).not.toHaveBeenCalled();
    expect(screen.getByText("Generate Report")).not.toBeDisabled();
  });

  it("shows error without parsing JSON when /api/report returns non-ok", async () => {
    const reportJson = vi.fn();
    global.fetch = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: () => Promise.resolve({ context: "ctx" }) })
      .mockResolvedValueOnce({ ok: false, status: 503, json: reportJson });

    render(<ReportPage />);
    fireEvent.click(screen.getByText("Generate Report"));

    await waitFor(() => {
      expect(screen.getByText(ERRORS.REPORT_FAILED)).toBeInTheDocument();
    });

    expect(reportJson).not.toHaveBeenCalled();
    expect(screen.getByText("Generate Report")).not.toBeDisabled();
  });
});

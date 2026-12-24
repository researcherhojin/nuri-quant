import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import PortfolioPage from "@/app/portfolio/page";
import { PORTFOLIO } from "@/lib/strings";

// next/link stub
vi.mock("next/link", () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

// next/navigation stub
const mockSearchParams = new URLSearchParams();

vi.mock("next/navigation", () => ({
  useSearchParams: () => mockSearchParams,
}));

const mockHoldings = [
  { ticker: "TSLA", account: "test", quantity: 33, avg_price: 200.0, currency: "USD", sector: "SectorA", latest_price: 250, price_date: "2026-03-31" },
  { ticker: "005930.KS", account: "sample", quantity: 4, avg_price: 200500, currency: "KRW", sector: "Semiconductor", latest_price: 210000, price_date: "2026-03-31" },
  { ticker: "VOO", account: "other", quantity: 1, avg_price: 500, currency: "USD", sector: "ETF", latest_price: null, price_date: null },
];

function mockFetch(overrides: Record<string, unknown> = {}) {
  return vi.fn().mockImplementation((url: string, opts?: RequestInit) => {
    const path = typeof url === "string" ? url : "";

    // GET /api/portfolio
    if (path.includes("/api/portfolio") && (!opts || opts.method === undefined || opts.method === "GET")) {
      if (path.includes("export")) {
        return Promise.resolve({ ok: true, text: () => Promise.resolve("account,ticker\n"), headers: new Headers({ "content-type": "text/csv" }) });
      }

      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve(overrides.holdings ?? { holdings: mockHoldings, count: mockHoldings.length }),
      });
    }

    // POST /api/portfolio (add)
    if (path.includes("/api/portfolio") && opts?.method === "POST" && !path.includes("import")) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, ticker: "AAPL" }) });
    }

    // PUT /api/portfolio
    if (opts?.method === "PUT") {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, ticker: "TSLA", updated: {} }) });
    }

    // DELETE /api/portfolio
    if (opts?.method === "DELETE") {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true }) });
    }

    // POST import
    if (path.includes("import") && opts?.method === "POST") {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, imported: 2, errors: [] }) });
    }

    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  });
}

describe("PortfolioPage", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    global.fetch = mockFetch();
  });

  it("renders holdings grouped by account", async () => {
    render(<PortfolioPage />);
    await waitFor(() => {
      expect(screen.getByText("TSLA")).toBeInTheDocument();
      expect(screen.getByText("005930.KS")).toBeInTheDocument();
    });
    // 계좌별 그룹핑 확인
    expect(screen.getByText("test")).toBeInTheDocument();
    expect(screen.getByText("sample")).toBeInTheDocument();
  });

  it("shows cash in the matching account card, and a card for an account with cash only", async () => {
    global.fetch = mockFetch({ holdings: { holdings: [{ ...mockHoldings[0], account_label: "Brokerage Alpha" }], count: 1, cash: { total_cash_usd: 1600, accounts: [
      { account_id: "test", account: "Brokerage Alpha", cash_usd: 100.5, cash_krw: 1400000, total_usd: 1100.5 },
      { account_id: "empty_account", account: "Brokerage Beta", cash_usd: 0, cash_krw: 700000, total_usd: null },
    ] } } });
    render(<PortfolioPage />);
    const held = await screen.findByRole("group", { name: "test" });
    expect(within(held).getByText("TSLA")).toBeInTheDocument();
    expect(within(held).getByText("Brokerage Alpha")).toBeInTheDocument();
    expect(within(held).getByText("$100.50 · ₩1,400,000")).toBeInTheDocument();

    const cashOnly = screen.getByRole("group", { name: "empty_account" });
    expect(within(cashOnly).getByText("Brokerage Beta")).toBeInTheDocument();
    expect(within(cashOnly).getByText("₩700,000")).toBeInTheDocument();
    expect(within(cashOnly).getByText("0 holdings")).toBeInTheDocument();
    // 예수금은 종목이 아니다 — 종목 표·링크·수정·삭제가 없다
    expect(within(cashOnly).queryByRole("table")).toBeNull();
    expect(within(cashOnly).queryByRole("link")).toBeNull();
    expect(within(cashOnly).queryByRole("button")).toBeNull();
    expect(screen.getByText(PORTFOLIO.CASH_NOTE)).toBeInTheDocument();
    expect(screen.queryByText(/Start by adding your portfolio/)).toBeNull();
  });

  it("matches cash by name when an older API response has no account_id", async () => {
    global.fetch = mockFetch({ holdings: { holdings: [mockHoldings[0]], count: 1, cash: { total_cash_usd: 100, accounts: [{ account: "test", cash_usd: 100, cash_krw: 0, total_usd: 100 }] } } });
    render(<PortfolioPage />);
    const card = await screen.findByRole("group", { name: "test" });
    expect(within(card).getByText("TSLA")).toBeInTheDocument();
    expect(within(card).getByText("$100.00")).toBeInTheDocument();
    expect(screen.getAllByRole("group")).toHaveLength(1);
  });

  it("keeps holdings visible when the cash part is malformed", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    global.fetch = mockFetch({ holdings: { holdings: [mockHoldings[0]], count: 1, cash: { accounts: [null] } } });
    render(<PortfolioPage />);
    expect(await screen.findByText("TSLA")).toBeInTheDocument();
    expect(screen.queryByText(PORTFOLIO.CASH)).toBeNull();
    expect(warn).toHaveBeenCalledWith("[portfolio] cash unavailable (schema)");
  });

  it("shows a cash-only account whose id matches an Object property", async () => {
    global.fetch = mockFetch({ holdings: { holdings: [], count: 0, cash: { accounts: [{ account_id: "constructor", account: "Brokerage Alpha", cash_usd: 10, cash_krw: 0 }] } } });
    render(<PortfolioPage />);
    expect(within(await screen.findByRole("group", { name: "constructor" })).getByText("$10.00")).toBeInTheDocument();
  });

  it("shows onboarding guide when no holdings", async () => {
    global.fetch = mockFetch({ holdings: { holdings: [], count: 0 } });
    render(<PortfolioPage />);
    await waitFor(() => {
      expect(screen.getByText(/Start by adding your portfolio/)).toBeInTheDocument();
    });
  });

  it("shows Add Holding form on button click", async () => {
    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("TSLA")).toBeInTheDocument());
    fireEvent.click(screen.getByText("Add Holding"));
    expect(screen.getByPlaceholderText("Ticker (e.g. AAPL)")).toBeInTheDocument();
  });

  it("defaults the add form to the first loaded account, not a fallback", async () => {
    // 예전엔 effect 가 holdings 로드 전에 FALLBACK 계좌("test")를 form 에 박았다 — 로드 뒤 select 옵션에는
    // 없는 계좌인데도 그대로 POST 됐다. 이제 기본값은 render 에서 현재 ACCOUNTS 의 첫 값이다.
    const fetchMock = mockFetch({
      holdings: {
        holdings: [{ ticker: "AAA", account: "alpha-acct", quantity: 1, avg_price: 10, currency: "USD", sector: "X", latest_price: 11, price_date: "2026-03-31" }],
        count: 1,
      },
    });

    global.fetch = fetchMock;
    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("AAA")).toBeInTheDocument());
    fireEvent.click(screen.getByText("Add Holding"));

    const [accountSelect] = screen.getAllByRole("combobox") as HTMLSelectElement[];
    expect(accountSelect.value).toBe("alpha-acct");

    fireEvent.change(screen.getByPlaceholderText("Ticker (e.g. AAPL)"), { target: { value: "BBB" } });
    fireEvent.change(screen.getByPlaceholderText("Quantity"), { target: { value: "2" } });
    fireEvent.change(screen.getByPlaceholderText("Avg Price"), { target: { value: "20" } });
    fireEvent.click(screen.getByText("Save"));

    await waitFor(() => {
      const post = fetchMock.mock.calls.find((c: unknown[]) => (c[1] as RequestInit | undefined)?.method === "POST");

      expect(post).toBeDefined();
      expect(JSON.parse(String((post?.[1] as RequestInit | undefined)?.body)).account).toBe("alpha-acct");
    });
  });

  it("validates quantity > 0 on add", async () => {
    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("TSLA")).toBeInTheDocument());
    fireEvent.click(screen.getByText("Add Holding"));

    const qtyInput = screen.getByPlaceholderText("Quantity");
    fireEvent.change(qtyInput, { target: { value: "0" } });
    const avgInput = screen.getByPlaceholderText("Avg Price");
    fireEvent.change(avgInput, { target: { value: "100" } });
    const tickerInput = screen.getByPlaceholderText("Ticker (e.g. AAPL)");
    fireEvent.change(tickerInput, { target: { value: "AAPL" } });

    fireEvent.click(screen.getByText("Save"));
    await waitFor(() => {
      expect(screen.getByText("수량은 0보다 커야 합니다")).toBeInTheDocument();
    });
  });

  it("shows Edit/Save/Cancel for inline edit", async () => {
    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("TSLA")).toBeInTheDocument());

    // Edit 버튼 클릭
    const editButtons = screen.getAllByText("Edit");
    fireEvent.click(editButtons[0]);

    // Save/Cancel 표시 확인
    expect(screen.getByText("Save")).toBeInTheDocument();
    expect(screen.getByText("Cancel")).toBeInTheDocument();

    // Cancel 클릭 → Edit로 복귀
    fireEvent.click(screen.getByText("Cancel"));
    await waitFor(() => {
      expect(screen.getAllByText("Edit").length).toBeGreaterThan(0);
    });
  });

  it("shows import/export buttons", async () => {
    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("TSLA")).toBeInTheDocument());
    expect(screen.getByText("Upload CSV")).toBeInTheDocument();
    expect(screen.getByText("Download CSV")).toBeInTheDocument();
    expect(screen.getByText("Download YAML")).toBeInTheDocument();
  });

  it("shows currency-aware price symbols", async () => {
    render(<PortfolioPage />);
    await waitFor(() => {
      // USD → $, KRW → ₩
      expect(screen.getByText("$250")).toBeInTheDocument();
      expect(screen.getByText("₩210,000")).toBeInTheDocument();
    });
  });

  it("shows onboarding guide when empty", async () => {
    global.fetch = mockFetch({ holdings: { holdings: [], count: 0 } });
    render(<PortfolioPage />);
    await waitFor(() => {
      expect(screen.getByText(/Start by adding your portfolio/)).toBeInTheDocument();
      expect(screen.getByText("Add holdings")).toBeInTheDocument();
      expect(screen.getByText("Collect market data")).toBeInTheDocument();
      expect(screen.getByText("Run analysis")).toBeInTheDocument();
    });
  });

  it("shows Load Sample Portfolio button when empty", async () => {
    global.fetch = mockFetch({ holdings: { holdings: [], count: 0 } });
    render(<PortfolioPage />);
    await waitFor(() => {
      expect(screen.getByText("Load Sample Portfolio")).toBeInTheDocument();
    });
  });

  it("shows welcome message with onboarding=true", async () => {
    mockSearchParams.set("onboarding", "true");
    global.fetch = mockFetch({ holdings: { holdings: [], count: 0 } });
    render(<PortfolioPage />);
    await waitFor(() => {
      expect(screen.getByText("Welcome to Nuri-Quant")).toBeInTheDocument();
    });
    mockSearchParams.delete("onboarding");
  });

  it("resets loadingSample on sample load failure and skips reload on non-ok", async () => {
    const fetchMock = vi.fn().mockImplementation((url: string, opts?: RequestInit) => {
      if (url.includes("/api/portfolio/sample") && opts?.method === "POST") {
        return Promise.resolve({ ok: false, status: 500 });
      }

      return Promise.resolve({ ok: true, json: () => Promise.resolve({ holdings: [], count: 0 }) });
    });

    global.fetch = fetchMock;
    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("Load Sample Portfolio")).toBeInTheDocument());

    fireEvent.click(screen.getByText("Load Sample Portfolio"));

    await waitFor(() => {
      expect(screen.getByText("Load Sample Portfolio")).not.toBeDisabled();
    });

    // Initial GET + POST sample only — no reload GET after non-ok response
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("resets loadingSample and logs error when sample portfolio fetch rejects", async () => {
    const errSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    global.fetch = vi.fn().mockImplementation((url: string, opts?: RequestInit) => {
      if (url.includes("/api/portfolio/sample") && opts?.method === "POST") {
        return Promise.reject(new Error("Network error"));
      }

      return Promise.resolve({ ok: true, json: () => Promise.resolve({ holdings: [], count: 0 }) });
    });

    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("Load Sample Portfolio")).toBeInTheDocument());
    fireEvent.click(screen.getByText("Load Sample Portfolio"));

    await waitFor(() => {
      expect(screen.getByText("Load Sample Portfolio")).not.toBeDisabled();
    });

    expect(errSpy).toHaveBeenCalled();
    errSpy.mockRestore();
  });

  it("resets submitting and shows error on add holding network failure", async () => {
    global.fetch = vi.fn().mockImplementation((url: string, opts?: RequestInit) => {
      if (url.includes("/api/portfolio") && opts?.method === "POST") {
        return Promise.reject(new Error("Network error"));
      }

      return Promise.resolve({ ok: true, json: () => Promise.resolve({ holdings: mockHoldings, count: mockHoldings.length }) });
    });

    render(<PortfolioPage />);
    await waitFor(() => expect(screen.getByText("TSLA")).toBeInTheDocument());
    fireEvent.click(screen.getByText("Add Holding"));

    fireEvent.change(screen.getByPlaceholderText("Ticker (e.g. AAPL)"), { target: { value: "MSFT" } });
    fireEvent.change(screen.getByPlaceholderText("Quantity"), { target: { value: "5" } });
    fireEvent.change(screen.getByPlaceholderText("Avg Price"), { target: { value: "400" } });
    fireEvent.click(screen.getByText("Save"));

    await waitFor(() => {
      expect(screen.getByText("추가 실패")).toBeInTheDocument();
    });

    expect(screen.getByText("Save")).not.toBeDisabled();
  });
});

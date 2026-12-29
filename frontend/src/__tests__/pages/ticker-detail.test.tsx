/**
 * Ticker detail page coverage — renders the async TickerDetail component
 * by mocking fetchAPI and calling the default export with a mock params Promise.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, act, within } from "@testing-library/react";
import { CONSENSUS } from "@/lib/strings";

vi.mock("next/link", () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

// Mock PriceChart (recharts doesn't render in jsdom)
vi.mock("@/components/ui/price-chart", () => ({
  PriceChart: ({ ticker }: { ticker: string }) => <div data-testid="price-chart">{ticker}</div>,
}));

// Mock fetchAPI at module level
const mockFetchAPI = vi.fn();

vi.mock("@/lib/api", () => ({
  fetchAPI: (...args: unknown[]) => mockFetchAPI(...args),
  API_BASE: "http://localhost:8001",
}));

const fullData = {
  ticker: "AAPL",
  price: { close: 185.5 },
  consensus: {
    final_action: "BUY",
    final_confidence: 75.3,
    agreement_rate: 0.8,
    verdicts: [
      { agent_name: "technical", action: "BUY", confidence: 80 },
      { agent_name: "risk", action: "HOLD", confidence: 60 },
    ],
    dissent: ["risk(HOLD, 60): moderate risk"],
  },
  analyst_ratings: [
    { firm: "Goldman", date: "2026-03-15", action: "upgrade", target_price: 200 },
    { firm: "JPM", date: "2026-03-10", action: "down", target_price: 170 },
  ],
  earnings: [
    { quarter: "2026-Q1", eps_actual: 2.1, eps_estimate: 1.9, surprise_pct: 0.105 },
    { quarter: "2025-Q4", eps_actual: 1.8, eps_estimate: 2.0, surprise_pct: -0.1 },
  ],
  insider_trades: [
    { insider_name: "Tim Cook CEO", transaction_type: "sale", value: 5000000, shares: 25000 },
    { insider_name: "Jeff Williams COO", transaction_type: "purchase", value: null, shares: 10000 },
    // #1218: value·shares 모두 부재 — "undefined sh" 결함 회귀 방지 arm
    { insider_name: "Ghost Filer", transaction_type: "purchase", value: null, shares: null },
  ],
  superinvestors: [
    { investor: "Buffett", portfolio_pct: 48.5 },
    { investor: "Dalio", portfolio_pct: 2.1 },
  ],
  fundamentals: {
    pe_ratio: 28.5,
    roe: 0.175,
    revenue_growth: 0.08,
    debt_to_equity: 1.5,
    profit_margin: 0.25,
    beta: 1.2,
  },
};

const priceData = {
  prices: Array.from({ length: 10 }, (_, i) => ({
    date: `2026-03-${String(i + 1).padStart(2, "0")}`,
    open: 180 + i, high: 186 + i, low: 179 + i, close: 185 + i, volume: 1000000,
  })),
};

const targets = {
  stock_type: "growth",
  stop_loss: 172.52, stop_loss_pct: -7,
  target_1: 222.6, target_1_pct: 20,
  target_2: 259.7, target_2_pct: 40,
  trailing_stop_pct: -15,
  analyst_target: 200, analyst_upside_pct: 8,
};

const external = {
  count: 2,
  data: [
    { source: "TipRanks", data_type: "consensus", value: "Strong Buy" },
    { source: "Dataroma", data_type: "holders", value: "5 holders" },
  ],
};

describe("TickerPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockFetchAPI.mockImplementation((url: string) => {
      if (url.includes("/prices")) return Promise.resolve(priceData);

      if (url.includes("/targets/")) return Promise.resolve(targets);

      if (url.includes("/external/")) return Promise.resolve(external);

      if (url.includes("/ticker/")) return Promise.resolve(fullData);

      return Promise.resolve({});
    });
  });

  it("renders full ticker detail with all sections", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    // Header
    expect(screen.getAllByText("AAPL").length).toBeGreaterThan(0);
    expect(screen.getAllByText("BUY").length).toBeGreaterThan(0);
    expect(screen.getByText("80% agree")).toBeInTheDocument();

    // Agent verdicts
    expect(screen.getByText("technical")).toBeInTheDocument();
    expect(screen.getByText("risk")).toBeInTheDocument();
    expect(screen.getByText("10-Agent Analysis")).toBeInTheDocument();

    // Dissent
    expect(screen.getByText(/risk\(HOLD/)).toBeInTheDocument();
  });

  it("renders analyst ratings with upgrade/downgrade", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    // #1218: value·shares 부재 행은 "undefined sh" 가 아니라 — 로
    expect(screen.queryByText(/undefined/)).not.toBeInTheDocument();
    expect(screen.getByText("Goldman")).toBeInTheDocument();
    expect(screen.getByText("$200.00")).toBeInTheDocument(); // formatMoney 경유 (#1218)
    expect(screen.getByText("JPM")).toBeInTheDocument();
  });

  it("renders earnings with surprise percentages", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    expect(screen.getByText("2.10")).toBeInTheDocument();
    expect(screen.getByText("11%")).toBeInTheDocument();
  });

  it("renders insider trades with value and shares", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    expect(screen.getByText("Tim Cook")).toBeInTheDocument();
    expect(screen.getByText("$5.0M")).toBeInTheDocument();
    expect(screen.getByText("10,000 sh")).toBeInTheDocument();
  });

  it("renders fundamentals metrics", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    expect(screen.getByText("PE")).toBeInTheDocument();
    expect(screen.getByText("28.5")).toBeInTheDocument();
    expect(screen.getByText("ROE")).toBeInTheDocument();
    expect(screen.getByText("17.5%")).toBeInTheDocument();
    expect(screen.getByText("Beta")).toBeInTheDocument();
  });

  it("separates report periods and filing dates without a bare percent sign", async () => {
    const { TickerDetail } = await import("@/app/ticker/[symbol]/page-view");
    const common = { investor: "Example", filing_date: "2023-08-14" };
    mockFetchAPI.mockResolvedValueOnce({ ...fullData, superinvestors: [
      { ...common, report_period: "2023-06-30", portfolio_pct: 0 },
      { ...common, report_period: "2023-03-31", portfolio_pct: null },
    ] });
    render(await TickerDetail({ symbol: "DEMO" }));
    expect(screen.getByText(/2023-06-30.*2023-08-14/)).toBeInTheDocument();
    expect(screen.getByText(/2023-03-31.*2023-08-14/)).toBeInTheDocument();
    expect(screen.getByText("0.0%")).toBeInTheDocument();
    expect(screen.queryByText("%")).toBeNull();
  });

  it("renders superinvestors", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    expect(screen.getByText("Buffett")).toBeInTheDocument();
    expect(screen.getByText("48.5%")).toBeInTheDocument();
    expect(screen.getByText("Dalio")).toBeInTheDocument();
  });

  it("renders price targets", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    expect(screen.getByText("Price Targets (growth)")).toBeInTheDocument();
    expect(screen.getByText(/\$172\.52/)).toBeInTheDocument();
  });

  it("renders external data", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    expect(screen.getByText("TipRanks/consensus")).toBeInTheDocument();
    expect(screen.getByText("Strong Buy")).toBeInTheDocument();
  });

  it("renders price chart", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    expect(screen.getByTestId("price-chart")).toBeInTheDocument();
  });

  it("handles empty data gracefully", async () => {
    mockFetchAPI.mockImplementation((url: string) => {
      if (url.includes("/prices")) return Promise.resolve({ prices: [] });

      if (url.includes("/targets/")) return Promise.reject(new Error("404"));

      if (url.includes("/external/")) return Promise.reject(new Error("404"));

      return Promise.resolve({
        ticker: "NEW", price: {}, consensus: {},
        analyst_ratings: [], earnings: [], insider_trades: [],
        superinvestors: [], fundamentals: null,
      });
    });

    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "NEW" }) });
    await act(async () => { render(element); });

    expect(screen.getAllByText("NEW").length).toBeGreaterThan(0);
    // #1218: 빈 데이터는 빈 카드 3개가 아니라 부재 스트립 한 줄로 병합된다
    expect(screen.queryByText("No rating data")).not.toBeInTheDocument();
    const strip = screen.getByTestId("ticker-missing-panels");
    expect(strip.textContent).toContain("미수집 데이터:");
    expect(strip.textContent).toContain("Analyst Ratings");
  });

  // codex R1 P2: fundamentals 행이 존재해도 표시 필드가 전부 NULL/0 이면 빈 셸이 아니라
  // 부재 스트립으로 접힌다.
  it("folds an all-null fundamentals row into the missing strip instead of an empty card", async () => {
    mockFetchAPI.mockImplementation((url: string) => {
      if (url.includes("/prices")) return Promise.resolve({ prices: [] });

      if (url.includes("/targets/")) return Promise.reject(new Error("404"));

      if (url.includes("/external/")) return Promise.reject(new Error("404"));

      return Promise.resolve({
        ticker: "NEW", price: {}, consensus: {},
        analyst_ratings: [], earnings: [], insider_trades: [], superinvestors: [],
        fundamentals: { pe_ratio: null, roe: 0, revenue_growth: null, debt_to_equity: null, profit_margin: null, beta: null },
      });
    });
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "NEW" }) });
    await act(async () => { render(element); });
    expect(screen.queryByText("Fundamentals")).not.toBeInTheDocument();
    expect(screen.getByTestId("ticker-missing-panels").textContent).toContain("Fundamentals");
  });

  // #1218: KR 티커의 부재 패널은 소스 미지원이 정상 — 힌트 병기 (US 는 위 테스트에서 부재 확인)
  it("adds the KR source-unsupported hint to the missing strip for .KS tickers", async () => {
    mockFetchAPI.mockImplementation((url: string) => {
      if (url.includes("/prices")) return Promise.resolve({ prices: [] });

      if (url.includes("/targets/")) return Promise.reject(new Error("404"));

      if (url.includes("/external/")) return Promise.reject(new Error("404"));

      return Promise.resolve({
        ticker: "005930.KS", price: {}, consensus: {},
        analyst_ratings: [], earnings: [], insider_trades: [],
        superinvestors: [], fundamentals: null,
      });
    });
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "005930.KS" }) });
    await act(async () => { render(element); });
    expect(screen.getByTestId("ticker-missing-panels").textContent).toContain("KR 종목");
  });

  it("handles null earnings fields (partial branch coverage)", async () => {
    mockFetchAPI.mockImplementation((url: string) => {
      if (url.includes("/prices")) return Promise.resolve({ prices: [] });

      if (url.includes("/targets/")) return Promise.reject(new Error("404"));

      if (url.includes("/external/")) return Promise.reject(new Error("404"));

      return Promise.resolve({
        ticker: "NULL", price: { close: 50 }, consensus: { verdicts: [] },
        analyst_ratings: [],
        earnings: [
          { quarter: null, eps_actual: null, eps_estimate: null, surprise_pct: null },
          { quarter: "2026-Q1", eps_actual: 1.5, eps_estimate: 1.3, surprise_pct: 0 },
        ],
        insider_trades: [], superinvestors: [], fundamentals: null,
      });
    });

    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "NULL" }) });
    await act(async () => { render(element); });

    // Null fields should render as "—"
    const dashes = screen.getAllByText("—");
    expect(dashes.length).toBeGreaterThanOrEqual(3);
  });

  it("handles no consensus data", async () => {
    mockFetchAPI.mockImplementation((url: string) => {
      if (url.includes("/prices")) return Promise.resolve({ prices: [] });

      if (url.includes("/targets/")) return Promise.reject(new Error("404"));

      if (url.includes("/external/")) return Promise.resolve({ count: 0, data: [] });

      return Promise.resolve({
        ticker: "TEST", price: { close: 100 }, consensus: { verdicts: [] },
        analyst_ratings: [], earnings: [], insider_trades: [],
        superinvestors: [], fundamentals: null,
      });
    });

    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "TEST" }) });
    await act(async () => { render(element); });

    // formatMoney (#1197): USD 는 소수 2자리 고정
    expect(screen.getByText("$100.00")).toBeInTheDocument();
  });
});

describe("TickerPage — 자리표시자는 의견이 아니다 (#1436)", () => {
  beforeEach(() => {
    vi.clearAllMocks();

    const withPlaceholder = {
      ...fullData,
      consensus: {
        ...fullData.consensus,
        verdicts: [
          { agent_name: "technical", action: "BUY", confidence: 80 },
          // 백엔드가 동의율·커버리지에서 뺀 자리표시자. 여기서 확신도를 찍으면
          // 같은 화면의 "80% agree" 와 모순된다 — 10 개 의견처럼 보인다.
          { agent_name: "korean_market", action: "HOLD", confidence: 50, abstained: true },
          // 조건식의 반대쪽 — degraded 라벨도 밟는다
          { agent_name: "crypto", action: "HOLD", confidence: 0, degraded: true },
        ],
      },
    };

    mockFetchAPI.mockImplementation((url: string) => {
      if (url.includes("/prices")) return Promise.resolve(priceData);

      if (url.includes("/targets/")) return Promise.resolve(targets);

      if (url.includes("/external/")) return Promise.resolve(external);

      if (url.includes("/ticker/")) return Promise.resolve(withPlaceholder);

      return Promise.resolve({});
    });
  });

  it("기권 에이전트의 확신도를 숫자로 찍지 않는다", async () => {
    const mod = await import("@/app/ticker/[symbol]/page-view");
    const element = await mod.default({ params: Promise.resolve({ symbol: "AAPL" }) });
    await act(async () => { render(element); });

    const row = screen.getByText("korean_market").closest("div")!.parentElement!;
    expect(within(row).queryByText("50")).not.toBeInTheDocument();
    expect(within(row).getByText(CONSENSUS.PLACEHOLDER_ABSTAINED)).toBeInTheDocument();
    const cry = screen.getByText("crypto").closest("div")!.parentElement!;
    expect(within(cry).getByText(CONSENSUS.PLACEHOLDER_DEGRADED)).toBeInTheDocument();

    // 카나리아 — 진짜 의견은 그대로 숫자가 나온다
    expect(screen.getByText("80")).toBeInTheDocument();
  });
});

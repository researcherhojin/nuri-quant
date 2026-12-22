// Branch-coverage harness for src/app/strategy/page-view.tsx (StrategyDashboard async Server Component).
// jsdom does not commit nested Suspense children when rendering <Page/>, so we render the
// exported StrategyDashboard directly via `render(await StrategyDashboard())` (gotcha: async SC).
// @/lib/api is mocked because the Server Component fetches via fetchAPI (not global fetch).
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";

const fetchAPI = vi.fn();

vi.mock("@/lib/api", () => ({ fetchAPI: (...a: unknown[]) => fetchAPI(...a) }));

// InteractiveBacktest is a client/lazy component; stub so the equity_curve branch renders deterministically.
vi.mock("@/components/ui/interactive-backtest-lazy", () => ({
  InteractiveBacktestLazy: (props: Record<string, unknown>) => (
    <div data-testid="interactive-backtest" data-metrics={JSON.stringify(props.initialMetrics ?? null)} />
  ),
}));

import { StrategyDashboard } from "@/app/strategy/page-view";

// fetchAPI is called twice in order: [0] /api/strategy/status, [1] /api/backtest.
function mockResponses(status: unknown, bt: unknown) {
  fetchAPI.mockReset();
  fetchAPI.mockImplementation((url: string) => {
    if (url === "/api/strategy/status") return Promise.resolve(status);

    if (url === "/api/backtest") return Promise.resolve(bt);

    return Promise.resolve({});
  });
}

beforeEach(() => cleanup());

/** 손익색 클래스만 뽑는다 — 두 색이 함께 붙는 실수도 잡는다 */
const signColors = (el: Element | null | undefined) => el?.className.match(/text-(emerald|red|foreground)\S*/g);

describe("StrategyDashboard branch coverage", () => {
  // Covers the ||{}, ||[], ??0, ||0 defensive-default arms (lines 75-84, 139-162, 227-231, 251-252)
  // by OMITTING every optional field. status.allocation undefined -> alloc={}; bt.result undefined -> r={};
  // status.actions undefined -> []; status.positions undefined -> []; bt.stress undefined -> [].
  it("renders with fully-empty payloads (all nullish-default arms)", async () => {
    mockResponses({}, {});
    render(await StrategyDashboard());

    // regime?.regime || "unknown" -> UNKNOWN; regime?.confidence != null is false -> empty confidence text.
    expect(screen.getByText("UNKNOWN")).toBeInTheDocument();
    expect(screen.getByText("0 positions open")).toBeInTheDocument();
    // r.total_days || 0  and  r.regime_changes || 0
    expect(screen.getByText("Backtest — 0 days, 0 regime switches")).toBeInTheDocument();
    // (r.total_return||0) === 0 -> no sign, neutral color. "0.0%" 는 여러 칸에 나오므로 라벨로 찾는다.
    const ret = screen.getByText("Return").previousElementSibling;
    expect(ret?.textContent).toBe("0.0%");
    expect(signColors(ret)).toEqual(["text-foreground/80"]);
    // Allocation bar: long/short/cash all 0 -> none of the three divs render.
    expect(screen.queryByText(/^Long /)).not.toBeInTheDocument();
    expect(screen.queryByText(/^Short /)).not.toBeInTheDocument();
    expect(screen.queryByText(/^Cash /)).not.toBeInTheDocument();
    // No actions, no positions, no timing, no equity curve.
    expect(screen.queryByTestId("interactive-backtest")).not.toBeInTheDocument();
  });

  // Covers the truthy / positive / above-SPY arms:
  //  - allocation long/short/cash > 0 (3 alloc bar branches)
  //  - regime.confidence != null  (confidence span)
  //  - r.total_return > 0  (emerald + "+")
  //  - r.sharpe > r.spy_sharpe (emerald)
  //  - actions.length > 0 + a.reason present (optional-chain truthy arm)
  //  - timing present: avg_forward_30/60/90 > 0 (emerald + "+")
  //  - stress strategy_return > spy_return (emerald) + strategy_return > 0 ("+") + protected true ("✓")
  //  - positions present: direction "long" (emerald dot) + return_pct > 0 (emerald + "+")
  //  - equity_curve present + length > 0  -> InteractiveBacktest renders, metrics ?? present-value path
  it("renders positive / above-benchmark / truthy arms", async () => {
    mockResponses(
      {
        regime: { regime: "bull", confidence: 0.82 },
        allocation: { long_pct: 60, short_pct: 25, cash_pct: 15 },
        actions: [{ action: "open_long", ticker: "NVDA", reason: "momentum breakout above 50d MA cross signal" }],
        positions: { positions: [{ ticker: "NVDA", direction: "long", return_pct: 12.34 }] },
      },
      {
        result: {
          total_return: 34.5,
          sharpe: 1.8,
          spy_sharpe: 0.9,
          max_drawdown: -12.4,
          spy_max_drawdown: -28.1,
          win_rate: 0.6,
          spy_total_return: 18.2,
          excess_return: 16.3,
          total_days: 252,
          regime_changes: 7,
          transaction_costs: 1.2,
          equity_curve: [{ date: "2025-01-01", value: 100 }, { date: "2025-01-02", value: 101 }],
        },
        timing: {
          current_regime: "bull",
          avg_forward_30d: 3.1,
          avg_forward_60d: 5.4,
          avg_forward_90d: 8.2,
          pct_to_bull: 0.7,
          pct_to_bear: 0.1,
        },
        stress: [{ name: "2008 GFC", spy_return: -38, strategy_return: 5, protected: true }],
      },
    );
    render(await StrategyDashboard());

    expect(screen.getByText("BULL")).toBeInTheDocument();
    expect(screen.getByText("82% confidence")).toBeInTheDocument();
    expect(screen.getByText("1 positions open")).toBeInTheDocument();
    // alloc bars
    expect(screen.getByText("Long 60%")).toBeInTheDocument();
    expect(screen.getByText("Short 25%")).toBeInTheDocument();
    expect(screen.getByText("Cash 15%")).toBeInTheDocument();
    // total_return > 0 -> emerald + leading "+"
    expect(screen.getByText("+34.5%", { selector: "p.text-emerald-400" })).toBeInTheDocument();
    // sharpe > spy_sharpe -> emerald
    expect(screen.getByText("1.80", { selector: "p.text-emerald-400" })).toBeInTheDocument();
    // action reason slice rendered (optional-chain truthy); reason.slice(0,30) -> first 30 chars
    expect(screen.getByText("momentum breakout above 50d MA")).toBeInTheDocument();
    // timing positive arms
    expect(screen.getByText("+3.1%")).toBeInTheDocument();
    expect(screen.getByText("+5.4%")).toBeInTheDocument();
    expect(screen.getByText("+8.2%")).toBeInTheDocument();
    // stress: strategy_return > spy_return -> emerald, > 0 -> "+", protected -> "✓"
    expect(screen.getByText("+5%", { selector: "span.text-emerald-400" })).toBeInTheDocument();
    expect(screen.getByText("✓")).toBeInTheDocument();
    // position direction long -> emerald dot; return_pct > 0 -> emerald + "+"
    expect(screen.getByText("+12.3%", { selector: "span.text-emerald-400" })).toBeInTheDocument();
    // equity_curve present -> InteractiveBacktest renders w/ metrics (?? truthy-arm values)
    const ib = screen.getByTestId("interactive-backtest");
    expect(ib).toBeInTheDocument();
    expect(ib.getAttribute("data-metrics")).toContain("34.5");
  });

  // Covers negative / below-benchmark / falsy arms not hit above:
  //  - r.total_return < 0 (red + no "+")
  //  - r.sharpe <= r.spy_sharpe (foreground/80)
  //  - timing avg_forward_* < 0 (red + no "+")
  //  - stress strategy_return < spy_return (red) + strategy_return < 0 (no "+") + protected false ("✗")
  //  - positions direction != "long" (red dot) + return_pct < 0 (red)
  it("renders negative / below-benchmark / falsy arms", async () => {
    mockResponses(
      {
        regime: { regime: "bear", confidence: 0.4 },
        positions: { positions: [{ ticker: "TSLA", direction: "short", return_pct: -8.7 }] },
      },
      {
        result: {
          total_return: -5.2,
          sharpe: 0.3,
          spy_sharpe: 1.1,
          spy_total_return: 9.0,
          total_days: 100,
          regime_changes: 3,
        },
        timing: {
          current_regime: "bear",
          avg_forward_30d: -2.5,
          avg_forward_60d: -4.0,
          avg_forward_90d: -6.5,
          pct_to_bull: 0.2,
          pct_to_bear: 0.6,
        },
        stress: [{ name: "COVID crash", spy_return: -30, strategy_return: -34, protected: false }],
      },
    );
    render(await StrategyDashboard());

    // total_return < 0 -> red, no "+"
    expect(screen.getByText("-5.2%", { selector: "p.text-red-400" })).toBeInTheDocument();
    // sharpe <= spy_sharpe -> foreground/80
    expect(screen.getByText("0.30", { selector: "p.text-foreground\\/80" })).toBeInTheDocument();
    // timing negative arms: red + no "+"
    expect(screen.getByText("-2.5%", { selector: "span.text-red-400" })).toBeInTheDocument();
    expect(screen.getByText("-4%", { selector: "span.text-red-400" })).toBeInTheDocument();
    expect(screen.getByText("-6.5%", { selector: "span.text-red-400" })).toBeInTheDocument();
    // stress: strategy_return < spy_return -> red, <0 no "+", not protected -> "✗"
    expect(screen.getByText("-34%", { selector: "span.text-red-400" })).toBeInTheDocument();
    expect(screen.getByText("✗")).toBeInTheDocument();
    // position direction short -> red dot; return_pct < 0 -> red
    expect(screen.getByText("-8.7%", { selector: "span.text-red-400" })).toBeInTheDocument();
  });

  // Covers action with NO reason (a.reason?.slice optional-chain undefined arm) and
  // stress strategy_return == spy_return boundary not strictly needed; also regime undefined entirely
  // (regime?.regime undefined -> "unknown"; regime?.confidence path with regime undefined).
  it("renders action without reason and undefined regime", async () => {
    mockResponses(
      {
        // regime omitted entirely -> regime undefined -> regime?.regime undefined -> "unknown"
        actions: [{ action: "open_short", ticker: "AMD" }], // reason omitted -> a.reason?.slice undefined
      },
      {},
    );
    render(await StrategyDashboard());
    expect(screen.getByText("UNKNOWN")).toBeInTheDocument();
    expect(screen.getByText("AMD")).toBeInTheDocument();
  });

  // Covers the `?? 0` and `|| 0` RIGHT-side (nullish/falsy fallback) arms that the positive
  // test (which supplied every field) never triggers:
  //  - lines 227-232: bt.result.{total_return,sharpe,max_drawdown,win_rate,spy_total_return,excess_return} ?? 0
  //    -> need equity_curve present (to enter the InteractiveBacktest block) but those metric fields OMITTED.
  //  - line 251-252: (p.return_pct || 0) -> a position with return_pct OMITTED so the || 0 fallback fires.
  it("renders InteractiveBacktest metric ?? 0 fallbacks and position return_pct || 0 fallback", async () => {
    mockResponses(
      {
        positions: { positions: [{ ticker: "PLTR", direction: "long" }] }, // return_pct omitted -> || 0
      },
      {
        // equity_curve present so the InteractiveBacktest block renders; metric fields omitted -> ?? 0 each
        result: { equity_curve: [{ date: "2025-01-01", value: 100 }] },
      },
    );
    render(await StrategyDashboard());

    // All six ?? 0 fallbacks -> metrics object is all zeros.
    const ib = screen.getByTestId("interactive-backtest");
    expect(JSON.parse(ib.getAttribute("data-metrics")!)).toEqual({
      total_return: 0,
      sharpe: 0,
      max_drawdown: 0,
      win_rate: 0,
      spy_total_return: 0,
      excess_return: 0,
    });
    // position return_pct || 0 -> "0.0%" in the neutral color
    expect(screen.getByText("0.0%", { selector: "span.text-foreground\\/80" })).toBeInTheDocument();
  });

  // 부호와 손익색은 값을 따라간다. "0.0%" 는 여러 칸에 나오므로 라벨로 칸을 찾는다.
  it.each([
    { spy: 4.6, text: "+4.6%" },
    { spy: -3.2, text: "-3.2%" },
    { spy: 0, text: "0.0%" },
  ])("benchmark return $spy shows as $text", async ({ spy, text }) => {
    mockResponses({}, { result: { total_return: 1.5, spy_total_return: spy } });
    render(await StrategyDashboard());

    expect(screen.getByText("Return").nextElementSibling?.textContent).toBe(`SPY ${text}`);
  });

  // 낙폭은 이익도 손실 판정도 아니다 — 옆 칸 Costs 와 같은 중립색
  it.each([
    { drawdown: 2.5, text: "2.5%" },
    { drawdown: -12.4, text: "-12.4%" },
    { drawdown: 0, text: "0.0%" },
  ])("Max DD $drawdown shows as $text in the neutral color", async ({ drawdown, text }) => {
    mockResponses({}, { result: { max_drawdown: drawdown, transaction_costs: 0.4 } });
    render(await StrategyDashboard());

    const value = screen.getByText("Max DD").previousElementSibling;
    expect(value?.textContent).toBe(text);
    expect(value?.className).toBe(screen.getByText("Costs").previousElementSibling?.className);
    expect(value).toHaveClass("text-foreground/80");
  });

  it.each([
    { spy: 1.37, text: "+1.37%", color: "text-emerald-400" },
    { spy: -33.9, text: "-33.9%", color: "text-red-400" },
    { spy: 0, text: "0%", color: "text-foreground/80" },
  ])("stress SPY return $spy shows as $text in $color", async ({ spy, text, color }) => {
    mockResponses({}, { stress: [{ name: "Made-up window", spy_return: spy, strategy_return: 2, protected: true }] });
    render(await StrategyDashboard());

    const value = screen.getByText("Made-up window").nextElementSibling;
    expect(value?.textContent).toBe(text);
    expect(signColors(value)).toEqual([color]);
  });

  it.each([
    { value: 4.2, text: "+4.2%", color: "text-emerald-400" },
    { value: -4.2, text: "-4.2%", color: "text-red-400" },
    { value: 0, text: "0.0%", color: "text-foreground/80" },
  ])("total return and position return $value show as $text in $color", async ({ value, text, color }) => {
    mockResponses(
      { positions: { positions: [{ ticker: "FAKE", direction: "long", return_pct: value }] } },
      { result: { total_return: value } },
    );
    render(await StrategyDashboard());

    const total = screen.getByText("Return").previousElementSibling;
    expect(total?.textContent).toBe(text);
    expect(signColors(total)).toEqual([color]);

    const position = screen.getByText("FAKE").parentElement?.nextElementSibling;
    expect(position?.textContent).toBe(text);
    expect(signColors(position)).toEqual([color]);
  });

  it.each(["30d", "60d", "90d"])("forward return %s takes its color from the sign, zero is neutral", async (label) => {
    const cases = [
      { value: 1.5, text: "+1.5%", color: "text-emerald-400" },
      { value: -1.5, text: "-1.5%", color: "text-red-400" },
      { value: 0, text: "0%", color: "text-foreground/80" },
    ];

    for (const { value, text, color } of cases) {
      cleanup();
      // 다른 두 칸은 반대 부호로 채워, 옆 칸 값을 잘못 읽으면 실패하게 한다
      const timing = { avg_forward_30d: -value || 9, avg_forward_60d: -value || 9, avg_forward_90d: -value || 9 };
      mockResponses({}, { timing: { ...timing, [`avg_forward_${label}`]: value, pct_to_bull: 0.5, pct_to_bear: 0.5 } });
      render(await StrategyDashboard());

      const cell = screen.getByText(label).previousElementSibling;
      expect(cell?.textContent).toBe(text);
      expect(signColors(cell)).toEqual([color]);
    }
  });

  // 부호 = 전략 자체 수익률, 색 = SPY 대비 우열. 둘은 서로 다를 수 있다.
  it.each([
    { strategy: 2, spy: 5, text: "+2%", color: "text-red-400" },
    { strategy: -2, spy: -5, text: "-2%", color: "text-emerald-400" },
    { strategy: 0, spy: -5, text: "0%", color: "text-emerald-400" },
    { strategy: -5, spy: -5, text: "-5%", color: "text-foreground/80" },
  ])("stress strategy $strategy vs SPY $spy shows as $text in $color", async ({ strategy, spy, text, color }) => {
    mockResponses({}, { stress: [{ name: "Made-up window", spy_return: spy, strategy_return: strategy, protected: true }] });
    render(await StrategyDashboard());

    const value = screen.getByText("Made-up window").nextElementSibling?.nextElementSibling;
    expect(value?.textContent).toBe(text);
    expect(signColors(value)).toEqual([color]);
  });

  // /api/backtest 는 유의성 검정을 실행하지도 반환하지도 않는다 — 검정 결과처럼 읽히는 고정 문구를 두지 않는다
  it.each([
    { name: "with crisis windows", stress: [{ name: "Made-up window", spy_return: -5, strategy_return: -2, protected: true }] },
    { name: "without crisis windows", stress: [] },
  ])("claims no significance test the API does not return, $name", async ({ stress }) => {
    mockResponses({}, { stress });
    const { container } = render(await StrategyDashboard());

    expect(screen.getByText("Crisis Protection")).toBeInTheDocument();
    expect(screen.queryAllByText("Made-up window")).toHaveLength(stress.length);
    expect(container.textContent).not.toMatch(/monte\s*carlo|percentile|\bp\s*[<=]\s*0?\.\d/i);
  });
});

import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ClientTable } from "@/components/ui/client-table";
import { EXCESS_WIN_RATE } from "@/lib/strings";

// DataTable is a client component used by ClientTable
// We don't mock it — we test the integrated output

describe("ClientTable", () => {
  // ─── Variant: scorecard ────────────────────────────────
  it("renders scorecard variant with columns", () => {
    const data = [
      { signal_id: "rsi_oversold", total_trades: 50, win_rate: 0.65, profit_factor: 2.1, avg_return: 3.5 },
      { signal_id: "macd_golden", total_trades: 30, win_rate: 0.55, profit_factor: 1.5, avg_return: 2.0 },
    ];

    render(<ClientTable variant="scorecard" data={data} />);
    expect(screen.getByText("Signal")).toBeInTheDocument();
    expect(screen.getByText("Trades")).toBeInTheDocument();
    expect(screen.getByText("Win Rate")).toBeInTheDocument();
    expect(screen.getByText("PF")).toBeInTheDocument();
    expect(screen.getByText("rsi_oversold")).toBeInTheDocument();
    expect(screen.getByText("macd_golden")).toBeInTheDocument();
  });

  it("renders scorecard trade counts", () => {
    const data = [
      { signal_id: "rsi_oversold", total_trades: 50, win_rate: 0.65, profit_factor: 2.1, avg_return: 3.5 },
    ];

    render(<ClientTable variant="scorecard" data={data} />);
    expect(screen.getByText("50")).toBeInTheDocument();
  });

  it("renders dash for null/undefined win_rate, profit_factor, and avg_return in scorecard", () => {
    const data = [
      { signal_id: "rsi_oversold", total_trades: 0, win_rate: null, profit_factor: null, avg_return: undefined },
    ];

    render(<ClientTable variant="scorecard" data={data} />);
    expect(screen.getAllByText("—")).toHaveLength(5);
    expect(screen.queryByText("null")).not.toBeInTheDocument();
    expect(screen.queryByText("0.0%")).not.toBeInTheDocument();
  });

  it("scorecard excess win rate: value in %p with its own trade and entry-day counts", () => {
    const stats = (excess_win_rate: number | null, baseline_trades: number | null, entry_dates: number | null) =>
      ({ excess_win_rate, baseline_trades, entry_dates });

    const row = { total_trades: 900, win_rate: 0.6, profit_factor: 1.5, avg_return: 1 };

    render(<ClientTable variant="scorecard" data={[
      { ...row, signal_id: "a", excess_all_time: stats(0.031, 1812, 240), excess_recent_90d: { ...stats(-0.0464, 64, 31), small_sample: false } },
      { ...row, signal_id: "b", excess_all_time: stats(0, 90, 40), excess_recent_90d: { ...stats(0.125, 12, 6), small_sample: true } },
      { ...row, signal_id: "c", excess_all_time: stats(-0.0004, 90, null), excess_recent_90d: { ...stats(null, 0, 0), small_sample: true } },
      { ...row, signal_id: "d", excess_all_time: stats(null, null, null), excess_recent_90d: { ...stats(null, null, null), small_sample: null } },
    ]} />);

    const cells = screen.getAllByRole("row").slice(1).map((r) => [r.children[1], r.children[5], r.children[6]]);
    expect(cells.map((c) => c.map((el) => el.textContent))).toEqual([
      ["900", "+3.1%p 1,812건·240일", "-4.6%p 64건·31일"],
      ["900", "0.0%p 90건·40일", `+12.5%p 12건·6일 ${EXCESS_WIN_RATE.SMALL_SAMPLE}`],
      ["900", "0.0%p 90건·—일", `— 0건·0일 ${EXCESS_WIN_RATE.SMALL_SAMPLE}`],
      ["900", "—", "—"],
    ]);

    // 표본이 적은 값은 방향 색을 쓰지 않는다
    const color = (el: Element) => el.querySelector("span > span")?.className;
    expect([color(cells[0][1]), color(cells[0][2]), color(cells[1][2])]).toEqual(["text-emerald-400", "text-red-400", "text-muted-foreground"]);
  });

  it("scorecard excess headers name the random-entry comparison, not the market", () => {
    render(<ClientTable variant="scorecard" data={[]} />);
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent);
    expect(headers.slice(-2)).toEqual(["초과 승률(무작위 진입 대비) · 전체", "초과 승률(무작위 진입 대비) · 최근 90일"]);
  });

  // ─── Variant: drift ─────────────────────────────────────
  it("renders drift variant columns", () => {
    const data = [
      { signal_id: "rsi_oversold", status: "stable", all_time_wr: 0.65, recent_wr: 0.6, drift_pct: -5 },
    ];

    render(<ClientTable variant="drift" data={data} />);
    expect(screen.getByText("Signal")).toBeInTheDocument();
    expect(screen.getByText("Status")).toBeInTheDocument();
    expect(screen.getByText("All-time WR")).toBeInTheDocument();
    expect(screen.getByText("Recent WR")).toBeInTheDocument();
    expect(screen.getByText("Drift")).toBeInTheDocument();
  });

  it("renders drift data with percentages", () => {
    const data = [
      { signal_id: "rsi_oversold", status: "degrading", all_time_wr: 0.65, recent_wr: 0.45, drift_pct: -20 },
    ];

    render(<ClientTable variant="drift" data={data} />);
    expect(screen.getByText("rsi_oversold")).toBeInTheDocument();
    expect(screen.getByText("degrading")).toBeInTheDocument();
  });

  it("drift win rates: 0-1 ratios show as percentages, a missing one as the empty mark", () => {
    render(<ClientTable variant="drift" data={[
      { signal_id: "rsi_oversold", status: "stable", all_time_wr: 0.5, recent_wr: 0.473, drift_pct: -5.4, all_time_excess: null },
      { signal_id: "macd_golden", status: "stable", all_time_wr: 0, recent_wr: 1, drift_pct: 0, all_time_excess: 0 },
      { signal_id: "gap_up", status: "stable", all_time_wr: null, recent_wr: undefined, drift_pct: 0, all_time_excess: null },
    ]} />);

    const winRates = screen.getAllByRole("row").slice(1).map((row) => [2, 3].map((i) => row.children[i].textContent));
    expect(winRates).toEqual([["50.0%", "47.3%"], ["0.0%", "100.0%"], ["—", "—"]]);
  });

  // 승률은 수익률이 아니다: 부호와 손익색은 수익률·승률 차이에만 쓴다
  it.each([
    { ratio: 0.55, text: "55.0%" },
    { ratio: 0.3, text: "30.0%" },
    { ratio: 0, text: "0.0%" },
    { ratio: 1, text: "100.0%" },
  ])("absolute win rate $ratio shows as $text without a sign or gain/loss color", ({ ratio, text }) => {
    const { unmount } = render(<ClientTable variant="scorecard" data={[
      { signal_id: "rsi_oversold", total_trades: 50, win_rate: ratio, profit_factor: 1.5, avg_return: 3.2 },
    ]} />);

    const scorecard = screen.getAllByRole("cell");
    const winRates = [scorecard[2]];
    expect(scorecard[4].textContent).toBe("+3.2%");
    expect(scorecard[4].firstElementChild).toHaveClass("text-emerald-400");
    unmount();

    render(<ClientTable variant="drift" data={[
      { signal_id: "rsi_oversold", status: "improving", all_time_wr: ratio, recent_wr: ratio, drift_pct: 8.4, all_time_excess: 2.1 },
    ]} />);
    winRates.push(...screen.getAllByRole("cell").slice(2, 4));

    expect(winRates.map((c) => c.textContent)).toEqual([text, text, text]);

    for (const cell of winRates) expect(cell.innerHTML).not.toMatch(/emerald|green|red/);
  });

  // drift_pct 단위: 기준선 있는 스냅샷 %p · 옛 스냅샷 % · 기준선 없는 판정 보류는 측정값 없음
  it.each([
    { name: "new snapshot, positive", status: "improving", all_time_excess: 2.1, drift_pct: 8.4, text: "+8.4%p", color: "text-emerald-400" },
    { name: "new snapshot, negative", status: "critical", all_time_excess: -21.9, drift_pct: -16.5, text: "-16.5%p", color: "text-red-400" },
    { name: "new snapshot, measured zero", status: "stable", all_time_excess: 3.2, drift_pct: 0, text: "0.0%p", color: "text-muted-foreground" },
    { name: "new snapshot, zero excess", status: "stable", all_time_excess: 0, drift_pct: -1.2, text: "-1.2%p", color: "text-red-400" },
    { name: "new snapshot below the sample floor", status: "insufficient", all_time_excess: 1.5, drift_pct: -4.3, text: "-4.3%p", color: "text-red-400" },
    { name: "old snapshot, positive", status: "improving", all_time_excess: null, drift_pct: 18.2, text: "+18.2%", color: "text-emerald-400" },
    { name: "old snapshot, negative", status: "critical", all_time_excess: null, drift_pct: -33.3, text: "-33.3%", color: "text-red-400" },
    { name: "new snapshot without a baseline", status: "insufficient", all_time_excess: null, drift_pct: 0, text: "—", color: "text-muted-foreground" },
  ])("drift unit: $name shows $text", ({ status, all_time_excess, drift_pct, text, color }) => {
    render(<ClientTable variant="drift" data={[
      { signal_id: "rsi_oversold", status, all_time_wr: 0.5, recent_wr: 0.5, drift_pct, all_time_excess },
    ]} />);

    const cell = screen.getAllByRole("cell").at(-1);
    expect(cell?.textContent).toBe(text);
    expect(cell?.firstElementChild).toHaveClass(color);
  });

  // ─── Variant: scanner ──────────────────────────────────────
  it("renders scanner variant columns with agent fields (#1219)", () => {
    const data = [
      { ticker: "TSLA", price: 250.0, change_1d: 2.5, change_5d: -1.3, rsi: 45, signal: "bounce", score: 85,
        agent_action: "BUY", agent_confidence: 72, approved: true, reason: null },
    ];

    render(<ClientTable variant="scanner" data={data} />);
    expect(screen.getByText("Ticker")).toBeInTheDocument();
    expect(screen.getByText("Price")).toBeInTheDocument();
    expect(screen.getByText("1D")).toBeInTheDocument();
    expect(screen.getByText("RSI")).toBeInTheDocument();
    expect(screen.getByText("Agent")).toBeInTheDocument();
    expect(screen.getByText("TSLA")).toBeInTheDocument();
    expect(screen.getAllByText("승인").length).toBeGreaterThan(0); // 헤더 + 태그
  });

  // ─── Variant: targets ───────────────────────────────────
  it("renders targets variant columns", () => {
    const data = [
      {
        ticker: "NVDA",
        stock_type: "growth",
        current_price: 168.0,
        stop_loss: 156.24,
        target_1: 201.6,
        target_2: 235.2,
        analyst_target: 273.0,
        take_profit_triggered: null,
        trailing_stop_triggered: false,
        take_profit_sell_pct: 0,
      },
    ];

    render(<ClientTable variant="targets" data={data} />);
    expect(screen.getByText("Ticker")).toBeInTheDocument();
    expect(screen.getByText("Type")).toBeInTheDocument();
    // Korean labels
    expect(screen.getByText(/현재가/)).toBeInTheDocument();
    expect(screen.getByText(/손절가/)).toBeInTheDocument();
    expect(screen.getByText(/1차 익절/)).toBeInTheDocument();
    expect(screen.getByText(/2차 익절/)).toBeInTheDocument();
    expect(screen.getByText("NVDA")).toBeInTheDocument();
  });

  // ─── Variant: advisor ───────────────────────────────────
  it("renders advisor variant columns", () => {
    const data = [
      {
        priority: 1,
        ticker: "TSLA",
        severity: "critical",
        action: "SELL_ALL",
        sell_shares: 33,
        sell_value_usd: 8250,
        reason: "Stop loss triggered",
      },
    ];

    render(<ClientTable variant="advisor" data={data} />);
    expect(screen.getByText("Ticker")).toBeInTheDocument();
    expect(screen.getByText(/심각도/)).toBeInTheDocument();
    expect(screen.getByText(/조치/)).toBeInTheDocument();
    expect(screen.getByText("TSLA")).toBeInTheDocument();
    expect(screen.getByText(/전량 매도/)).toBeInTheDocument();
  });

  // ─── Unknown variant ────────────────────────────────────
  it("shows error message for unknown variant", () => {
    render(<ClientTable variant="nonexistent" data={[]} />);
    expect(screen.getByText("Unknown variant: nonexistent")).toBeInTheDocument();
  });

  // ─── Empty data ──────────────────────────────────────────
  it("renders empty table when data is empty", () => {
    const { container } = render(<ClientTable variant="scorecard" data={[]} />);
    const tbody = container.querySelector("tbody");
    expect(tbody).not.toBeNull();
    expect(tbody!.children).toHaveLength(0);
  });

  // ─── Title ──────────────────────────────────────────────
  it("renders title when provided", () => {
    render(<ClientTable variant="scorecard" data={[]} title="Signal Scorecard" />);
    expect(screen.getByText("Signal Scorecard")).toBeInTheDocument();
  });

  it("does not render title when not provided", () => {
    render(<ClientTable variant="scorecard" data={[]} />);
    // No title text should be present (no p element with title class)
    const titleElements = document.querySelectorAll("p.text-xs.text-muted-foreground.mb-3");
    expect(titleElements).toHaveLength(0);
  });

  // ─── Compact mode ──────────────────────────────────────
  it("passes compact prop to DataTable", () => {
    const data = [
      { signal_id: "rsi_oversold", total_trades: 50, win_rate: 0.65, profit_factor: 2.1, avg_return: 3.5 },
    ];

    const { container } = render(<ClientTable variant="scorecard" data={data} compact />);
    const table = container.querySelector("table");
    expect(table!.className).toContain("text-xs");
  });

  // ─── Variant: scanner — union 특유의 null 필드 처리 (#1219) ──
  it("scanner variant dashes null fields and titles rejection reasons", () => {
    const data = [
      // 스윙 전용 행: 모멘텀 필드 null, 미승인 + 사유 title
      { ticker: "AAPL", price: 230.0, change_1d: null, change_5d: null, rsi: null, signal: "pullback", score: 60,
        agent_action: "HOLD", agent_confidence: 45, approved: false, reason: "Low conf" },
      // 스캔 전용 행: 에이전트 필드 null → 승인 컬럼 —
      { ticker: "MSFT", price: 480.0, change_1d: 1.2, change_5d: 3.4, rsi: 52, signal: "momentum", score: 70,
        agent_action: null, agent_confidence: null, approved: null, reason: null },
    ];

    render(<ClientTable variant="scanner" data={data} />);
    const rejected = screen.getByText("미승인");
    expect(rejected).toHaveAttribute("title", "Low conf");
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(5); // null 필드 전부 —
  });

  it("scanner variant renders 미승인 without title when reason is null", () => {
    const data = [
      { ticker: "INTC", price: 30.0, change_1d: 0.5, change_5d: 1.0, rsi: 40, signal: "bounce", score: 50,
        agent_action: "HOLD", agent_confidence: 30, approved: false, reason: null },
    ];

    render(<ClientTable variant="scanner" data={data} />);
    expect(screen.getByText("미승인")).not.toHaveAttribute("title");
  });

  // ─── Targets row highlighting ──────────────────────────
  it("highlights target_1 row with emerald background", () => {
    const data = [{
      ticker: "AAPL", stock_type: "value", current_price: 195, stop_loss: 171, target_1: 218.5,
      target_2: 247, analyst_target: 220, take_profit_triggered: "target_1", take_profit_sell_pct: 50,
      trailing_stop_triggered: false,
    }];

    const { container } = render(<ClientTable variant="targets" data={data} />);
    expect(container.querySelector("tbody tr")!.className).toContain("bg-emerald-500/8");
  });

  it("highlights target_2 row with amber background", () => {
    const data = [{
      ticker: "NVDA", stock_type: "growth", current_price: 240, stop_loss: 156, target_1: 198,
      target_2: 235.2, analyst_target: 273, take_profit_triggered: "target_2", take_profit_sell_pct: 25,
      trailing_stop_triggered: false,
    }];

    const { container } = render(<ClientTable variant="targets" data={data} />);
    expect(container.querySelector("tbody tr")!.className).toContain("bg-amber-500/8");
  });

  it("highlights trailing stop row with red background", () => {
    const data = [{
      ticker: "TSLA", stock_type: "growth", current_price: 250, stop_loss: 260, target_1: 336,
      target_2: 392, analyst_target: null, take_profit_triggered: null, take_profit_sell_pct: 0,
      trailing_stop_triggered: true,
    }];

    const { container } = render(<ClientTable variant="targets" data={data} />);
    expect(container.querySelector("tbody tr")!.className).toContain("bg-red-500/8");
  });

  it("does not highlight row when no signals triggered", () => {
    const data = [{
      ticker: "NVDA", stock_type: "growth", current_price: 168, stop_loss: 156, target_1: 201.6,
      target_2: 235.2, analyst_target: 273, take_profit_triggered: null, take_profit_sell_pct: 0,
      trailing_stop_triggered: false,
    }];

    const { container } = render(<ClientTable variant="targets" data={data} />);
    const cls = container.querySelector("tbody tr")!.className;
    expect(cls).not.toContain("bg-emerald");
    expect(cls).not.toContain("bg-amber");
    expect(cls).not.toContain("bg-red-500/8");
  });

  // ─── Advisor priority badge ────────────────────────────
  it("renders priority 1 with red badge", () => {
    const data = [{ priority: 1, ticker: "TSLA", severity: "critical", action: "SELL_ALL", sell_shares: 33, sell_value_usd: 8250, reason: "Stop loss" }];
    const { container } = render(<ClientTable variant="advisor" data={data} />);
    const badge = container.querySelector("tbody tr td span.rounded-full");
    expect(badge).not.toBeNull();
    expect(badge!.textContent).toBe("1");
    expect(badge!.className).toContain("text-red-400");
  });

  it("renders priority 2 with amber badge", () => {
    const data = [{ priority: 2, ticker: "NVDA", severity: "high", action: "REDUCE", sell_shares: 5, sell_value_usd: 840, reason: "Position limit" }];
    const { container } = render(<ClientTable variant="advisor" data={data} />);
    const badge = container.querySelector("tbody tr td span.rounded-full");
    expect(badge!.textContent).toBe("2");
    expect(badge!.className).toContain("text-amber-400");
  });

  it("renders priority 3+ with muted badge", () => {
    const data = [{ priority: 3, ticker: "AAPL", severity: "medium", action: "REDUCE", sell_shares: 2, sell_value_usd: 390, reason: "Sector limit" }];
    const { container } = render(<ClientTable variant="advisor" data={data} />);
    const badge = container.querySelector("tbody tr td span.rounded-full");
    expect(badge!.textContent).toBe("3");
    expect(badge!.className).toContain("text-muted-foreground");
  });
});

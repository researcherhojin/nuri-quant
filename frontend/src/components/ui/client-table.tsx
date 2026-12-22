"use client";
/* eslint-disable @typescript-eslint/no-explicit-any */

/**
 * ClientTable — Server Component에서 안전하게 사용할 수 있는 DataTable 래퍼.
 *
 * Next.js 16에서 Server Component → Client Component로 함수(render)를 넘길 수 없으므로,
 * 이 컴포넌트가 render 로직을 내장하고 Server Component에서는 데이터만 넘긴다.
 *
 * 사용법:
 *   <ClientTable variant="scorecard" data={data} />
 */
import { DataTable, type Column } from "./data-table";
import { ExcessWinRate, type ExcessStats } from "./excess-win-rate";
import { StatusBadge } from "./status-badge";
import { formatMoney } from "@/lib/format";
import { EXCESS_WIN_RATE } from "@/lib/strings";
import { isNumber } from "@/lib/types";
import { lookup } from "@/lib/utils";

interface Props {
  variant: string;
  data: any[];
  compact?: boolean;
  title?: string;
}

// 공통 렌더러
const ticker = (v: string) => <span className="font-medium">{v}</span>;

const dim = (v: any) => <span className="text-muted-foreground text-xs">{String(v ?? "—")}</span>;

const signed = (v: number | null | undefined, unit: "%" | "%p") => {
  if (v == null) return dim("—");
  const isNum = isNumber(v);

  return (
    <span className={isNum && v > 0 ? "text-emerald-400" : isNum && v < 0 ? "text-red-400" : "text-muted-foreground"}>
      {isNum && v > 0 ? "+" : ""}{isNum ? v.toFixed(1) : String(v)}{unit}
    </span>
  );
};

// DataTable 이 render(value, row) 로 부르므로 인자는 하나만 받는다 — 둘째 인자를 두면 row 가 단위로 들어간다.
const pct = (v: number | null | undefined) => signed(v, "%");

// 승률은 API 가 0-1 비율로 준다. 수익률이 아니므로 부호와 손익색을 붙이지 않는다 — 둘은 승률의 차이(drift·초과 승률)에만 쓴다.
const winRate = (v: number | null | undefined) => (isNumber(v) ? `${(v * 100).toFixed(1)}%` : dim("—"));

// drift_pct 의 단위는 스냅샷에 따라 다르다: 기준선이 있으면 초과 승률의 변화(%p), 기준선 열이 없는
// 옛 스냅샷은 상대 변화(%). 기준선 없이 판정 보류된 행의 0.0 은 측정값이 아니라 자리표시자다.
const drift = (v: number | null | undefined, row: { all_time_excess?: number | null; status?: string }) => {
  if (isNumber(row.all_time_excess)) return signed(v, "%p");

  return row.status === "insufficient" ? dim("—") : pct(v);
};

const num = (v: number | null | undefined) => (v == null ? "—" : isNumber(v) ? v.toFixed(1) : String(v));

const excess = (v: ExcessStats | null | undefined) => <ExcessWinRate stats={v} />;

const badge = (v: string) => <StatusBadge status={v} size="sm" />;

const badgeMd = (v: string) => <StatusBadge status={v} size="md" />;

const money = (v: number) => <span className="text-emerald-400">${v?.toLocaleString(undefined, { maximumFractionDigits: 0 })}</span>;

// 통화는 티커로 판정 (#1197) — 이전의 `v > 10000` 휴리스틱은 ₩8,145 종목을 $ 로,
// $10,000 초과 미국 종목을 ₩ 로 표기했다. row 가 없는 호출은 USD 로 남는다.
const price = (v: number, row?: { ticker?: string }) => {
  if (!v) return <span className="text-faint">—</span>;

  return <span>{formatMoney(v, { ticker: row?.ticker })}</span>;
};

// === 변형별 컬럼 정의 ===
const VARIANTS = {
  scorecard: [
    { key: "signal_id", label: "Signal", render: (v: string) => <StatusBadge status={v} size="sm" /> },
    { key: "total_trades", label: "Trades", align: "right" },
    { key: "win_rate", label: "Win Rate", align: "right", render: winRate },
    { key: "profit_factor", label: "PF", align: "right", render: num },
    { key: "avg_return", label: "Avg Return", align: "right", render: pct },
    { key: "excess_all_time", label: EXCESS_WIN_RATE.COL_ALL_TIME, align: "right", render: excess },
    { key: "excess_recent_90d", label: EXCESS_WIN_RATE.COL_RECENT, align: "right", render: excess },
  ],
  // #1219: scan/swing 두 변형이 같은 스캔의 중복 뷰였다 — union 병합 단일 변형.
  // 병합 특성상 어느 쪽에도 없는 필드가 있어 렌더러는 전부 null 허용 (—).
  scanner: [
    { key: "ticker", label: "Ticker", render: ticker },
    { key: "price", label: "Price", align: "right", render: price },
    { key: "change_1d", label: "1D", align: "right", render: (v: number | null) => (v == null ? dim("—") : pct(v)) },
    { key: "change_5d", label: "5D", align: "right", render: (v: number | null) => (v == null ? dim("—") : pct(v)) },
    { key: "rsi", label: "RSI", align: "right", render: (v: number | null) => (v == null ? dim("—") : num(v)) },
    { key: "signal", label: "Signal", render: (v: string | null) => (v ? badge(v) : dim("—")) },
    { key: "score", label: "Score", align: "right", render: (v: number | null) => (v == null ? dim("—") : String(v)) },
    { key: "agent_action", label: "Agent", align: "center", render: (v: string | null) => (v ? badgeMd(v) : dim("—")) },
    { key: "agent_confidence", label: "Conf", align: "right", render: (v: number | null) => (v == null ? dim("—") : String(v)) },
    { key: "approved", label: "승인", align: "center", render: (v: boolean | null, row: { reason?: string | null }) =>
      v === null ? dim("—") : v
        ? <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded-sm bg-emerald-500/15 text-emerald-400">승인</span>
        : <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded-sm bg-zinc-700/40 text-zinc-400" title={row.reason ?? undefined}>미승인</span> },
  ],
  gate: [
    { key: "description", label: "Condition" },
    { key: "phase", label: "Phase", align: "center", render: badge },
    { key: "passed", label: "Status", align: "center", render: (v: boolean) => v
      ? <span className="text-emerald-400">✓</span>
      : <span className="text-red-400">✕</span> },
    { key: "detail", label: "Detail", render: dim },
  ],
  conflicts: [
    { key: "ticker", label: "Ticker", render: ticker },
    { key: "conflict_type", label: "Type", render: badge },
    { key: "severity", label: "Severity", align: "center", render: badgeMd },
    { key: "buy_signals", label: "BUY Signals", render: (v: string[]) => dim(v?.join(", ")) },
    { key: "sell_signals", label: "SELL Signals", render: (v: string[]) => dim(v?.join(", ")) },
  ],
  drift: [
    { key: "signal_id", label: "Signal", render: badge },
    { key: "status", label: "Status", align: "center", render: badgeMd },
    { key: "all_time_wr", label: "All-time WR", align: "right", render: winRate },
    { key: "recent_wr", label: "Recent WR", align: "right", render: winRate },
    { key: "drift_pct", label: "Drift", align: "right", render: drift },
  ],
  rebalance: [
    { key: "ticker", label: "Ticker", render: ticker },
    { key: "sector", label: "Sector", render: dim },
    { key: "action", label: "Action", align: "center", render: badgeMd },
    { key: "current_weight", label: "Current %", align: "right", render: (v: number) => `${v?.toFixed(1)}%` },
    { key: "target_weight", label: "Target %", align: "right", render: (v: number) => `${v?.toFixed(1)}%` },
    { key: "signals", label: "Signals", render: (v: string[]) => dim(v?.join(", ")) },
  ],
  targets: [
    { key: "ticker", label: "Ticker", render: ticker },
    { key: "stock_type", label: "Type", align: "center", render: (v: string) => badge(v === "growth" ? "momentum" : "HOLD") },
    { key: "current_price", label: "현재가", align: "right", render: price },
    { key: "stop_loss", label: "손절가", align: "right", render: (v: number, row: any) => <span className="text-red-400">{price(v, row)}</span> },
    { key: "target_1", label: "1차 익절", align: "right", render: (v: number, row: any) => <span className="text-emerald-400">{price(v, row)}</span> },
    { key: "target_2", label: "2차 익절", align: "right", render: (v: number, row: any) => <span className="text-emerald-400">{price(v, row)}</span> },
    { key: "analyst_target", label: "목표가", align: "right", render: (v: number, row: any) => v ? <span className="text-blue-400">{price(v, row)}</span> : dim("—") },
    { key: "take_profit_triggered", label: "시그널", align: "center", render: (_v: string | null, row: any) => {
      if (row.trailing_stop_triggered) return <span className="text-red-400 text-[10px] font-medium">TRAIL STOP</span>;

      if (_v === "target_2") return <span className="text-amber-400 text-[10px] font-medium">TP2 ({row.take_profit_sell_pct}%)</span>;

      if (_v === "target_1") return <span className="text-emerald-400 text-[10px] font-medium">TP1 ({row.take_profit_sell_pct}%)</span>;

      return dim("—");
    }},
  ],
  advisor: [
    { key: "priority", label: "#", align: "center", render: (v: number) => {
      const color = v === 1 ? "bg-red-500/20 text-red-400 border-red-500/30"
                   : v === 2 ? "bg-amber-500/20 text-amber-400 border-amber-500/30"
                   : "bg-zinc-500/20 text-muted-foreground border-zinc-500/30";

      // design-review F-004: 무설명 숫자 칩 — 의미를 tooltip 으로
      return <span title={`매도 우선순위 ${v} (낮을수록 먼저)`} className={`inline-flex items-center justify-center size-5 rounded-full border text-[10px] font-medium ${color}`}>{v}</span>;
    }},
    { key: "ticker", label: "Ticker", render: ticker },
    // design-review F-004: "심각도" 헤더 아래 액션 배지(SELL/REDUCE)를 그리던 헤더-값
    // 불일치 수정 — 심각도는 심각도 값으로 그린다 (조치는 옆의 조치 컬럼 소관)
    { key: "severity", label: "심각도", align: "center", render: (v: string) => {
      const cls = v === "critical" ? "bg-red-500/20 text-red-400 border-red-500/30"
                : v === "high" ? "bg-amber-500/20 text-amber-400 border-amber-500/30"
                : "bg-zinc-500/20 text-muted-foreground border-zinc-500/30";

      return <span className={`inline-block px-1.5 py-0.5 rounded-sm border text-[10px] font-bold uppercase ${cls}`}>{v}</span>;
    }},
    { key: "action", label: "조치", align: "center", render: (v: string) => <span className={v === "SELL_ALL" ? "text-red-400 font-medium" : "text-amber-400"}>{v === "SELL_ALL" ? "전량 매도" : "일부 매도"}</span> },
    { key: "sell_shares", label: "수량", align: "right", render: (v: number) => `${v}주` },
    { key: "sell_value_usd", label: "회수", align: "right", render: money },
    { key: "reason", label: "사유", render: dim },
  ],
} satisfies Record<string, Column[]>;

// === 변형별 행 스타일 ===
const ROW_CLASSNAMES = {
  targets: (row) => {
    if (row.trailing_stop_triggered) return "bg-red-500/8";

    if (row.take_profit_triggered === "target_2") return "bg-amber-500/8";

    if (row.take_profit_triggered === "target_1") return "bg-emerald-500/8";

    return "";
  },
} satisfies Record<string, (row: any) => string>;

export function ClientTable({ variant, data, compact, title }: Props) {
  const columns = lookup(VARIANTS, variant);

  if (!columns) return <p className="text-red-400 text-sm">Unknown variant: {variant}</p>;

  return (
    <>
      {title && <p className="text-xs text-muted-foreground mb-3">{title}</p>}
      <DataTable columns={columns} data={data} compact={compact} rowClassName={lookup(ROW_CLASSNAMES, variant)} />
    </>
  );
}

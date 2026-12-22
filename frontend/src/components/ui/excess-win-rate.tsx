/**
 * ExcessWinRate — 초과 승률(무작위 진입 대비)과 표본 크기.
 *
 * API 는 0-1 비율을 주고 화면은 %p 로 쓴다. 표본 적음 판정(small_sample)은 백엔드가 한다 — 하한을 여기에 복사하지 않는다.
 * "use client" 를 붙이지 않는다: Server Component(Explore)와 Client Component(ClientTable)가 함께 쓴다.
 */
import { EXCESS_WIN_RATE } from "@/lib/strings";

export interface ExcessStats {
  excess_win_rate: number | null;
  baseline_trades: number | null;
  entry_dates: number | null;
  small_sample?: boolean | null;
}

export function ExcessWinRate({ stats }: { stats?: ExcessStats | null }) {
  // 기준선을 계산하지 않은 스냅샷이면 표본 크기도 없다
  if (stats?.baseline_trades == null) return <span className="text-muted-foreground">—</span>;

  const pp = stats.excess_win_rate == null ? null : Math.round(stats.excess_win_rate * 1000) / 10;

  const color = pp == null || pp === 0 || stats.small_sample
    ? "text-muted-foreground"
    : pp > 0 ? "text-emerald-400" : "text-red-400";

  return (
    <span className="whitespace-nowrap tabular-nums">
      <span className={color}>{pp == null ? "—" : `${pp > 0 ? "+" : ""}${pp.toFixed(1)}%p`}</span>
      {" "}
      <span className="text-[10px] text-muted-foreground">
        {stats.baseline_trades.toLocaleString()}건·{stats.entry_dates?.toLocaleString() ?? "—"}일
      </span>
      {stats.small_sample && <span className="text-[10px] text-amber-400"> {EXCESS_WIN_RATE.SMALL_SAMPLE}</span>}
    </span>
  );
}

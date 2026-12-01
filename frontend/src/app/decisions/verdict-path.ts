import { z } from "zod";
import { isString, type JsonValue } from "@/lib/types";

// #1257: 판정 경로 파생 — "왜 이 판정·이 확신도인가" 를 재구성하는 순수 헬퍼.
// 정본은 백엔드 scoring_detail(final_action_source, #1256 부터 persist)이고,
// 그 이전 387행은 reasoning 프리픽스 파싱으로 fallback 한다.

// 필드 하나가 깨져도 레코드 전체를 버리지 않는다 (.catch) — 객체면 통과시키던 이전 관용과 같다.
export const ScoringDetailSchema = z.object({
  final_action_source: z.string().optional().catch(undefined),
  degraded_agents: z.array(z.string()).optional().catch(undefined),
  /** 정상 실행됐으나 의견을 내지 않은 에이전트 (#1436) — degraded 와 원인·가중치 취급이 다르다. */
  abstained_agents: z.array(z.string()).optional().catch(undefined),
  panel_coverage: z.number().optional().catch(undefined),
  risk_veto_fired: z.boolean().optional().catch(undefined),
  penalty_applied: z.boolean().optional().catch(undefined),
  pre_penalty_action: z.string().optional().catch(undefined),
});

export type ScoringDetail = z.infer<typeof ScoringDetailSchema>;

// 백엔드 scoring.py 가 veto 발동 시 reasoning 앞에 붙이는 고정 프리픽스 —
// scoring_detail 이 없는 과거 행의 유일한 판정 소스 신호.
export const VETO_REASONING_PREFIX = "리스크 에이전트 거부권 발동";

// "unknown" — 백엔드가 새 메커니즘을 추가했을 때 weighted_sum 으로
// 조용히 오표기하지 않기 위한 정직한 fallback (codex ship review P2).
export type ActionSource = "risk_veto" | "divergence_penalty" | "weighted_sum" | "no_valid_votes" | "unknown";

// scoring_detail 은 SELECT * 경유라 JSON 문자열로 도착한다 — 안전 파싱.
export function parseScoringDetail(raw: JsonValue): ScoringDetail | null {
  let value = raw;

  if (isString(raw)) {
    try {
      value = JSON.parse(raw);
    } catch {
      return null;
    }
  }

  const parsed = ScoringDetailSchema.safeParse(value);

  return parsed.success ? parsed.data : null;
}

// 판정 소스 파생. scoring_detail 우선, 과거 행(소스 필드 부재)은 reasoning 프리픽스
// fallback → weighted_sum. 소스 필드가 **있는데 모르는 값**이면 "unknown" — 새 메커니즘을
// 가중 합의로 둔갑시키지 않는다.
export function deriveActionSource(sd: ScoringDetail | null, reasoning: string | null): ActionSource {
  const src = sd?.final_action_source;

  if (src === "risk_veto" || src === "divergence_penalty" || src === "weighted_sum" || src === "no_valid_votes") return src;

  if (isString(src) && src.length > 0) return "unknown";

  if (reasoning?.startsWith(VETO_REASONING_PREFIX)) return "risk_veto";

  return "weighted_sum";
}

// 합의 분포 (BUY/SELL/중립·무의견) — 히어로의 분포 바 입력.
export interface VerdictSplit {
  buy: number;
  sell: number;
  rest: number;
}

export function verdictSplit(verdicts: { action: string }[]): VerdictSplit {
  let buy = 0;
  let sell = 0;

  for (const v of verdicts) {
    if (v.action === "BUY") buy += 1;
    else if (v.action === "SELL") sell += 1;
  }

  return { buy, sell, rest: verdicts.length - buy - sell };
}

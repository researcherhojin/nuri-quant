"""Consensus scoring — weighted vote + risk veto + divergence penalty.

`_build_consensus` is the pure scoring kernel. No DB I/O, no agent execution.
Inputs: ticker + verdicts + weight dict. Output: ConsensusResult with full
scoring_detail breakdown for audit/UI reconstruction.
"""

from __future__ import annotations

from nuri.core.agent_config import AGENT_CONFIG
from nuri.trading.agents.base import AgentVerdict

from .models import ConsensusResult

__all__ = ["_build_consensus"]


def _build_consensus(ticker: str, verdicts: list[AgentVerdict], weights: dict) -> ConsensusResult:
    """가중 투표로 합의 결과 산출 (analyze_ticker / stream_analyze_ticker 공용)."""
    # ⚠️ 이 루프는 **기권을 거르지 않는다 — 의도적이다** (#1436, 후속 #1437).
    # 유효 의견이 있는 패널에서는 기존 기권 가중치를 유지한다.
    # 자리표시자도 여기서는 표를 던진다: `smart_money` 의 no_data 는 정규화 후 37.5,
    # `wallstreet` 는 23.5 라 0 이 아니고 HOLD 쪽으로 가중치를 민다. 실측 결과 기권이
    # 가중 투표의 중앙값 **5.5%**(최대 15.3%)를 차지하며, 그 기여를 빼면 18 건 중 **3 건의
    # final_action 이 뒤집힌다** — 즉 여기를 고치는 것은 보고 정정이 아니라 **매매 판단
    # 변경**이라 backtest 와 STRATEGY 검토가 선행돼야 한다. 이 PR 에 실으면 "기록만 고쳤다"
    # 는 주장이 거짓이 된다.
    action_scores = {"BUY": 0.0, "SELL": 0.0, "HOLD": 0.0}
    for v in verdicts:
        w = weights.get(v.agent_name, 0.1)
        action_scores[v.action] += w * (v.confidence / 100)

    # 리스크 에이전트 거부권 — PR A: alpha_action="FLAT" 만 발동 (기존
    # `action=="SELL"` 에서 변경). concentration > 15% 같은 portfolio rule 은
    # alpha=FLAT 을 emit 하지 않으므로 veto 못 건다 → SIEGE REJECT → SELL 경로
    # 구조적 차단 (§ STRATEGY 2.6 Soft penalty vs Hard veto).
    # Back-compat: `alpha_action` 이 None 인 legacy/기타 agent 는 action=="SELL"
    # 로 폴백 판정 (risk agent 만 PR A 범위에서 axis 채움).
    veto_threshold = AGENT_CONFIG.get("consensus", {}).get("risk_veto_threshold", 80)
    risk_v = next((v for v in verdicts if v.agent_name == "risk"), None)
    risk_veto_fired = False
    veto_fired_now = False
    # 거부권을 **평가할 수 있었는지** 를 따로 기록한다 (#1028). risk 에이전트가 예외로
    # 죽으면 HOLD/0 대체 verdict 가 들어오고 `confidence >= 80` 이 그냥 거짓이 된다 —
    # Hard veto 가 사라지는데 아무 신호가 없다. 2026-08-11 프로덕션 실측: 최근 1,399
    # 추천 중 4건이 그 상태였고, 사후에 어느 건인지 알 방법이 없었다.
    # 기권도 "평가 못 함" 이다 (#1436). risk 가 확신도 0 을 내면 `>= 80` 은 어차피 거짓이라
    # **발동 여부는 안 바뀌지만**, 지금까지 그 행들은 `risk_veto_available=True` 로 기록돼
    # "거부권을 평가했고 통과했다" 처럼 보였다. 실측 18 건 중 3 건이 그 상태였다.
    risk_veto_available = risk_v is not None and not risk_v.degraded and not risk_v.abstained
    if risk_veto_available and risk_v is not None and risk_v.confidence >= veto_threshold:
        alpha_flat = risk_v.alpha_action == "FLAT"
        legacy_sell = risk_v.alpha_action is None and risk_v.action == "SELL"
        veto_fired_now = alpha_flat or legacy_sell
    live = [v for v in verdicts if not v.degraded and not v.abstained]
    total_weight = sum(action_scores.values())
    if veto_fired_now:
        assert risk_v is not None  # veto_fired_now => risk_v non-None
        final_action = "SELL"
        final_confidence = risk_v.confidence
        reasoning = f"리스크 에이전트 거부권 발동: {risk_v.reasoning}"
        risk_veto_fired = True
    elif not live or (total_weight == 0 and any(v.action != "HOLD" for v in live)):
        final_action = "UNKNOWN"
        final_confidence = 0.0
        reasoning = "판단 불가 — 합의 방향을 산출할 유효 표가 없습니다."
    else:
        final_action = max(action_scores, key=lambda k: action_scores[k]) if total_weight > 0 else "HOLD"
        final_confidence = (action_scores[final_action] / total_weight * 100) if total_weight > 0 else 0
        # 기권은 지지자가 아니다 (#1436, codex R1 P2) — 자리표시자 HOLD 가 합의 방향과
        # 같다고 `reasoning` 에 "crypto: 크립토 변동 없음" 처럼 근거로 실리면, 근거 없음이
        # 근거로 둔갑한다.
        supporters = [v for v in live if v.action == final_action]
        reasoning = " | ".join(f"{v.agent_name}: {v.reasoning}" for v in supporters)

    # Divergence detection — docs/HARNESS.md §2 (JKHY, 2026-04-14) 재발 방지.
    # 9개 fundamentals-ish 에이전트가 BUY 를 몰아주면 TechnicalAgent 의 SELL
    # 반대가 묻힘. 합의 action 이 BUY/SELL 이고 technical 이 정확히 반대 action
    # 이면 flag + reason 을 surface. HOLD 는 "약한 반대" 로 간주해 flag 하지 않음.
    divergence_flag = False
    divergence_reason = ""
    tech_v = next((v for v in verdicts if v.agent_name == "technical"), None)
    if tech_v and final_action in ("BUY", "SELL"):
        opposite = {"BUY": "SELL", "SELL": "BUY"}[final_action]
        if tech_v.action == opposite:
            divergence_flag = True
            divergence_reason = (
                f"기술지표 반대: TechnicalAgent 가 {tech_v.action} "
                f"(conf {tech_v.confidence:.0f}) — 합의 {final_action} 과 충돌. "
                f"근거: {tech_v.reasoning[:120]}"
            )

    # Divergence mechanical penalty — flag 가 informational 인 P1 A1/A2 한계 보완.
    # tech confidence 가 threshold 이상일 때만 final_action 을 HOLD 로 downgrade.
    # 원래 계산된 final_confidence 는 **그대로 유지** (downstream 이 신뢰도 정보
    # 로 사용할 수 있게). reasoning 에 penalty 근거 prepend. Risk veto 가 이미
    # 발동했다면 precedence 에 따라 penalty skip.
    divergence_threshold = AGENT_CONFIG.get("consensus", {}).get("divergence_technical_threshold", 80)
    penalty_applied = False
    pre_penalty_action_str = ""
    if divergence_flag and not risk_veto_fired and tech_v and tech_v.confidence >= divergence_threshold:
        pre_penalty_action_str = final_action  # BUY 또는 SELL
        final_action = "HOLD"
        reasoning = f"기술지표 반대로 downgrade (tech {tech_v.action} conf {tech_v.confidence:.0f} ≥ {divergence_threshold}) | {reasoning}"
        penalty_applied = True

    # agreement_rate / dissent 는 **penalty 이전** 의 원 verdict 분포 기준으로
    # 계산 — 사용자가 "10 중 몇 개가 HOLD 동의" 가 아니라 "원래 BUY/SELL 쪽은
    # 몇 개 였는지" 를 볼 수 있어야 penalty 맥락을 이해할 수 있다.
    #
    # **degraded verdict 는 분자·분모 양쪽에서 뺀다** (#1028). 예외로 죽은 에이전트가
    # 채우는 HOLD/0 은 의견이 아니라 자리표시자다. 세면 합의가 HOLD 로 갈 때 동의율이
    # 부풀어, 패널이 망가졌을수록 더 만장일치로 보이는 역전이 생긴다.
    #
    # **기권(abstained)도 같이 뺀다** (#1436). `degraded` 는 예외·타임아웃만 잡는데,
    # 멀쩡히 돌고 "데이터 없음" 자리표시자를 내는 경로가 따로 있고 산출물이 같은 모양이다.
    # 실측(최신 1일치 180 셀): 선언 기권 **51 개(28.3%)** 인데 `degraded_agents` 는 전 18 행
    # `[]`, `panel_coverage` 는 전 행 `1.0` 이었다 — 실제 커버리지는 중앙값 0.70, 최소 0.40.
    # 동의율은 6/18 건이 10pp 이상 어긋났다 (최대 +30.0pp / -13.3pp).
    # 기권을 확신도 0 으로 유도하면 안 된다: 그 방식은 `risk` 의 "리스크 정상"(진짜 판단) 3 건을
    # 기권으로 오분류하고, `smart_money`(conf 30) 14 건과 `wallstreet`(conf 20) 4 건은 아예 놓친다.
    dist_basis = pre_penalty_action_str if penalty_applied else final_action
    degraded_agents = [v.agent_name for v in verdicts if v.degraded]
    abstained_agents = [v.agent_name for v in verdicts if v.abstained]
    agree_count = sum(1 for v in live if v.action == dist_basis)
    agreement_rate = agree_count / len(live) if live else 0
    dissent = [f"{v.agent_name}({v.action}, {v.confidence:.0f}): {v.reasoning}" for v in live if v.action != dist_basis]

    # Phase 2 A-2a — scoring breakdown. 사용자가 "왜 이 action 이 나왔는가" 를
    # reconstruct 할 수 있도록 per-agent weight × confidence 기여도를 저장.
    # Risk veto / divergence penalty 도 함께 기록해 audit trail 확보.
    #
    # Schema (codex A-2a review 대응):
    # - `source="consensus"` + `schema_version=1` — candidates.py scoring_detail
    #   (tier/conflict_penalty 기반) 와 같은 column 공유하므로 discriminator 필수.
    # - `basis_action` — contributions 가 참조하는 action 방향. penalty 미발동 시
    #   final_action 과 동일, 발동 시 pre_penalty_action (downgrade 전 원 방향).
    # - `final_action_source` — 어느 메커니즘이 final_action 을 결정했는가.
    #   "weighted_sum" | "risk_veto" | "divergence_penalty" | "no_valid_votes".
    final_confidence_rounded = round(final_confidence, 1)
    basis_action = pre_penalty_action_str if penalty_applied else final_action
    if final_action == "UNKNOWN":
        final_action_source = "no_valid_votes"
    elif risk_veto_fired:
        final_action_source = "risk_veto"
    elif penalty_applied:
        final_action_source = "divergence_penalty"
    else:
        final_action_source = "weighted_sum"
    contributions = []
    for v in verdicts:
        w = weights.get(v.agent_name, 0.1)
        weighted = round(w * (v.confidence / 100), 4)
        contributions.append(
            {
                "agent_name": v.agent_name,
                "action": v.action,
                "confidence": round(float(v.confidence), 1),
                "weight": round(float(w), 4),
                "weighted": weighted,
                # basis_action 방향 (penalty 발동 시 pre_penalty_action, 아니면
                # final_action) 에 실제 기여한 verdict 를 True 로 마킹. UI 는 이
                # 플래그로 "합의 방향 지지자" 를 강조하되 final_action 과 다를 수
                # 있음을 `basis_action` 별도 노출로 처리.
                # ⚠️ `abstained` 를 여기서 빼지 않는다 — 이 플래그는 "basis 방향 **점수에**
                # 기여했는가" 이고, 기권도 `action_scores` 에는 여전히 기여한다(#1437).
                # 빼면 이 필드가 `action_scores` 와 모순되어 UI 가 "기여 안 함" 이라 표시하는
                # verdict 가 실제로는 표를 던진 상태가 된다 (codex R2). 기권 여부는 아래
                # `abstained` 필드로 따로 노출하니 소비자가 둘을 조합하면 된다.
                "counted_for_basis_action": (v.action == basis_action) and not v.degraded,
                # 판단을 못 한 에이전트 — 진짜 HOLD 와 구분된다 (#1028).
                "degraded": v.degraded,
                # 정상 실행됐으나 의견 없음 — degraded 와 원인이 다르다 (#1436).
                "abstained": v.abstained,
            }
        )
    scoring_detail = {
        "source": "consensus",
        "schema_version": 1,
        "weights": {k: round(float(v), 4) for k, v in weights.items()},
        "action_scores": {k: round(float(val), 4) for k, val in action_scores.items()},
        "contributions": contributions,
        "final_action": final_action,
        "final_confidence": final_confidence_rounded,
        "final_action_source": final_action_source,
        "basis_action": basis_action,
        "agreement_rate": round(agreement_rate, 2),
        "risk_veto_fired": risk_veto_fired,
        # 패널 건강도 (#1028) — 결과를 바꾸지 않고 **열화 사실만** 남긴다.
        # `risk_veto_available=False` 인 행은 "거부권 없이 낸 판정" 이라 사후 조회 가능.
        "degraded_agents": degraded_agents,
        # 기권은 사고가 아니라 상시 상태다 — `degraded_agents` 에 섞지 않고 따로 센다 (#1436).
        "abstained_agents": abstained_agents,
        "panel_coverage": round(len(live) / len(verdicts), 3) if verdicts else 0.0,
        "risk_veto_available": risk_veto_available,
        "divergence_flag": divergence_flag,
        "penalty_applied": penalty_applied,
        "pre_penalty_action": pre_penalty_action_str,
    }

    return ConsensusResult(
        ticker=ticker,
        final_action=final_action,
        final_confidence=final_confidence_rounded,
        agreement_rate=round(agreement_rate, 2),
        verdicts=verdicts,
        dissent=dissent,
        reasoning=reasoning,
        divergence_flag=divergence_flag,
        divergence_reason=divergence_reason,
        penalty_applied=penalty_applied,
        pre_penalty_action=pre_penalty_action_str,
        scoring_detail=scoring_detail,
    )

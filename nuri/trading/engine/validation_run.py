"""시그널 재검증 — 게이트 → 백테스트 셋 → 스코어카드 → Learning Memory 스냅샷.

`make validate` 와 스케줄러의 주간 `memory_snapshot` 잡이 함께 쓰는 진입점이다 (#2211).

이전에는 백테스트를 다시 돌리는 잡이 없는데 스냅샷만 매주 돌아, 마지막 `signal_results.csv` 가
몇 달이고 새 날짜로 다시 저장됐다. 그래서 두 가지를 구조로 지킨다:

- **스냅샷은 이번 실행이 만든 결과로만 저장한다.** 순서는 cron 시각 간격이 아니라 이 함수 안의
  순서이고, 앞 단계가 실패하면 스냅샷에 도달하지 않는다.
- **산출물은 전부 만들어진 뒤에만 `data/reports/` 에 나타난다.** 소비자는 "가장 최근 디렉터리" 의
  파일을 읽으므로, 실패하거나 도중에 죽은 실행이 마지막 정상 스코어카드를 가리면 안 된다.

사용법:
    python -m nuri.trading.engine.validation_run
"""

import logging
import os
import tempfile
from pathlib import Path

from nuri.core.timezone import today_kst

logger = logging.getLogger(__name__)

REPORT_DIR = Path(__file__).parent.parent.parent.parent / "data" / "reports"

# 이 둘이 없으면 실패다. 거래가 0건이면 백테스트는 예외 없이 파일을 안 만드는데, 그대로 진행하면
# 스냅샷이 지난 파일로 넘어간다.
REQUIRED_OUTPUTS = ("signal_results.csv", "signal_scorecard.csv")


class ValidationError(RuntimeError):
    """재검증을 끝내지 못했다 — 기존 스코어카드와 스냅샷은 그대로다."""


def run_validation() -> int:
    """재검증을 끝까지 돌리고 저장한 스냅샷 행 수를 돌려준다. 실패는 전부 예외로 올린다."""
    from nuri.quant.validation import analyst_backtest, scorecard, signal_backtest, superinvestor_backtest
    from nuri.trading.engine import gate, memory

    result = gate.check_gate("validate")
    gate.print_gate(result)
    if not result.ready:
        required = gate.REQUIRED_BY_PHASE["validate"]
        failed = [f"{c.id} ({c.detail})" for c in result.conditions if c.id in required and not c.passed]
        raise ValidationError(f"validate 게이트 미충족: {', '.join(failed)}")

    target = REPORT_DIR / today_kst()
    # 임시 폴더는 소비자가 훑는 reports/ 밖에, 그러나 같은 파일시스템에 둔다 — os.replace 가 원자적이려면
    # 같은 파일시스템이어야 한다.
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=REPORT_DIR.parent, prefix=".validation-") as tmp:
        staged = Path(tmp) / target.name  # 리포트 제목이 폴더 이름(날짜)을 쓴다
        staged.mkdir()
        for step in (signal_backtest, superinvestor_backtest, analyst_backtest):
            step.main(["--output-dir", str(staged)])
        missing = [name for name in REQUIRED_OUTPUTS if not (staged / name).exists()]
        if missing:
            raise ValidationError(f"백테스트 결과 없음: {', '.join(missing)}")
        scorecard.generate_validation_report(staged)

        # 스냅샷이 먼저, 공개가 마지막이다 — DB 쓰기가 실패하면 스코어카드도 옛것 그대로 남는다.
        n = memory.save_snapshot(results_csv=staged / "signal_results.csv")

        target.mkdir(exist_ok=True)
        for path in sorted(staged.iterdir()):
            os.replace(path, target / path.name)

    logger.info("재검증 완료: %s, 스냅샷 %d건", target.name, n)
    return n


def main() -> int:
    """CLI (`make validate`). 게이트 미충족 · 결과 없음은 종료 코드 1."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from nuri.core.db import init_db
    from nuri.trading.engine.memory import detect_drift, print_memory_status

    init_db()
    try:
        run_validation()
    except ValidationError as e:
        logger.error("재검증 중단: %s", e)
        return 1
    print_memory_status(detect_drift())
    return 0


if __name__ == "__main__":  # pragma: no cover  # invariant: 표준 entry idiom — main() 이 testable
    raise SystemExit(main())

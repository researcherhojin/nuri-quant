# 종목 리서치와 공개 브리핑

*English (official) edition: [../RESEARCH_BRIEFING.md](../RESEARCH_BRIEFING.md)*

공개 브리핑 구현은 2026-10-28 기준 `main`에 머지됐다. 로컬 thesis 절은 2026-12-04 개발 작업트리에서 점검한 Strata 연동을 설명한다.
투자 규칙과 외부 송신 정책의 정본은 [STRATEGY](STRATEGY.md), 실행 구조는 [ARCHITECTURE](ARCHITECTURE.md)다.

## 화면과 데이터의 경계

`/ticker-next`는 종목 선택 화면이고 `/ticker-next/[symbol]`은 종목 상세 미리보기다.
상세 화면의 탭은 종목 브리핑, 매매 판단, 가격·자료, 판단 기록이다.
기업·ETF·자료 부족 상태는 같은 `ReportFrame`과 `ReportSection`을 사용한다.
종목마다 설명 내용은 다르지만 본문과 목차의 순서는 같다.

| 영역 | 역할 |
|---|---|
| 핵심 요약 | 어떤 기업·상품인지, 확인된 기회와 불확실성 |
| 사업과 수익 구조 | 기업의 수익원 또는 펀드의 운용 구조 |
| 최근 변화 | 확인된 사건, 회사 계획, 외부 전망의 구분 |
| 실적과 가치 지표 | 지표의 의미와 결측·비교 한계 |
| 성장 요인과 위험 | 근거 → 영향 조건 → 반대 위험 → 확인 항목 |
| 확인 일정 | 근거로 확인된 일정과 미확인 항목 |
| 시스템 판단과 가격 | 저장된 시스템 판정과 별도의 가격 패널 |

LLM의 공개 브리핑은 매매 판정을 작성하지 않는다. 화면의 판정·계좌 손익·보유 점검은
애플리케이션이 저장된 사용자 시스템 자료로 별도 표시한다. 자료 갱신과 브리핑 생성은
합의·판정 기록을 다시 실행하지 않는다. 기업과 ETF에 같은 재무 의미를 강제하지 않는다.
ETF의 상품·구성 자료는 펀드 전용 수집·표시 경로도 사용한다.

## 수집·생성 흐름

| 진입점 | 처리 |
|---|---|
| `GET /api/ticker/{symbol}/research` | 저장된 공개 자료와 브리핑 상태 조회 |
| `POST /api/ticker/{symbol}/research/refresh` | 공개 기업·상품·기사 자료 갱신 |
| `POST /api/ticker/{symbol}/research/briefing` | 저장된 공개 자료로 브리핑 생성 접수 |

라우터는 `nuri/api/routes/ticker_research.py`에 있다. 생성 요청은 백그라운드 작업으로 처리하고,
프로세스 잠금과 DB 작업 임대로 중복 실행을 제한한다. 생성 결과는 `external_analysis`에 저장한다.
`ready`는 생성·검증 성공, `pending`은 처리 중, `insufficient`는 근거 부족,
`invalid`는 출처·수치·계획 구분 검사 실패, `unavailable`은 외부 모델 사용 불가 또는 작업 중단이다. 근거·모델·프롬프트 버전이 달라지면 기존 결과는 `stale`로 취급한다.
실패 시 확인되지 않은 보고서를 정상 본문으로 표시하지 않는다.

수집은 화면의 **최신 자료 갱신** 버튼으로만 시작한다. 페이지를 여는 것만으로는 DB 쓰기나 외부 호출이
일어나지 않는다 — 예전에는 당일 자료가 없으면 진입 시 자동 수집해, 검색으로 연 임의 종목과 CI E2E 방문이
외부 소스를 호출했다. **Test:** `frontend/src/__tests__/pages/ticker-preview.test.tsx` "opening a page without today's research sends no collection request".

## 출처 설정과 프롬프트의 역할

`config/research_sources.json`은 공식 문서와 뉴스의 URL, 발표일, 법인 식별명과 제외 대상을
등록하는 출처 설정이다. 출력 문체나 설명 깊이를 정하는 few-shot 파일이 아니다.
등록된 출처라도 본문·발표일·발행 주체를 확인하지 못하면 근거에서 제외한다.
자동으로 발견한 뉴스도 본문·날짜·대상 기업이 검증된 경우에만 근거로 사용한다.
모든 종목이 동일한 공식 자료 범위를 확보한 상태는 아니다.

설명 방식은 `nuri/llm/research_briefing.py`가 관리한다.

- `EXTRACT`: 원문 문장 ID를 선택하고 사실·회사 계획·외부 전망을 구분한다.
- `WRITE`: 처음 보는 독자가 사업 구조와 영향 조건을 이해하도록 설명한다.
- `WRITE_EXAMPLES`: 가상의 제조사 보고서와 ETF 논점 예시. 문체와 논리 전개만 참고한다.
- Pydantic 출력 스키마: 요약·사업·변화·재무·논점·일정과 근거 연결을 유지한다.

현재 모델은 `gpt-5.4`, 프롬프트 버전은 `public-briefing-v9`다.
v9는 단순 항목 나열을 줄이고 근거에서 실적·비용·현금흐름·펀드 가치로 이어지는 조건을
설명하도록 한다. 자료가 부족하면 긴 보고서를 흉내 내지 않고 한계를 명시한다.
예시의 법인·사실·식별자·수치를 실제 보고서의 근거로 재사용하지 않는다.
프롬프트 변경은 버전을 올리고 기존 캐시와 구분한다. 모델 교체는 별도 변경이다.

## 검증과 외부 송신

생성은 원문 문장 선택 → 결정론적 주장 검증 → 한국어 보고서 작성 → 보고서 검증 →
의미 검토 순서다. 숫자·단위 또는 의미 검토 실패에 대한 수정 시도는 제한되어 있다.
검증은 법인 귀속, 날짜 상한, 사실과 계획, 숫자·단위·통화·부호, 근거 ID와 매매 지시를 검사한다.
법인 이름이 비슷하다는 이유로 그룹·계열사 실적을 상장 발행사에 귀속하지 않는다.

외부 호출은 `nuri/llm/openai_client.py`만 사용하며 공개 자료 허용 목록만 송신한다.
계좌·보유·손익·개인 질문은 공개 브리핑 입력에서 제외한다. 원문은 분석용 입력에 사용하지만
공개 조회 응답에서는 제거한다. 응답에서 원문을 숨기는 것과 수집·저장·송신 범위의 적절성은
별개다 — 아래 "알려진 한계" 참고. 단일 관문·개인정보 검사 통과만으로 그 항목이 해결된 것은 아니다.

관련 회귀 검증:

- `tests/llm/test_research_briefing.py`: 주장·보고서·송신 허용 목록과 예시 근거 유입 차단
- `tests/llm/test_openai_client.py`: 실제 SDK 직렬화·감사·JSON 스키마 요청 계약
- `tests/collectors/test_briefing_sources.py`: 원문 날짜·법인 식별
- `tests/collectors/test_research_news.py`, `test_company_briefing.py`: 기사·사업 설명 처리
- `tests/api/test_ticker_research.py`: 저장·조회·작업 상태
- `frontend/src/__tests__/pages/public-briefing.test.tsx`: 기업·펀드 공통 본문 계약
- `frontend/e2e/ticker-preview.spec.ts`: 실제 상세 화면과 이동 경로

## 로컬 thesis 모드

비공개 맥락의 thesis 분석은 위 공개 브리핑 흐름과 별개다.
아래 진입점은 출력 계약과 채점 목적이 서로 다르다.

| 모드 | 진입점 | 런타임과 출력 |
|---|---|---|
| 기존 질의응답 | `make thesis ticker=TEST`, `/nuri-thesis` | `thesis_query.py` → `llm_consult.py --local-only`; 기본 로컬 Strata, 비공개 Markdown archive |
| Discord 대화형 | `/thesis ticker:TEST` → `make thesis-remote` | Mini 가 개발 호스트의 `make thesis-progress` 로 위임; `config/llm_interactive.yaml` 로 선택하는 비채점 로컬 Strata B 팔, 진행 스레드와 허용 목록 최종 카드 |
| 정시 파일럿 | `thesis_pilot` scheduler job | 운영 호스트의 로컬 Ollama 채점. 런타임 버전과 모델 digest는 `config/llm_runtime.yaml` 에 고정하며, 결과는 운영 thesis 원장에 기록 |
| 리포트와 회고 교훈 | `report.py` | 포트폴리오 리포트는 설정된 llama.cpp를 먼저 시도한다. 이후 두 경로 모두 비운영 호스트에 실행 가능한 Strata 실행기가 있으면 Strata를 우선하고, 필요하면 로컬 Ollama를 사용한다. Ollama는 `config/llm_runtime.yaml` 의 `report.num_ctx` 를 사용한다(#1960). |

근거 패킷의 시장 부분은 `config/evidence.yaml` 에 정한 고정 매크로 지표, 고정 키워드 뉴스, 일정으로 이루어진다. ETF 자금 흐름은 #2288 에서 제거했다. 보관된 실행을 `--replay` 로 재생할 수 있도록 `thesis_arm.py` 는 `etf_flows` 소스의 분석가 역할 매핑을 유지한다.

대화형 핸들러는 즉시 defer 하고 분석가·강세/약세 연구자·종합 판정 단계를 스레드에 게시한다.
subprocess 제한은 `config/llm_runtime.yaml` 의 `interactive.timeout_s`(현재 3,600초)다.
최종 카드는 만료되는 interaction token 대신 봇 자격으로 전송한다. 검증된 판정·완료/검토 상태·짧은 run hash 만
탐색용 표시와 함께 담고, 단계 문구는 고정된 이름과 상태만 사용한다.
원문 논거·보유 맥락·오류 상세는 `data/thesis_runtime/` 아래 로컬 archive 에만 남는다.
대화형 실행은 채점 thesis 원장을 쓰거나 합의 판정을 바꾸지 않는다(#1965).

보내는 Mini 와 받는 개발 호스트의 checkout 모두 새 target 을 포함해야 한다.
받는 checkout 에서 `make -n thesis-progress ticker=TEST` 로 추론 없이 target 유무를 확인할 수 있다.
`thesis_remote.sh` 는 최신 replica DB 를 고르지만 replica 가 없으면 경고 후 개발 DB 로 fallback 한다.
따라서 실행 완료만으로 자료의 신선도를 입증할 수 없다.

대화형 CLI는 채점 런타임 설정의 복사본에 백엔드 선택을 적용한다. Strata 클라이언트는 환경 프록시를 사용하지 않고 고정 loopback 주소에서 등록 모델과 컨텍스트 한도를 확인하며, 각 단계에 구조화 JSON을 요청한다. 기존 서버에 모델이 올라와 있지 않으면 `POST /load`를 호출해 준비 상태를 다시 확인한다. 클라이언트가 직접 시작한 서버만 종료한다. [Strata 서빙 공식 문서](https://github.com/Niko1221/Strata/blob/main/docs/DETAILS.md)

대화형 설정에 Ollama 버전을 명시하면 기존 Ollama 경로를 선택한다. Ollama 모델 가드는 원격·클라우드·미등록 모델을 거부한다.
외부 모델 fallback 은 없다. 파일럿 활성화는 `config/thesis_pilot.yaml`, 선언 지문은
`config/thesis_freeze.yaml`, 스케줄은 `nuri/scheduler.py` 가 정본이다. 선언된 팔·근거 패킷(`P`: `evidence.py`·`live_news.py`·`yahoo_news.py`·`config/evidence.yaml`)·런타임 변경은 문서 수정이 아니다.
실험에 등록된 마지막 동결일 이후에는 신규 코호트를 건너뛰며 실패 기록을 만들지 않는다. 기존 코호트의 정산 상태는 파일럿 보고서에서 확인한다.
파일럿 설정이나 리허설 통과가 정시 실행을 입증하지는 않는다. 운영 원장을
`NURI_ROLE=production .venv/bin/python -m nuri.llm.thesis_pilot_ops report` 로 확인한다.
프로토콜 선택·표본·결과는 비공개로 유지한다. 분석 진입점은 `python -m nuri.llm.thesis_dates --help` 이며,
인자는 임의 효과크기 대신 별도로 사전등록한 프로토콜을 따라야 한다.

회귀 검증: `tests/agents/test_discord_bot_handlers.py`, `tests/agents/test_thesis_stream.py`,
`tests/llm/test_thesis_interactive.py`, `tests/llm/test_strata_client.py`, `tests/llm/test_local_model_guard.py`, `tests/llm/test_thesis_freeze.py`,
`tests/llm/test_thesis_pilot.py`. 소프트웨어 완료와 투자 효과 검증은 별개다.

## 검증 기록

### 공개 브리핑 (2026-10-08)

| 검사 | 관측 결과 |
|---|---|
| 엄격 JSON 스키마 실제 호출 (`gpt-5.4`, Extraction·Report·Verification·숫자 금지 수정 스키마) | 4개 모두 수용 |
| 공개 기업 자료로 v9 실제 생성 | `ready`, 논점 4개, 외부 호출 4회 성공 |

실제 호출은 해당 모델과 스키마가 그 시점에 수용됐다는 증거다. 모든 종목의 근거 확보,
생성 품질·성공률을 보장하지 않는다. 새로운 변경 뒤에는 다시 검증한다.
개인 계좌·수량·가격·손익·스크린샷·원격 호스트명은 이 문서와 테스트 근거에 기록하지 않는다.

### 로컬 Strata (2026-12-04)

개발 맥북에서 합성 근거와 실행 중인 Strata 모델로 대화형 CLI를 돌렸다. 7단계가 재시도 없이 36.5초에 완료됐다. Ollama 재생 명령은 저장된 Strata 기록을 종료 코드 2로 거부했다. 포트폴리오 리포트는 6.0초에 생성됐고 경고 없이 출력 검증을 통과했다.

확인 범위는 로컬 CLI와 리포트 생성이다. Discord 전송과 운영 원장 기록 없이 실행했다. 모델 로드와 로컬 Ollama 대체 경로는 회귀 테스트로 확인했다.

## 알려진 한계

- **펀드 전용 어댑터** — `company_research.py` 의 ETF 운용사 페이지 파서는 한 상품 전용이다(페이지 구조·FAQ 문구에
  맞춰져 있다). 다른 펀드로 일반화하려면 운용사별 어댑터가 필요하다. `research_news.py` 의 동명 기사 필터도 같은 상품 전용 분기다.
- **비공식 접근 경로** — Google News 기사 원문 URL 해석은 공개 API 가 아닌 내부 RPC 를 쓰고, 한국 종목 프로필은 포털의
  모바일 JSON 응답을 읽는다. 둘 다 예고 없이 깨질 수 있다. 발행처 기사 본문은 robots.txt 를 확인하지 않고 가져와
  일부를 저장하고 분석 입력으로 OpenAI 에 보낸다 — 공개 기사지만 이용 약관 측면의 검토가 남아 있다.
- **요청 자체가 신호** — 어떤 종목의 브리핑을 요청하는지가 관심·보유 종목의 표본이 된다. 공개 자료만 보내도 Tier 0 정책
  안이지만 이 점은 STRATEGY §4.4.3 에 적었다.

# GPT / Claude 전환 안내

## 분석 AI 선택 및 전환 (GPT / Claude)

분석 제공자는 설정으로 선택합니다. 국내 공시·뉴스 선별, 후보 순위, 기업 심층 분석, 미국 시장 요약, 보유 종목 매도 검토가 같은 연결부를 사용합니다. 뉴스·시세 수집, 계산된 점수·가격, 디스코드 발송 및 주문 확인 절차는 별도 기능입니다. 모델을 바꾼다고 주문 권한이 바뀌지 않습니다.

| `ANALYSIS_PROVIDER` | 실행 방식 | 필요한 인증 |
| --- | --- | --- |
| `codex` (기본) | 기존 로컬 Codex CLI | 실행 장치의 기존 Codex 로그인 |
| `openai` | OpenAI Responses API | `OPENAI_API_KEY` |
| `anthropic` | Claude Messages API | `ANTHROPIC_API_KEY` |

**설정 파일이 없으면 기존 `codex` / `gpt-6-sol` / `high`를 유지합니다.** API 방식은 별도 API 키와 해당 계정에서 사용 가능한 모델이 필요합니다. Claude 웹/Code 로그인으로 이 Claude API 연결을 인증하지는 않습니다. API 사용료·한도는 해당 API 계정 기준으로 확인하세요. 연결 실패 시 다른 제공자로 자동 전환하지 않습니다.

### 1. 설정 파일 준비

프로젝트 루트의 `.env.analysis.example`을 **`.env.analysis`**로 복사해 편집합니다. 거래용 `.env`와 구분하며 Git에서 제외됩니다. 키를 README, 채팅, 명령행 인자나 커밋에 넣지 마세요. Linux에서는 파일 권한을 `chmod 600 .env.analysis`로 제한합니다. 실행 환경변수가 파일보다 우선하므로 전환이 반영되지 않으면 서비스의 `ANALYSIS_*` 환경변수도 확인합니다.

Claude API로 전환하는 설정 예시:

```dotenv
ANALYSIS_PROVIDER=anthropic
ANALYSIS_MODEL=YOUR_ACCESSIBLE_CLAUDE_MODEL_ID
ANALYSIS_EFFORT=
ANALYSIS_MAX_OUTPUT_TOKENS=12000
ANTHROPIC_API_KEY=YOUR_PRIVATE_API_KEY
```

OpenAI API로 전환하는 설정 예시:

```dotenv
ANALYSIS_PROVIDER=openai
ANALYSIS_MODEL=YOUR_ACCESSIBLE_OPENAI_MODEL_ID
ANALYSIS_EFFORT=
ANALYSIS_MAX_OUTPUT_TOKENS=12000
OPENAI_API_KEY=YOUR_PRIVATE_API_KEY
```

`YOUR_...`는 설명용 자리표시자입니다. 실제 계정에서 제공하는 **구조화 JSON 출력 지원 모델 ID**로 교체해야 합니다. 모델 이름을 코드에 추가할 필요는 없습니다. API에서는 우선 effort를 빈 값으로 두면 해당 옵션을 전송하지 않습니다. 추론 강도 및 출력 한도는 모델이 지원하는 값으로 설정하세요. Claude의 effort와 OpenAI의 reasoning effort는 동일한 성능·토큰 수를 뜻하지 않습니다. 지원하지 않는 설정은 오류로 중단하며 몰래 기본 모델로 대체하지 않습니다.

기존 방식으로 복구:

```dotenv
ANALYSIS_PROVIDER=codex
ANALYSIS_MODEL=gpt-6-sol
ANALYSIS_EFFORT=high
ANALYSIS_MAX_OUTPUT_TOKENS=12000
```

출력 토큰 한도는 API 방식에 적용합니다. Codex CLI는 기존 실행 옵션을 유지합니다. Codex 실행 경로는 기존 `~/.local/bin/codex`입니다.

### 2. 의존성 및 연결 검증

프로젝트 가상환경에 `requirements-lock.txt`의 의존성을 설치합니다. 이번 연결부는 기존 httpx와 추가된 jsonschema를 사용합니다. 아래는 Linux 기준이며 Windows에서는 `.venv/bin/python`을 `.venv/Scripts/python.exe`로 바꾸세요.

```bash
.venv/bin/python -m pip install -r requirements-lock.txt
# 로컬 설정만 표시: API 호출·발송·주문 없음, 비밀키는 표시하지 않음
.venv/bin/python -m scripts.check_analysis_provider
# 실제 모델에 짧은 JSON 응답을 요청: API 비용/사용량이 발생할 수 있음
.venv/bin/python -m scripts.check_analysis_provider --smoke
```

`--smoke` 성공은 인증과 최소 응답 계약 확인입니다. 전체 종목 분석의 품질이나 모든 스키마 호환성까지 보장하지 않습니다. 실제 분석 전에는 저장된 동일 입력을 사용해 종목 선정, 출처 인용, 누락, 위험 판단을 비교해야 합니다. 이 비교 과정에서 발송·주문을 호출하지 마세요.

### 3. 운영 전환과 기록

설정은 **프로세스 시작 시 한 번 읽습니다.** 현재 분석이 끝난 후, 실제 실행 장치의 파일을 변경하고 장기 실행 중인 디스코드 봇 등 분석 호출 프로세스를 재시작합니다. 단발 예약 서비스는 다음 시작 때 새 설정을 읽습니다. 이 저장소 복사본만 수정해도 다른 장치의 실행 프로그램이 바뀌지는 않습니다. systemd를 쓰면 실제 `ExecStart`와 `WorkingDirectory`를 먼저 확인하세요. 이 절차는 주문 서비스 재시작이나 실거래 활성화를 요구하지 않습니다.

- 제공자·모델·effort·API 출력 한도·연결부 버전을 분석 캐시와 체크포인트에 반영합니다. 프로필 변경 시 이전 판단을 새 모델 결과로 재사용하지 않고 공개 수집 자료는 재사용합니다. 기존 프로필 필드가 없는 분석 캐시도 재분석 대상입니다.
- 매도 검토의 당일 계획 재사용 여부에도 프로필을 반영합니다. 과거 발송·주문 기록을 삭제하거나 이미 발송한 브리핑을 전환만으로 다시 발송하지 않습니다. 완료된 보고서는 과거 결과로 남습니다.
- 인증·사용량 대기 상태는 분석 프로필별로 구분합니다. 기존 기본 Codex 상태는 `data/briefings/ai-health/`, 다른 프로필은 그 아래 해시 폴더에 저장합니다. 작업 수준 오류 대기도 프로필 변경을 구별합니다.
- 호출 기록은 `data/briefings/ai-calls/날짜/`에 제공자·모델·프로필·사용량·통제된 오류 코드로 저장합니다. 원문 프롬프트·API 키·HTTP 오류 본문은 이 진단 기록에 저장하지 않습니다. `scripts.briefing_usage`로 CLI/API 호출을 구분해 확인할 수 있습니다.
- 잘린 응답, 거부, 형식 오류, 예상 밖 도구 호출은 성공 처리하지 않습니다. 원래 JSON 스키마와 기존 출처·인용·종목 검증을 유지합니다. API에 외부 도구를 제공하지 않습니다. 매도 검토가 활성화된 경우 기존에 허용된 보유 종목 분석 입력도 선택한 제공자로 전달됩니다.

### 다음에 이 작업을 맡을 Claude/GPT 개발 에이전트에게

1. `.env.analysis.example`과 이 절차를 먼저 읽고, 비밀키 내용을 출력하지 않은 채 `scripts.check_analysis_provider`로 현재 프로필을 확인합니다. 단순 전환은 설정만 수정하며 기존 수집·주문 코드를 바꾸지 않습니다.
2. 설정·프로필·재시도 경로는 `backend/app/analysis_provider.py`, 공통 계약은 `backend/app/briefing_ai.py`, OpenAI/Claude HTTP 연결은 `backend/app/analysis_http.py`입니다. Codex 구현은 기존 CLI 경로를 유지합니다.
3. 제공자 추가 또는 API 변경 시 어댑터를 수정하고 프로필의 `adapter_version`을 올립니다. 키나 인증 헤더를 프로필·캐시·로그에 넣지 않습니다. 같은 모델 이름을 다른 제공자가 사용해도 결과가 섞이면 안 됩니다.
4. API에 보내는 스키마는 일부 길이·개수 제약을 설명으로 변환합니다. **응답은 원래 스키마로 로컬 검증**하므로 이 검증을 제거하지 마세요. 공시 출처·정확한 인용 검사와 사용자 주문 확인도 유지합니다.
5. 수정 후 아래 회귀 테스트와 로컬 설정 점검을 실행합니다. 실제 키가 없는 경우 모의 HTTP 테스트까지만 완료했다고 명확히 기록하고, 실연결 성공을 주장하지 않습니다.

```bash
.venv/bin/python -B -m pytest tests/test_analysis_providers.py tests/test_briefing_runtime.py tests/test_briefing_auth_alert.py tests/test_morning_checkpoint.py tests/test_morning_screening.py tests/test_us_research_coverage.py tests/test_us_macro.py tests/test_exit_reviews.py -q
```

API 구현 참고: [OpenAI Responses](https://developers.openai.com/api/reference/resources/responses/methods/create), [Claude 구조화 출력](https://platform.claude.com/docs/en/build-with-claude/structured-outputs). 계정별 지원 모델·옵션은 전환 시 공식 문서에서 확인합니다.

# Stock Research Assistant · 주식 비서

**국내·미국 주식의 공시, 뉴스, 재무와 시세를 모아 GPT 또는 Claude로 분석하고, 검토할 종목과 그 근거를 한국어 브리핑으로 정리하는 개인용 주식 분석·매매 보조 프로그램입니다.**

매일 확인할 자료를 수집하고, 기업에 어떤 변화가 생겼는지, 주가에 얼마나 반영됐는지, 어떤 위험과 추가 확인 사항이 있는지를 정리합니다. 분석 결과는 Discord 브리핑과 종목별 조회로 확인하며, 별도로 연결한 계좌의 보유 종목 검토와 사용자 확인을 거치는 주문 기능으로 이어질 수 있습니다.

## 주요 기능

| 기능 | 하는 일 |
| --- | --- |
| 국내 주식 분석 | 공시·뉴스와 Open DART 재무 자료를 모아 조사 후보를 선별하고 종목별 근거를 분석합니다. |
| 미국 주식 분석 | SEC 공시·기업 재무·뉴스를 검토하고, 연준·BLS·BEA 등 시장·경제 자료를 함께 정리합니다. |
| 종목별 검토 | 확인된 사실, 사업·실적 영향, 재무 상태, 선반영, 위험, 조건부 가격 구간과 판단을 철회할 조건을 구분합니다. |
| 관찰 우선순위 | 수집한 근거와 계산 규칙에 따라 점수·별점 및 자료 부족을 표시합니다. 별점은 관찰 순서이며 매수 승인이나 수익 확률이 아닙니다. |
| 한국어 브리핑 | 국내·미국 분석 결과를 Discord로 전달하고, 연결된 명령으로 종목별 상세 내용을 조회합니다. |
| 보유 종목·주문 검토 | 별도 계좌 연결과 설정을 통해 보유 종목의 매도 검토, 매수·매도 주문의 사용자 확인 절차를 제공합니다. |
| GPT·Claude 선택 | Codex, OpenAI API, Claude API 중 분석 제공자와 모델을 설정으로 선택합니다. |
| 예약·복구 | 예약 수집·분석, 완료 결과 재사용, 중단한 분석 재개, 오류 대기와 발송 중복 방지를 지원합니다. |

## 분석은 이렇게 진행됩니다

**자료 수집 → 원문·날짜 확인 → 조사 후보 선별 → AI 해석 → 응답·출처 검증 → 관찰 점수 계산 → 한국어 브리핑 → 사용자 검토**

AI는 전달받은 자료를 해석합니다. 프로그램은 응답 형식, 출처 식별자, 인용문과 데이터 조건을 검사하고, 점수와 가격 구간은 정해진 계산 규칙으로 처리합니다. 자료 누락이나 수집 실패는 미확인으로 남깁니다. 출처 검사가 모든 사실의 진실성이나 투자 성과를 보장하는 것은 아닙니다.

브리핑 생성·발송과 주문 처리는 별도 설정입니다. 매수·매도 보조 기능은 계좌와 권한을 구성하고 사용자가 주문 내용을 확인하는 절차를 거칩니다. 상세 분석에서 제시하는 가격 구간은 현재 호가나 확정 적정가와 구분합니다.

## 시작하기

전체 분석·브리핑 구성은 **Linux / WSL2, Python 3.11 이상**을 기준으로 안내합니다. 분석과 브로커 공유 코드에서 POSIX 기능을 사용합니다. Raspberry Pi에서도 운영할 수 있도록 구성돼 있으며, Windows용 보조 스크립트의 전체 동작은 공개용 검증에서 확인하지 않았습니다.

### 1. Python 환경 설치

내려받은 프로젝트 폴더에서 실행합니다.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
.venv/bin/python -m pip install --no-deps -e '.[dev]'
.venv/bin/python -m pip install 'discord.py==2.7.1'
cp .env.example .env
chmod 600 .env
```

### 2. 분석 AI 선택

```bash
cp .env.analysis.example .env.analysis
chmod 600 .env.analysis
# 편집기로 제공자·모델·필요한 API 키를 설정한 뒤
.venv/bin/python -m scripts.check_analysis_provider
```

| 설정 | 연결 방식 |
| --- | --- |
| `ANALYSIS_PROVIDER=codex` | 실행 장치의 Codex CLI 로그인 사용. 기본 설정 |
| `ANALYSIS_PROVIDER=openai` | OpenAI API 키와 해당 계정에서 이용 가능한 모델 사용 |
| `ANALYSIS_PROVIDER=anthropic` | Anthropic API 키와 해당 계정에서 이용 가능한 Claude 모델 사용 |

[GPT·Claude 전환 안내](docs/AI_PROVIDERS.md)에 설정 예시, 연결 점검, 모델별 캐시 구분과 복구 절차가 있습니다. `check_analysis_provider`는 설정만 확인하고, `--smoke`를 붙이면 실제 모델에 짧은 요청을 보내므로 API 비용·사용량이 발생할 수 있습니다. 모델 설정 변경 후에는 분석 프로세스를 재시작합니다.

### 3. 자료 수집과 Discord 연결

실제 브리핑에는 본인의 데이터 접근 권한과 연결 설정이 필요합니다. 공개 저장소에는 기존 운영자의 인증·계좌·채널·분석 결과를 넣지 않았습니다.

| 연결 | 준비할 내용 |
| --- | --- |
| 국내 공시·재무 | 본인의 Open DART 인증키. `.venv/bin/python -m scripts.setup_opendart`로 로컬 등록·연결 확인 |
| 증권사 시세·계좌 | `.env`의 Toss 인증 항목을 본인 값으로 설정하고 증권사 이용 조건·접근 설정 확인 |
| Discord | 본인의 봇과 서버·채널을 준비하고, `.env`에 `DISCORD_APPLICATION_ID` 설정 후 `.venv/bin/python -m scripts.setup_discord` 실행 |
| 미국 브리핑 채널 | 기본 Discord 연결 뒤 별도 해외 채널 구성. `scripts.setup_us_briefing`은 채널 연결과 미국 발송 허용 설정을 변경하므로 원하는 채널을 준비한 뒤 실행 |

Discord 초기 연결 확인은 발송·예약·실거래를 활성화하지 않습니다. 연결 설정 파일과 수집 자료는 `data/` 아래에 저장되며 Git에서 제외합니다.

### 4. 분석 확인 후 운영 구성

주요 실행 진입점은 다음과 같습니다. **연결 설정과 필요한 수집 자료를 준비한 뒤 사용**합니다.

| 진입점 | 역할 |
| --- | --- |
| `scripts.morning_briefing` | 국내 브리핑 준비와 발송 |
| `scripts.us_briefing` | 미국 자료 수집·브리핑 운영 |
| `scripts.discord_bot` | 연결된 Discord 명령과 브리핑·검토 기능 |
| `deploy/` | Linux 예약 실행 예시와 AI 분석 지침 |

시험 분석 결과를 먼저 검토하고, 발송 대상·일정·보관 규칙을 확인한 뒤 예약을 구성합니다. 분석의 시험 모드는 실제 외부 자료 조회와 AI 호출을 할 수 있습니다. 완전히 오프라인으로 동작하는 모의 응답 테스트와 구분하세요.

[배포 안내](deploy/README.md)의 서비스 경로는 예시이므로 실제 설치 위치로 바꿔야 합니다. 설치만으로 서비스나 예약이 등록되지는 않습니다. 브리핑 수집·분석에는 아래 연구용 웹 화면이나 모의매매 엔진 실행이 필수는 아닙니다.

## 추가 연구 기능

저장소에는 초기 개발 과정에서 만든 **SOXL·TQQQ 전략 백테스트, 모의매매 엔진과 React 연구 대시보드**도 포함돼 있습니다. 이 모듈은 가격 기반 전략과 체결·비용을 시험하는 별도 연구 기능입니다. 국내·미국 공시·뉴스 분석과 Discord 브리핑의 사용 절차는 위에서 안내합니다.

<details>
<summary>키 없이 연구용 웹 데모 실행하기</summary>

Node.js 22 LTS를 준비하고 `.env`의 `DATA_SOURCE=demo`, `DRY_RUN=true`를 유지합니다. 이 데모는 합성 시세를 사용하며 실제 종목 분석 결과나 투자 성과가 아닙니다.

```bash
cd frontend
npm ci
npm run build
cd ..
```

프로젝트 루트를 기준으로 서로 다른 터미널에서 실행합니다.

```bash
# 터미널 1: 연구용 모의매매 엔진
.venv/bin/python -m backend.app.engine
```

```bash
# 터미널 2: 로컬 API
.venv/bin/python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

```bash
# 터미널 3: 연구용 웹 화면
cd frontend
npm run preview
```

[로컬 대시보드](http://127.0.0.1:3000)에서 확인합니다. 기존 프로그램이 같은 포트를 사용 중이면 실행 상태를 먼저 확인하세요. 종료할 때는 화면에서 엔진을 정지하고 각 터미널에서 Ctrl+C로 종료합니다. 동봉된 연구 보고서 페이지는 빈 상태 안내이며, 본인 데이터로 생성한 결과를 표시하도록 구성돼 있습니다.

</details>

## 코드 구조

| 경로 | 역할 |
| --- | --- |
| `backend/app/analysis_provider.py` | 분석 제공자·모델 설정 |
| `backend/app/briefing_ai.py`, `analysis_http.py` | AI 호출과 공통 응답 검증 |
| `backend/app/morning_*`, `korean_*` | 국내 자료 수집·선별·분석·브리핑 |
| `backend/app/us_*` | 미국 기업·시장 자료와 분석·브리핑 |
| `backend/app/discord_*`, `exit_reviews.py` | Discord 연결과 보유 종목 검토 |
| `scripts/` | 자료 수집·분석·설정·연구 명령 |
| `frontend/` | 추가 연구용 웹 대시보드 |
| `tests/` | 합성 자료·모의 응답 기반 회귀 테스트 |
| `data/` | 실행 후 생성되는 개인 설정·자료·기록. Git 제외 |

## 검증과 한계

```bash
.venv/bin/python -B -m pytest tests/test_analysis_providers.py tests/test_briefing_runtime.py tests/test_briefing_auth_alert.py tests/test_morning_checkpoint.py tests/test_morning_screening.py tests/test_us_research_coverage.py tests/test_us_macro.py tests/test_exit_reviews.py tests/test_discord_setup.py tests/test_discord_commands.py tests/test_public_release.py -q
.venv/bin/python -m scripts.check_public_release
```

GitHub Actions에서 핵심 Python 테스트, 공개 파일 검사와 프런트엔드 빌드를 실행합니다. 일부 전체 테스트는 Linux 프로세스·로컬 소켓 권한이 필요합니다. [공개용 검증 기록](docs/PUBLIC_RELEASE.md)과 [Actions 실행 결과](https://github.com/cxogus0822/stock-research-assistant/actions)에서 확인할 수 있습니다.

테스트 통과는 프로그램 동작에 대한 확인이며 실제 수익성, 전 시장의 완전한 정보 수집, 분석의 정확성을 보장하지 않습니다. 분석 결과에는 자료 시점과 누락 범위를 함께 확인해야 합니다. 실제 주문 코드는 별도 설정과 사용자 확인이 필요합니다. 로컬 API는 단일 사용자 환경을 전제로 하며 공개 서버 운영용 인증 체계는 제공하지 않습니다.

## 개인 정보와 배포

실제 `.env`, AI 키, 계좌·주문 내역, Discord 토큰, 뉴스 원문과 기존 Git 기록은 공개용 구성에서 제외했습니다. 본인이 사용한 뒤 생성된 `data/`, 설정·로그·스크린샷도 커밋하지 마세요. 공개 파일 검사 도구는 알려진 패턴을 확인하며 모든 민감정보를 탐지하는 보안 감사를 대신하지 않습니다.

현재 저장소 라이선스는 지정하지 않았습니다. 외부 의존성은 각 패키지의 라이선스를 따릅니다.

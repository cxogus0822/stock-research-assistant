# SOXL Research Terminal

SOXL·TQQQ 전략 연구, 모의매매, 국내·미국 주식 근거 분석을 위한 개인용 로컬 프로그램입니다. Python/FastAPI와 React로 구성되며, 분석 AI는 Codex·OpenAI API·Claude API 중 선택할 수 있습니다.

**기본 실행은 합성 시세 + 모의매매입니다.** 테스트 통과는 프로그램 동작 검증이며 투자 수익률을 검증했다는 의미가 아닙니다. 과거 운영자의 계좌, 거래 내역, 뉴스 원문, 분석 결과와 인증 정보는 포함하지 않습니다.

## 제공 기능

- 뉴스·공시·시세 수집과 출처 검증을 거친 한국어 분석
- 분석 제공자·모델 선택, 구조화 응답 검증, 분석 캐시 및 재시도 기록
- SOXL 전략 백테스트, 비용을 반영한 모의 체결, 위험 제한, 연구 결과 비교
- 로컬 대시보드와 별도 엔진, 선택적 Discord 브리핑 및 주문 검토
- 별도 설정·사용자 확인이 필요한 실주문 코드 포함. 기본 데모 설치는 실주문을 활성화하지 않습니다.

## 빠른 시작 — Linux / WSL2

Python 3.11 이상과 Node.js 22 LTS를 준비하세요. 분석·브로커 공유 기능은 `fcntl` 등 POSIX 기능을 사용하므로 전체 구성은 Linux/WSL2를 권장합니다. Windows용 PowerShell 보조 스크립트도 있지만 이번 공개용 검증에서는 Windows 실행을 확인하지 않았습니다.

```bash
# 내려받은 프로젝트 폴더에서 실행
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
.venv/bin/python -m pip install --no-deps -e '.[dev]'
cp .env.example .env
chmod 600 .env
cd frontend
npm ci
npm run build
cd ..
```

다음 세 명령을 **서로 다른 터미널에서**, 프로젝트 루트를 기준으로 실행합니다.

```bash
# 터미널 1: 모의매매 엔진
.venv/bin/python -m backend.app.engine
```

```bash
# 터미널 2: 로컬 API
.venv/bin/python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

```bash
# 터미널 3: 웹 화면
cd frontend
npm run preview
```

브라우저에서 [대시보드](http://127.0.0.1:3000)를 열고 엔진 상태를 확인합니다. `.env`의 `DATA_SOURCE=demo`, `DRY_RUN=true`를 유지하면 증권사·AI 키 없이 데모를 사용할 수 있습니다. 기존 프로그램이 같은 포트에서 실행 중이면 먼저 그 실행 상태를 확인하세요. API와 화면은 로컬 전용이며 공개 서버로 노출하는 배포는 이 안내의 범위가 아닙니다.

종료할 때는 화면에서 엔진을 정지하고 각 터미널에서 Ctrl+C로 종료합니다. 실행 중 생성되는 파일은 `data/`에 저장됩니다. 동봉된 연구 페이지는 빈 상태 안내이며 본인의 데이터로 보고서를 생성해야 실제 결과가 표시됩니다.

## GPT / Claude 선택

[분석 AI 전환 안내](docs/AI_PROVIDERS.md)에 설정 예시, 연결 점검, 캐시 구분, 복구 방법, 다음 개발 에이전트를 위한 작업 절차를 담았습니다.

```bash
cp .env.analysis.example .env.analysis
chmod 600 .env.analysis
# 편집기로 제공자·모델·필요한 키 설정 후
.venv/bin/python -m scripts.check_analysis_provider
```

기본값은 기존 Codex 연결입니다. `openai`와 `anthropic`은 별도 API 키를 사용합니다. 모델 연결 확인을 위한 `--smoke` 옵션은 실제 호출이며 API 비용/사용량이 발생할 수 있습니다.

## 선택 기능

- **실제 시세:** `.env`의 빈 Toss 인증 항목을 본인 값으로 설정합니다. 제공되는 코드는 개인 계좌 없이도 데모를 실행할 수 있도록 분리돼 있습니다. 실주문 활성화는 데모 절차에 포함하지 않습니다.
- **Discord:** `.venv/bin/python -m pip install '.[discord]'`로 선택 의존성을 설치한 뒤 `.env`의 `DISCORD_APPLICATION_ID`를 본인의 앱 ID로 채웁니다. `.venv/bin/python -m scripts.setup_discord`는 토큰을 터미널에서 입력받고 연결을 확인합니다. 기존 운영자의 앱·채널·토큰은 제공하지 않습니다. 브리핑·예약·주문은 추가 설정이 필요한 기능입니다.
- **예약 실행:** `deploy/`에는 예시 서비스 파일이 있습니다. `/opt/soxl-research-terminal`을 실제 설치 위치로 수정해야 하며, 설치만으로 자동 등록되지는 않습니다. [배포 안내](deploy/README.md)를 먼저 읽으세요.

## 구조

| 경로 | 역할 |
| --- | --- |
| `backend/app/` | 분석, 데이터 검증, API, 모의·주문 처리 |
| `frontend/` | React 대시보드와 빈 상태 페이지 |
| `scripts/` | 설치·수집·연구·연결 점검 명령 |
| `tests/` | 합성 자료·모의 응답 기반 회귀 테스트 |
| `deploy/` | AI 분석 지침과 일반화한 Linux 서비스 예시 |
| `data/` | 실행 후 생성되는 개인 자료; Git 제외 |

## 검증

Discord 관련 테스트에는 선택 의존성도 필요합니다. 아래 첫 명령으로 함께 설치합니다.

```bash
.venv/bin/python -m pip install 'discord.py==2.7.1'
.venv/bin/python -B -m pytest tests/test_analysis_providers.py tests/test_briefing_runtime.py tests/test_briefing_auth_alert.py tests/test_morning_checkpoint.py tests/test_morning_screening.py tests/test_us_research_coverage.py tests/test_us_macro.py tests/test_exit_reviews.py tests/test_discord_setup.py tests/test_discord_commands.py tests/test_public_release.py -q
.venv/bin/python -m scripts.check_public_release
```

전체 테스트는 `pytest -q`로 실행할 수 있습니다. 일부 테스트는 Linux 프로세스·로컬 소켓 권한이 필요합니다. CI는 위 핵심 테스트와 프런트엔드 빌드를 실행하며, 실제 API 인증·시세 구독·발송·주문은 테스트하지 않습니다. 이 복사본의 확인 결과는 [공개용 구성·검증 기록](docs/PUBLIC_RELEASE.md)에 있습니다.

## GitHub에 올리기

이 폴더만 새 저장소의 루트로 사용합니다. 원본 운영 폴더나 과거 `.git`을 가져오지 마세요. `.env*` 실제 설정, `data/`, 스크린샷·로그·빌드 결과를 커밋하지 않습니다. [공개용 검사 도구](scripts/check_public_release.py)는 알려진 비밀키 패턴·금지 파일·개인 경로를 검사하지만, 모든 개인정보 유출을 탐지하는 보안 감사는 아닙니다.

새 GitHub 저장소를 만든 뒤 이 폴더에서 시작할 수 있습니다. 아래 원격 주소는 본인 저장소로 교체합니다.

```bash
git init -b main
git add .
git diff --cached --stat
# 올라갈 파일을 검토한 후
git commit -m "Initial public source snapshot"
git remote add origin https://github.com/YOUR_ACCOUNT/YOUR_REPOSITORY.git
git push -u origin main
```

현재 저장소 라이선스는 지정하지 않았습니다. 공개 배포에 사용할 라이선스는 소유자가 선택한 뒤 추가하세요. 포함된 외부 의존성은 각 패키지의 라이선스를 따릅니다.

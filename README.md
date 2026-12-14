# 키움 AI 자동매매 (kiwoom_ai_trader)

키움증권 **REST API** 기반 국내주식 단기/스윙 자동매매 **스타터 패키지**입니다.
정량 스크리너 → AI(뉴스·공시) 검토 → 리스크 점검 → 주문 → 청산 관리의 흐름을
모듈별로 나눠 두었고, **기본값은 모의투자(mock)** 입니다.

> ⚠️ **면책**: 이 코드는 투자 조언이 아니며, 어떤 형태의 수익도 보장하지 않습니다.
> 자동매매의 설정·실행·손실 책임은 전적으로 사용자에게 있습니다.
> 실전 전환 전 최소 2주 이상 모의투자로 검증하고, 소액부터 시작하세요.

---

## 처음이신가요? 매뉴얼·가이드 바로가기

처음 설치하는 분은 아래 문서를 위에서부터 순서대로 보세요. 이 README 는 전략 공식·API 명세·안전장치를 정리한 개발자용 문서이고, 설치와 운영은 문서 3종이 더 자세합니다.

| 문서 | 이런 분께 | 다루는 내용 |
|---|---|---|
| 📘 [사용법 매뉴얼](docs/사용법_매뉴얼.md) | 프로그램을 처음 켜 보는 분 (**여기서 시작**) | 3단계 실행 순서, `.env` 설정, 리스크 기본값, 대시보드 읽는 법, 실전 전환, 자주 겪는 문제 |
| 🪟 [윈도우 설정 가이드](docs/윈도우_설정_가이드.md) | 윈도우 PC 한 대에서 장중에 돌리는 분 | Python 설치, 가상환경, 키움 앱키/IP 등록, 방화벽, 절전 끄기, 작업 스케줄러 자동 시작 |
| 🐧 [리눅스 설정 가이드](docs/리눅스_설정_가이드.md) | 클라우드 서버에서 24시간 돌리는 분 | 오라클 클라우드 Always Free 준비, 타임존, systemd 상시 운영·타이머, SSH 터널로 대시보드 보기 |

- 로그인 없이 바로 내려받으려면 [Releases](releases/latest) 에서 `kiwoom_ai_trader.zip` 을 받으세요. 압축 안에 위 문서들이 함께 들어 있습니다.
- 같은 내용의 텍스트 파일(`사용법_매뉴얼.txt`, `윈도우_설정_가이드.txt`, `리눅스_설정_가이드.txt`)도 저장소 루트에 있습니다. 터미널이나 메모장에서 보기 편합니다.

---

## 1. 폴더 구조

```
kiwoom_ai_trader/
├─ main.py              # 장중 루프, 드라이런, 매매일지
├─ dashboard.py         # 모니터링 대시보드(표준 라이브러리 HTTP 서버)
├─ templates/
│  └─ dashboard.html    # 금융 터미널 스타일 UI(인라인 CSS/SVG, CDN 없음)
├─ config.py            # .env 로딩, 모드/리스크 설정, 실전 확인 문구
├─ kiwoom_client.py     # 토큰 발급·캐싱, 호출 제한, TR 래퍼(시세/일봉/잔고/주문)
├─ strategy.py          # 거래대금·추세·변동성 돌파/눌림목 스크리너
├─ ai_analyst.py        # 뉴스·공시 → 승인/신뢰도/리스크 플래그(엄격 JSON)
├─ risk_guard.py        # 킬 스위치, 중복 매수 방지, 수량 계산, 손절/트레일링
├─ models.py            # 공용 값 객체(일봉, 잔고, 주문 결과 등)
├─ requirements.txt
├─ .env.example         # 환경설정 예시(복사해서 .env 로)
├─ .gitignore
├─ docs/                # 사용법 매뉴얼 · 윈도우/리눅스 설정 가이드(마크다운)
├─ data/news/           # 종목별 뉴스·공시 입력(사용자가 채움)
├─ tests/               # test_smoke.py(핵심 로직) · test_dashboard.py(UI/서버)
└─ logs/                # 실행 시 생성: 매매일지, 상태, 로그, dashboard_state.json
```

---

## 2. 빠른 시작 (자격증명 없이 1분 점검)

```bash
cd kiwoom_ai_trader
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env        # 지금은 값 없이도 드라이런 가능
python3 main.py --dry-run --once
python3 dashboard.py --dry-run   # → http://127.0.0.1:8765
```

- `--dry-run` 은 **네트워크를 전혀 호출하지 않습니다.** 가상 일봉/가상 체결로
  스캔 → AI(규칙 기반) → 리스크 → 매수 → 일지 기록까지 전체 흐름을 확인합니다.
  장중 시각(10:30)으로 가정해 진입 시간 제한까지 함께 점검합니다.
- 결과는 콘솔 요약과 `logs/trade_journal.csv` 에 남습니다. `mode` 컬럼이
  `dry_run` 이므로 실제 주문과 구분됩니다.

테스트:

```bash
python3 -m unittest discover -s tests -v
```

---

## 3. 키움 REST API 준비 절차

1. **키움증권 계좌**를 준비합니다(비대면 개설 가능).
2. **키움 개발자 센터** <https://openapi.kiwoom.com> 에서 REST API 사용을 신청합니다.
3. **App Key / Secret Key** 를 발급합니다.
   - **모의투자용과 실전용은 별도**로 발급됩니다. 모드에 맞는 키를 쓰세요.
   - 키는 `.env` 에만 두고 절대 커밋하지 마세요(`.gitignore` 에 포함됨).
4. `.env` 에 값을 넣습니다.

   ```dotenv
   TRADING_MODE=mock
   KIWOOM_APP_KEY=발급받은_모의투자_앱키
   KIWOOM_SECRET_KEY=발급받은_모의투자_시크릿
   ```

5. 모의투자 계좌로 1회 실행해 잔고/시세가 정상인지 확인합니다.

   ```bash
   python3 main.py --once
   ```

> **모의투자 도메인은 KRX 만 지원합니다**(NXT/SOR 불가). `DMST_STEX_TP=KRX` 유지.

---

## 4. 주요 설정 (`.env`)

전체 항목과 설명은 `.env.example` 에 있습니다. 핵심만:

| 항목 | 기본값 | 의미 |
|---|---|---|
| `TRADING_MODE` | `mock` | `mock`(모의) / `real`(실전) |
| `REAL_TRADING_CONFIRM` | (빈값) | 실전 시 `I-UNDERSTAND-REAL-MONEY` 필수 |
| `MAX_POSITION_PCT` | `0.10` | 종목당 최대 비중 10% |
| `DAILY_LOSS_LIMIT_PCT` | `0.02` | 일일 손실 -2% 도달 시 신규 매수 중단 |
| `STOP_LOSS_PCT` | `0.03` | 기계적 손절 -3% |
| `TRAILING_TRIGGER_PCT` | `0.05` | +5% 도달 후 트레일링 시작 |
| `TRAILING_GAP_PCT` | `0.02` | 고점 대비 -2% 이탈 시 익절 |
| `ENTRY_START` / `ENTRY_END` | `09:05` / `15:10` | 신규 진입 시간 제한 |
| `MAX_RPS` | `4` | 초당 API 호출 수(공식 5회보다 여유) |
| `AI_MIN_CONFIDENCE` | `60` | AI 신뢰도가 이보다 낮으면 매수 안 함 |

### 실전 전환 (두 개의 잠금장치)

```dotenv
TRADING_MODE=real
REAL_TRADING_CONFIRM=I-UNDERSTAND-REAL-MONEY
KIWOOM_APP_KEY=실전_앱키
KIWOOM_SECRET_KEY=실전_시크릿
```

문구가 없거나 다르면 `config.py` 가 **실행 자체를 거부**합니다. 주문 직전에도
한 번 더 확인합니다. 그래도 실수 가능성은 남아 있으니, 실전 첫날은
`MAX_POSITION_PCT` 를 0.03~0.05 로 낮추고 종목 수(`MAX_POSITIONS`)도 1~2로 줄이세요.

---

## 5. 안전장치 요약

| 장치 | 동작 | 위치 |
|---|---|---|
| 모의투자 기본값 | `TRADING_MODE=mock` | `config.py` |
| 실전 확인 문구 | 문구 없으면 실행/주문 거부 | `config.py`, `kiwoom_client.py` |
| 일일 손실 킬 스위치 | -2% 도달 시 당일 신규 매수 중단(청산은 계속) | `risk_guard.py` |
| 연속 API 오류 킬 스위치 | 5회 연속 오류 시 중단 | `risk_guard.py` |
| 중복 매수 방지 | 보유/미체결/당일 매수 이력 확인 | `risk_guard.py` |
| 종목당 비중 제한 | 총자산 10% 이내로 수량 계산 | `risk_guard.py` |
| 손절/트레일링 | -3% 손절, +5% 후 고점 -2% 익절 | `risk_guard.py` |
| 진입 시간 제한 | 09:05~15:10 외 신규 매수 금지 | `risk_guard.py` |
| 주문 재시도 금지 | 전송 오류 시 중복 주문 방지를 위해 자동 재시도 안 함 | `kiwoom_client.py` |
| AI fail-closed | JSON 형식 위반/호출 실패 시 매수 거부 | `ai_analyst.py` |
| 상태 영속화 | 킬 스위치/일 시작 자산을 `logs/state.json` 에 저장 | `main.py` |

킬 스위치를 수동으로 풀려면(당일):

```bash
python3 main.py --clear-halt
```

---

## 6. 전략 로직 (`strategy.py`)

1. **유니버스**: 거래대금 상위 30종목(ka10032). 관리종목·ETF/ETN·스팩·동전주 제외.
2. **추세 필터**: 현재가 > 20일선, 20일선 상승/횡보, 20일선 대비 이격 +15% 이내.
3. **진입 패턴**
   - **변동성 돌파**: 현재가가 전일 고가를 넘고, 당일 상승률 0.3~8%.
     참고선 = `전일 시가 + k × 전일 변동폭`(k 기본 0.5).
   - **눌림목**: 상승 추세에서 5일선 부근(-2%~+0.5%)까지 눌린 뒤 전일 종가 위로 반등.
4. **계획 가격**: 손절 = 진입가 × (1 - 0.03), 목표 = 진입가 + 1.5 × (진입가 - 손절가).
   실제 청산은 트레일링/손절 규칙이 담당하며, 목표가는 계획 참고값입니다.
5. **정량 점수(0~100)**: 유동성 25 + 추세 25 + 모멘텀 25 + 변동성 25.
   기본 60점 미만은 후보에서 제외합니다.

---

## 7. AI 애널리스트 (`ai_analyst.py`)

- 정량 통과 종목에 대해 **뉴스·공시 요약만** 입력으로 받아 아래 JSON 만 요구합니다.

  ```json
  {"approve": true, "confidence": 72, "risk_flags": [], "summary": "악재 없음"}
  ```

- `approve`(bool), `confidence`(0~100), `risk_flags`(문자열 배열), `summary`만 허용.
  키가 다르거나 타입이 틀리면 **매수 거부**합니다.
- **AI 는 목표가/수량/주문가격을 계산하지 않습니다.** 그 값은 코드가 계산합니다.
- OpenAI 호환 API(`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `AI_MODEL`)를 사용합니다.
  키가 없으면 **규칙 기반 fallback**(악재 키워드 차단 + 낮은 신뢰도)으로 동작합니다.
- 뉴스 입력: `data/news/{종목코드}.json` (형식은 `data/news/README.md`).
  뉴스가 없으면 신뢰도 40 → 기본 임계값 60 에서 매수하지 않습니다.

> 규칙 기반 fallback 은 "유상증자 철회" 같은 문맥을 구분하지 못합니다.
> 실전 전에는 LLM 검토 또는 사람의 확인을 붙이는 것을 권합니다.

---

## 8. 매매일지·로그

| 파일 | 내용 |
|---|---|
| `logs/trade_journal.csv` | AI 판단, 매수/매도, 보류 사유, 신뢰도, 주문번호, 손익률 |
| `logs/dashboard_state.json` | 대시보드용 스냅샷(계좌·보유·리스크·AI 로그·자산 곡선) |
| `logs/state.json` | 거래일, 일 시작 자산, 킬 스위치, 당일 매수 이력 |
| `logs/trader_YYYYMMDD.log` | 실행 로그(오류 포함) |
| `.token_cache.json` | 접근토큰 캐시(0600, gitignore) |

CSV 컬럼: `ts, mode, event, code, name, side, qty, price, amount, reason,
ai_confidence, ai_flags, order_no, pnl_pct, equity`.
`event` 는 `AI / BUY / SELL / REJECT / HALT / ERROR` 입니다.

---

## 9. 모니터링 대시보드

자격증명 없이 **샘플 화면**부터 바로 확인할 수 있습니다.

```bash
python3 dashboard.py --dry-run
# → http://127.0.0.1:8765
```

실제 엔진이 기록한 상태를 보려면(엔진을 먼저 한 번 실행한 뒤):

```bash
python3 main.py --dry-run --once     # logs/dashboard_state.json 생성
python3 dashboard.py                 # 같은 상태를 실시간 화면으로
```

옵션:

```bash
python3 dashboard.py --dry-run --generate-only   # 샘플 상태만 생성하고 종료
python3 dashboard.py --port 8766 --refresh 5     # 포트/자동 새로고침(초)
python3 dashboard.py --open                      # 기본 브라우저 자동 열기
```

**화면 구성**

| 영역 | 내용 |
|---|---|
| 상단 | 모의/실전/드라이런 배지, 킬 스위치 상태, LIVE 시계 |
| KPI 카드 | 총 평가자산(자산 곡선 스파크라인), 예수금, 일일 실현·평가 손익, 킬 스위치 |
| 보유 종목 | 매수가·현재가·수익률·손절가(-3%)·트레일링(+5% 후 고점 -2%)·가격 위치 게이지 |
| AI 로그 | 종목별 신뢰도 링(0~100), 승인/보류 배지, 판단 사유, 리스크 태그 |
| 주문 | 최근 주문·체결·미체결(매매일지 + 상태 파일 연동) |
| 우측 | 일일 손실 한도 반원 게이지, 리스크 규칙, 세션 통계, 데이터 경로 |

- `dashboard.py` 는 **읽기 전용**이며 주문/설정 변경 API 가 없습니다.
- 기본 바인딩은 `127.0.0.1:8765` 입니다. 계좌 정보가 보이므로 **외부에 공개하지 마세요**
  (`--host 0.0.0.0` 은 본인 책임하에, 방화벽/터널 인증과 함께).
- 5~10초마다 `/api/state` 를 조회해 `generated_at` 이 바뀌면 페이지를 새로고침합니다.
- 데이터 파일: `logs/dashboard_state.json`(계좌·보유·AI·곡선), `logs/trade_journal.csv`(주문 이력).
- `--dry-run` 은 데모용입니다. 엔진이 실시간으로 쓰는 `logs/dashboard_state.json` 을 샘플로
  덮어쓰므로, 실제 모니터링 중에는 `python dashboard.py` 만 사용하세요.
- `--dry-run` 은 기존 `trade_journal.csv` 가 있으면 **덮어쓰지 않습니다**(샘플 상태만 갱신).

---

## 10. 실행 명령 정리

```bash
python3 main.py --dry-run --once          # 네트워크 없이 1회 점검
python3 main.py --once                    # 모의투자로 1회 스캔/주문
python3 main.py                           # 장중 루프(09:00~15:20)
python3 main.py --symbols 005930,000660   # 지정 종목만 스캔
python3 main.py --no-ai --once            # LLM 없이 규칙 기반만
python3 main.py --clear-halt              # 당일 킬 스위치 해제
python3 dashboard.py --dry-run            # 모니터링 대시보드(샘플) → http://127.0.0.1:8765
python3 dashboard.py                      # 실제 상태 대시보드
```

---

## 11. 실전 전환 체크리스트

- [ ] 모의투자로 **2주 이상** 장중 연속 실행(재연결, 장 마감, 예외 로그 확인)
- [ ] `logs/trade_journal.csv` 로 진입/청산 규칙이 의도대로 동작하는지 확인
- [ ] 손절이 실제로 체결되는지(시장가 매도) 확인 — 유동성 낮은 종목 제외
- [ ] 뉴스/공시 입력이 최신인지, AI 출력이 규칙대로 JSON 인지 확인
- [ ] `REAL_TRADING_CONFIRM` 문구와 **실전용** 앱키/시크릿 입력
- [ ] `MAX_POSITION_PCT`·`MAX_POSITIONS` 를 소액으로 축소(예: 3~5%, 1~2종목)
- [ ] 계좌의 수수료·세금·슬리피지를 감안해 손익비 재확인
- [ ] 장 마감 전 미체결 주문 처리 방침 결정(이 코드는 자동 취소하지 않음)
- [ ] 키움/거래소의 **알고리즘 계좌 등록** 대상인지 확인(규정상 등록될 수 있음)
- [ ] PC 절전/네트워크 단절 대비(재시작 시 `logs/state.json` 으로 킬 스위치 유지)

---

## 12. 키움 REST API 명세 버전 고지 (중요)

이 패키지의 TR 코드·URL·필드명은 **2026-12-08** 기준 공식 가이드
(<https://openapi.kiwoom.com>)로 작성했습니다. 키움은 예고 없이 명세를 바꿀 수
있으므로 **실행 전 공식 가이드와 아래 표를 대조**하세요.

| TR | 경로 | 용도 |
|---|---|---|
| `au10001` | `/oauth2/token` | 접근토큰 발급 |
| `ka00001` | `/api/dostk/acnt` | 계좌번호 |
| `ka10001` | `/api/dostk/stkinfo` | 주식 기본정보 |
| `ka10032` | `/api/dostk/rkinfo` | 거래대금 상위 |
| `ka10081` | `/api/dostk/chart` | 일봉 차트 |
| `kt00018` | `/api/dostk/acnt` | 계좌평가잔고 |
| `kt00005` | `/api/dostk/acnt` | 체결잔고(예수금/주문가능현금) |
| `ka10075` | `/api/dostk/acnt` | 미체결 |
| `ka10076` | `/api/dostk/acnt` | 체결 |
| `kt10000` / `kt10001` | `/api/dostk/ordr` | 매수 / 매도 |

### 자주 걸리는 지점(코드에서 처리함)

- **모든 수치가 문자열**이고 가격에는 방향 부호(`+`/`-`)가 붙습니다. 가격은 절댓값으로 씁니다.
- **잔고의 종목코드는 `A005930`** 처럼 접두어가 붙습니다. 주문에는 6자리만 넣습니다.
- **`trde_prica`(거래대금)는 백만 원 단위**입니다. 원 단위로 착각하면 100만 배 오차.
- **업무 오류도 HTTP 200** 으로 옵니다. `return_code` 를 반드시 확인해야 합니다.
- **연속조회**: 응답 헤더 `cont-yn`/`next-key` 를 다음 요청에 넣어야 누락이 없습니다.
- **호출 한도**: 대부분 TR 초당 5회, `kt00018` 은 초당 1회. 429 가 나면 백오프 후 재시도합니다.
- **모의투자 도메인은 KRX 만** 지원합니다.
- **주문 결과 불확실 시 재시도 금지**: 네트워크 오류로 응답을 못 받으면 중복 주문을 막기 위해
  `OrderUncertainError` 를 내고 킬 스위치를 켭니다. 미체결/체결 내역을 직접 확인하세요.

---

## 13. 트러블슈팅

| 증상 | 확인할 것 |
|---|---|
| `[설정 오류] TRADING_MODE=real ...` | `REAL_TRADING_CONFIRM` 문구 입력 |
| `KIWOOM_APP_KEY ... 없습니다` | `.env` 위치(프로젝트 루트), 키 오타, 모의/실전 키 혼용 |
| HTTP 401 | 토큰 만료/키 불일치 → `.token_cache.json` 삭제 후 재실행 |
| HTTP 429 | 다른 프로그램과 동시 호출, `MAX_RPS` 하향 |
| `return_code != 0` | `return_msg` 확인(주문가능금액, 종목코드, 거래소 구분 등) |
| 매수 후보가 안 나옴 | 장중인지, 거래대금 기준(`MIN_TRADING_VALUE_KRW`), 점수 기준 확인 |
| AI가 계속 거부 | `OPENAI_API_KEY`, JSON 형식, 뉴스 파일 존재/악재 키워드 확인 |
| 대시보드 접속 안 됨 | `python dashboard.py --dry-run` 실행 여부, 포트 충돌 시 `--port 8766`, 방화벽 |
| 대시보드가 빈 화면 | `logs/dashboard_state.json` 존재 여부(엔진 1회 실행 또는 `--dry-run`) |
| 드라이런이 매수 안 함 | 정상일 수 있음 — 후보 점수/신뢰도 로그 확인(가상 데이터는 매일 달라짐) |

---

## 14. 다음 단계(권장)

- **백테스트**: `strategy.py` 는 순수 계산 모듈이라 과거 일봉으로 쉽게 검증할 수 있습니다.
- **실시간 시세**: 키움 WebSocket(실시간 체결)로 폴링 주기를 줄이기.
- **뉴스 수집기**: DART 공시/뉴스 API 를 붙여 `data/news/` 를 자동 갱신.
- **알림**: 텔레그램/슬랙으로 체결·킬 스위치 알림.
- **장 마감 정리**: 15:20 이후 미체결 취소(`kt10003`) 정책 추가.

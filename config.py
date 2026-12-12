"""전역 설정 모듈.

설계 원칙
---------
1. 기본 매매 모드는 **모의투자(mock)** 다. 실전(real)은 `.env` 의
   ``REAL_TRADING_CONFIRM`` 에 정해진 확인 문구를 넣어야만 켜진다.
2. 리스크 파라미터(종목당 비중, 일일 손실 한도, 손절/트레일링, 진입 시간)는
   모두 이 파일에서 한 번만 정의하고 다른 모듈은 Settings 를 통해서만 읽는다.
3. 값은 ``.env`` 또는 OS 환경변수에서 읽는다. ``.env`` 가 없으면 아래 기본값을 쓴다.

주의
----
- 키움 REST API 의 엔드포인트/필드명은 공식 가이드 개정으로 바뀔 수 있다.
  관련 고지는 ``kiwoom_client.py`` 상단과 ``README.md`` 에 함께 적어 두었다.
- 이 파일은 네트워크를 사용하지 않는다(설정 로딩만 담당).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Final, Literal, cast

# ---------------------------------------------------------------------------
# 상수
# ---------------------------------------------------------------------------

TradingMode = Literal["mock", "real"]

#: 프로젝트 루트(이 파일이 있는 디렉터리)
BASE_DIR: Final[Path] = Path(__file__).resolve().parent

#: 실전 모드 확인 문구. 실수로 실계좌 주문이 나가는 것을 막기 위한 두 번째 잠금장치.
REAL_TRADING_CONFIRM_PHRASE: Final[str] = "I-UNDERSTAND-REAL-MONEY"

#: 키움 REST API 도메인(공식 가이드 기준, 2026-12 확인)
KIWOOM_BASE_URL_REAL: Final[str] = "https://api.kiwoom.com"
KIWOOM_BASE_URL_MOCK: Final[str] = "https://mockapi.kiwoom.com"

#: TR 별 호출 한도(초당). 명세상 대부분 초당 5회지만 kt00018 은 초당 1회다.
#: 전역 한도(MAX_RPS, 기본 4)보다 낮은 값만 여기에 적는다.
TR_RATE_OVERRIDES: Final[dict[str, float]] = {
    "kt00018": 1.0,  # 계좌평가잔고내역요청 — 공식 가이드 '초당 1회'
    "kt00005": 1.0,  # 체결잔고요청(예수금/주문가능현금)
}


class ConfigError(RuntimeError):
    """설정이 잘못되었거나 위험한 조합일 때 발생한다."""


# ---------------------------------------------------------------------------
# .env 로딩 / 환경변수 파싱 헬퍼
# ---------------------------------------------------------------------------


def _load_env_file(path: Path) -> None:
    """``.env`` 를 읽어 환경변수로 올린다.

    python-dotenv 가 설치되어 있으면 그것을 쓰고, 없으면 아주 단순한
    ``KEY=VALUE`` 파서로 대체한다(따옴표/주석 정도만 처리).
    이미 설정된 OS 환경변수는 덮어쓰지 않는다.
    """
    if not path.exists():
        return

    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]
    except ImportError:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)
        return

    load_dotenv(path, override=False)


def _env_str(key: str, default: str) -> str:
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


def _env_float(key: str, default: float) -> float:
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip().replace(",", ""))
    except ValueError as exc:
        raise ConfigError(f"환경변수 {key} 값이 숫자가 아닙니다: {raw!r}") from exc


def _env_int(key: str, default: int) -> int:
    return int(_env_float(key, float(default)))


def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "t", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "f", "no", "n", "off"}:
        return False
    raise ConfigError(f"환경변수 {key} 값이 불리언이 아닙니다: {raw!r}")


def _env_time(key: str, default: str) -> time:
    raw = _env_str(key, default)
    try:
        hour, minute = raw.split(":")[:2]
        return time(int(hour), int(minute))
    except (ValueError, IndexError) as exc:
        raise ConfigError(f"환경변수 {key} 는 HH:MM 형식이어야 합니다: {raw!r}") from exc


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """애플리케이션 전체 설정.

    모든 필드는 기본값을 가지며, ``Settings.load()`` 가 ``.env``/환경변수로 덮어쓴 뒤
    ``validate()`` 로 위험한 조합을 걸러낸다.
    """

    # --- 모드 / 자격증명 ---------------------------------------------------
    trading_mode: TradingMode = "mock"
    real_trading_confirm: str = ""
    kiwoom_app_key: str = ""
    kiwoom_secret_key: str = ""

    # --- 거래소 구분 -------------------------------------------------------
    #: 주문/잔고 조회에 쓰는 국내 거래소 구분. KRX / NXT / SOR
    dmst_stex_tp: str = "KRX"

    # --- API 통신 ---------------------------------------------------------
    max_rps: float = 4.0  # 전역 초당 호출 수(공식 한도 5회보다 여유 있게)
    request_timeout_sec: float = 10.0
    max_retries: int = 3
    token_refresh_margin_sec: int = 1800  # 만료 30분 전 자동 갱신

    # --- 리스크 관리 -------------------------------------------------------
    max_position_pct: float = 0.10        # 종목당 최대 비중 10%
    daily_loss_limit_pct: float = 0.02    # 일일 최대 손실 -2.0% (도달 시 신규 매수 중단)
    stop_loss_pct: float = 0.03           # 기계적 손절 -3.0%
    trailing_trigger_pct: float = 0.05    # +5% 도달 후
    trailing_gap_pct: float = 0.02        # 고점 대비 -2% 이탈 시 익절
    max_api_errors: int = 5               # 연속 API 오류 허용 횟수(초과 시 킬 스위치)
    max_positions: int = 5                # 동시 보유 종목 수
    cash_buffer_pct: float = 0.05         # 최소 현금 여유(평가금액 대비)

    # --- 시간 제한 ---------------------------------------------------------
    entry_start: time = time(9, 5)        # 신규 진입 시작
    entry_end: time = time(15, 10)        # 신규 진입 마감
    market_close: time = time(15, 20)     # 이 시각 이후에는 청산 관리도 중단

    # --- 전략 -------------------------------------------------------------
    universe_size: int = 30               # 거래대금 상위 몇 종목까지 볼지
    top_candidates: int = 3               # 1회 스캔에서 매수 후보 최대 수
    min_trading_value_krw: float = 10_000_000_000.0  # 최소 거래대금 100억 원
    breakout_k: float = 0.5               # 전일 변동성 돌파 계수
    min_reward_risk: float = 1.5          # 최소 손익비(목표가 산정용)
    max_extension_pct: float = 0.15       # 20일선 대비 최대 이격(+15%)
    min_quant_score: float = 60.0         # 정량 스크리너 최소 점수(0~100)
    scan_interval_sec: int = 300          # 종목 스캔 주기(초) — 매 루프마다 스캔하지 않음

    # --- 주문 -------------------------------------------------------------
    buy_slippage_pct: float = 0.001       # 매수 지정가에 더하는 슬리피지(0.1%)
    sell_market_order: bool = True        # 손절/익절 매도는 시장가(체결 우선)

    # --- AI 애널리스트 -----------------------------------------------------
    ai_enabled: bool = True
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    ai_model: str = "gpt-4o-mini"
    ai_timeout_sec: float = 20.0
    ai_min_confidence: int = 60           # 이 점수 미만이면 매수하지 않음

    # --- 실행 -------------------------------------------------------------
    poll_interval_sec: int = 30
    news_dir: str = "data/news"
    log_dir: str = "logs"
    timezone: str = "Asia/Seoul"

    # ------------------------------------------------------------------
    # 로딩/검증
    # ------------------------------------------------------------------
    @classmethod
    def load(cls, env_file: Path | None = None) -> "Settings":
        """``.env`` 와 환경변수로부터 Settings 를 만든다."""
        _load_env_file(env_file or (BASE_DIR / ".env"))

        settings = cls(
            trading_mode=cast(TradingMode, _env_str("TRADING_MODE", "mock").lower()),
            real_trading_confirm=_env_str("REAL_TRADING_CONFIRM", ""),
            kiwoom_app_key=_env_str("KIWOOM_APP_KEY", ""),
            kiwoom_secret_key=_env_str("KIWOOM_SECRET_KEY", ""),
            dmst_stex_tp=_env_str("DMST_STEX_TP", "KRX").upper(),
            max_rps=_env_float("MAX_RPS", 4.0),
            request_timeout_sec=_env_float("REQUEST_TIMEOUT_SEC", 10.0),
            max_retries=_env_int("MAX_RETRIES", 3),
            token_refresh_margin_sec=_env_int("TOKEN_REFRESH_MARGIN_SEC", 1800),
            max_position_pct=_env_float("MAX_POSITION_PCT", 0.10),
            daily_loss_limit_pct=_env_float("DAILY_LOSS_LIMIT_PCT", 0.02),
            stop_loss_pct=_env_float("STOP_LOSS_PCT", 0.03),
            trailing_trigger_pct=_env_float("TRAILING_TRIGGER_PCT", 0.05),
            trailing_gap_pct=_env_float("TRAILING_GAP_PCT", 0.02),
            max_api_errors=_env_int("MAX_API_ERRORS", 5),
            max_positions=_env_int("MAX_POSITIONS", 5),
            cash_buffer_pct=_env_float("CASH_BUFFER_PCT", 0.05),
            entry_start=_env_time("ENTRY_START", "09:05"),
            entry_end=_env_time("ENTRY_END", "15:10"),
            market_close=_env_time("MARKET_CLOSE", "15:20"),
            universe_size=_env_int("UNIVERSE_SIZE", 30),
            top_candidates=_env_int("TOP_CANDIDATES", 3),
            min_trading_value_krw=_env_float("MIN_TRADING_VALUE_KRW", 10_000_000_000.0),
            breakout_k=_env_float("BREAKOUT_K", 0.5),
            min_reward_risk=_env_float("MIN_REWARD_RISK", 1.5),
            max_extension_pct=_env_float("MAX_EXTENSION_PCT", 0.15),
            min_quant_score=_env_float("MIN_QUANT_SCORE", 60.0),
            scan_interval_sec=_env_int("SCAN_INTERVAL_SEC", 300),
            buy_slippage_pct=_env_float("BUY_SLIPPAGE_PCT", 0.001),
            sell_market_order=_env_bool("SELL_MARKET_ORDER", True),
            ai_enabled=_env_bool("AI_ENABLED", True),
            openai_api_key=_env_str("OPENAI_API_KEY", ""),
            openai_base_url=_env_str("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            ai_model=_env_str("AI_MODEL", "gpt-4o-mini"),
            ai_timeout_sec=_env_float("AI_TIMEOUT_SEC", 20.0),
            ai_min_confidence=_env_int("AI_MIN_CONFIDENCE", 60),
            poll_interval_sec=_env_int("POLL_INTERVAL_SEC", 30),
            news_dir=_env_str("NEWS_DIR", "data/news"),
            log_dir=_env_str("LOG_DIR", "logs"),
            timezone=_env_str("TIMEZONE", "Asia/Seoul"),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        """위험한 설정 조합을 실행 전에 차단한다."""
        if self.trading_mode not in ("mock", "real"):
            raise ConfigError(
                f"TRADING_MODE 는 mock 또는 real 이어야 합니다: {self.trading_mode!r}"
            )

        if self.trading_mode == "real":
            if self.real_trading_confirm != REAL_TRADING_CONFIRM_PHRASE:
                raise ConfigError(
                    "TRADING_MODE=real 은 실제 계좌로 주문이 나가는 설정입니다.\n"
                    f"정말 실행하려면 .env 에 REAL_TRADING_CONFIRM={REAL_TRADING_CONFIRM_PHRASE} "
                    "를 넣으세요. (모의투자는 TRADING_MODE=mock)"
                )
            if not self.kiwoom_app_key or not self.kiwoom_secret_key:
                raise ConfigError("실전 모드에서는 KIWOOM_APP_KEY / KIWOOM_SECRET_KEY 가 필요합니다.")

        if not 0.0 < self.max_position_pct <= 1.0:
            raise ConfigError("MAX_POSITION_PCT 는 0 초과 1 이하이어야 합니다.")
        if not 0.0 < self.daily_loss_limit_pct < 1.0:
            raise ConfigError("DAILY_LOSS_LIMIT_PCT 는 0 초과 1 미만이어야 합니다.")
        if not 0.0 < self.stop_loss_pct < 1.0:
            raise ConfigError("STOP_LOSS_PCT 는 0 초과 1 미만이어야 합니다.")
        if not 0.0 < self.trailing_trigger_pct < 1.0:
            raise ConfigError("TRAILING_TRIGGER_PCT 는 0 초과 1 미만이어야 합니다.")
        if not 0.0 < self.trailing_gap_pct < 1.0:
            raise ConfigError("TRAILING_GAP_PCT 는 0 초과 1 미만이어야 합니다.")
        if not 0.0 <= self.cash_buffer_pct < 1.0:
            raise ConfigError("CASH_BUFFER_PCT 는 0 이상 1 미만이어야 합니다.")
        if self.max_rps <= 0:
            raise ConfigError("MAX_RPS 는 0보다 커야 합니다.")
        if self.max_positions < 1:
            raise ConfigError("MAX_POSITIONS 는 1 이상이어야 합니다.")
        if self.entry_start >= self.entry_end:
            raise ConfigError("ENTRY_START 는 ENTRY_END 보다 빨라야 합니다.")
        if self.entry_end > self.market_close:
            raise ConfigError("ENTRY_END 는 MARKET_CLOSE 보다 늦을 수 없습니다.")
        if not 0 <= self.ai_min_confidence <= 100:
            raise ConfigError("AI_MIN_CONFIDENCE 는 0~100 이어야 합니다.")
        if self.dmst_stex_tp not in ("KRX", "NXT", "SOR"):
            raise ConfigError("DMST_STEX_TP 는 KRX / NXT / SOR 중 하나여야 합니다.")

    # ------------------------------------------------------------------
    # 파생 경로/속성
    # ------------------------------------------------------------------
    @property
    def is_real(self) -> bool:
        return self.trading_mode == "real"

    @property
    def is_mock(self) -> bool:
        return self.trading_mode == "mock"

    @property
    def base_url(self) -> str:
        """모드에 맞는 키움 REST API 도메인."""
        return KIWOOM_BASE_URL_REAL if self.is_real else KIWOOM_BASE_URL_MOCK

    @property
    def log_path(self) -> Path:
        return BASE_DIR / self.log_dir

    @property
    def journal_path(self) -> Path:
        return self.log_path / "trade_journal.csv"

    @property
    def state_path(self) -> Path:
        return self.log_path / "state.json"

    @property
    def token_cache_path(self) -> Path:
        # 접근토큰은 절대 저장소에 커밋되지 않도록 프로젝트 루트에 두고 0600 으로 저장한다.
        return BASE_DIR / ".token_cache.json"

    @property
    def news_path(self) -> Path:
        return BASE_DIR / self.news_dir

    @property
    def tr_rate_limits(self) -> dict[str, float]:
        """TR 별 추가 호출 제한(전역 한도보다 낮은 것만)."""
        return {tr: rps for tr, rps in TR_RATE_OVERRIDES.items() if rps < self.max_rps}

    def ensure_dirs(self) -> None:
        """로그/뉴스 디렉터리를 만든다."""
        self.log_path.mkdir(parents=True, exist_ok=True)
        self.news_path.mkdir(parents=True, exist_ok=True)

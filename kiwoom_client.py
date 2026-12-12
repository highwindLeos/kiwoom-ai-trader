"""키움증권 REST API 클라이언트.

[엔드포인트/필드명 버전 고지 — 반드시 읽어 주세요]
---------------------------------------------------
이 파일의 TR 코드·URL·요청/응답 필드명은 **2026-12-08 시점** 키움증권 REST API
공식 가이드(https://openapi.kiwoom.com)와 공식 Postman 컬렉션을 기준으로 작성했다.
키움은 별도 공지 없이 필드명/코드값/한도를 바꿀 수 있으므로, 실제 주문 전에
아래 표와 공식 가이드를 다시 대조해야 한다.

    TR        경로                  용도
    au10001   /oauth2/token         접근토큰 발급
    ka00001   /api/dostk/acnt       계좌번호 조회
    ka10001   /api/dostk/stkinfo    주식 기본정보(현재가/거래량/시총 등)
    ka10032   /api/dostk/rkinfo     거래대금 상위(후보 발굴)
    ka10081   /api/dostk/chart      주식 일봉 차트
    kt00018   /api/dostk/acnt       계좌평가잔고내역(보유 종목)
    kt00005   /api/dostk/acnt       체결잔고(예수금/주문가능현금)
    ka10075   /api/dostk/acnt       미체결 주문
    ka10076   /api/dostk/acnt       체결 내역
    kt10000   /api/dostk/ordr       주식 매수 주문
    kt10001   /api/dostk/ordr       주식 매도 주문

알려진 함정(코드에서 이미 처리함)
- 모든 수치는 문자열로 오고 부호(+/-)가 붙는다. 가격은 ``abs()`` 로 방향 부호를 떼어 쓴다.
- kt00018 의 종목코드는 ``A005930`` 처럼 접두어가 붙는다. 주문에는 6자리 코드만 넣는다.
- 일봉/거래대금의 ``trde_prica`` 는 **백만 원** 단위다(원 단위로 착각하면 100만 배 오차).
- 업무 오류도 HTTP 200 으로 오며 ``return_code`` 로 판별해야 한다.
- 미체결/체결은 응답 헤더 ``cont-yn``/``next-key`` 로 이어 받아야 누락이 없다.
- 모의투자 도메인은 KRX 만 지원한다(NXT/SOR 불가).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import requests

from config import Settings
from models import (
    AccountBalance,
    DailyBar,
    MarketRow,
    OrderResult,
    Position,
    Side,
    UnfilledOrder,
)

logger = logging.getLogger(__name__)

#: 이 클라이언트가 대조한 공식 명세 시점(README 고지와 동일하게 유지)
API_SPEC_CHECKED_AT: Final[str] = "2026-12-08"

TOKEN_PATH: Final[str] = "/oauth2/token"
REVOKE_PATH: Final[str] = "/oauth2/revoke"

TR_PATHS: Final[dict[str, str]] = {
    "au10001": TOKEN_PATH,
    "ka00001": "/api/dostk/acnt",
    "ka10001": "/api/dostk/stkinfo",
    "ka10032": "/api/dostk/rkinfo",
    "ka10081": "/api/dostk/chart",
    "kt00018": "/api/dostk/acnt",
    "kt00005": "/api/dostk/acnt",
    "ka10075": "/api/dostk/acnt",
    "ka10076": "/api/dostk/acnt",
    "kt10000": "/api/dostk/ordr",
    "kt10001": "/api/dostk/ordr",
}

#: 성공으로 간주하는 return_code 값(정수 0 / 문자열 "0")
_OK_CODES: Final[frozenset[Any]] = frozenset({0, "0"})


# ---------------------------------------------------------------------------
# 예외
# ---------------------------------------------------------------------------


class KiwoomError(RuntimeError):
    """키움 클라이언트 공통 예외."""


class KiwoomAuthError(KiwoomError):
    """앱키/시크릿 오류, 토큰 발급 실패 등."""


class KiwoomAPIError(KiwoomError):
    """TR 응답의 return_code 가 0 이 아닌 업무 오류."""

    def __init__(self, api_id: str, code: Any, message: str) -> None:
        super().__init__(f"[{api_id}] return_code={code} {message}")
        self.api_id = api_id
        self.code = code
        self.message = message


class KiwoomRateLimitError(KiwoomError):
    """HTTP 429(호출 한도 초과)가 재시도 후에도 계속될 때."""


class KiwoomNetworkError(KiwoomError):
    """연결/타임아웃 등 전송 계층 오류."""


class OrderUncertainError(KiwoomError):
    """주문 요청의 결과를 확정할 수 없음(중복 주문 위험 → 자동 재시도 금지)."""


# ---------------------------------------------------------------------------
# 숫자/코드 파싱 헬퍼
# ---------------------------------------------------------------------------


def to_float(value: Any) -> float:
    """키움 응답의 문자열 수치를 float 로. 부호/쉼표/0 패딩/빈값을 처리."""
    if value is None:
        return 0.0
    text = str(value).strip().replace(",", "")
    if text in ("", "-", "+", "None"):
        return 0.0
    try:
        return float(text)
    except ValueError:
        logger.debug("숫자 변환 실패: %r", value)
        return 0.0


def to_price(value: Any) -> float:
    """가격 필드용. 키움 가격의 +/- 는 '전일 대비 방향'이므로 절댓값을 쓴다."""
    return abs(to_float(value))


def to_int(value: Any) -> int:
    return int(to_float(value))


def normalize_code(raw: Any) -> str:
    """``A005930`` → ``005930``. 주문/차트용 6자리 코드로 정규화한다.

    접두어 A(주식)/J(ELW)/Q(ETN)는 잔고 응답에만 붙는다. ELW/ETN 은 이 봇의
    대상이 아니므로 여기서는 접두어만 떼고, 필요하면 호출부에서 종류를 확인한다.
    """
    code = str(raw or "").strip().upper()
    if len(code) == 7 and code[0] in {"A", "J", "Q"}:
        return code[1:]
    return code


# ---------------------------------------------------------------------------
# 호출 제한기
# ---------------------------------------------------------------------------


class RateLimiter:
    """초당 호출 수 제한기(스레드 안전, 호출 간 최소 간격을 강제).

    슬라이딩 윈도우 대신 "다음 호출 허용 시각"을 밀어 두는 방식이라
    버스트 없이 일정 간격으로 호출한다. 기본 4 rps 면 0.25초 간격.
    """

    def __init__(self, max_calls_per_sec: float, name: str = "global") -> None:
        if max_calls_per_sec <= 0:
            raise ValueError("max_calls_per_sec 는 0보다 커야 합니다.")
        self.name = name
        self._interval = 1.0 / float(max_calls_per_sec)
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self._next_allowed - now
            self._next_allowed = max(now, self._next_allowed) + self._interval
        if wait > 0:
            logger.debug("rate limit(%s) 대기 %.3fs", self.name, wait)
            time.sleep(wait)


# ---------------------------------------------------------------------------
# 토큰 캐시
# ---------------------------------------------------------------------------


@dataclass
class _Token:
    token: str
    expires_at: datetime
    raw_expires: str = ""


def _appkey_fingerprint(app_key: str) -> str:
    return hashlib.sha256(app_key.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 클라이언트
# ---------------------------------------------------------------------------


class KiwoomClient:
    """키움 REST API 래퍼.

    - 접근토큰을 발급하고 ``.token_cache.json``(0600)에 캐싱한다. 만료 30분 전에
      자동 갱신하며, 401 을 받으면 즉시 강제 갱신 후 한 번 재시도한다.
    - 전역 초당 호출 제한(기본 4회)과 TR 별 제한(kt00018/kt00005 초당 1회)을 지킨다.
    - 주문(kt10000/kt10001)은 전송 오류 시 **자동 재시도하지 않는다**. 결과가
      불확실한 상태에서 재시도하면 중복 주문이 나갈 수 있기 때문이다.
    """

    def __init__(self, settings: Settings, session: requests.Session | None = None) -> None:
        self.settings = settings
        self.base_url = settings.base_url.rstrip("/")
        self._tz = ZoneInfo(settings.timezone)
        self._session = session or requests.Session()
        self._session.headers.update({"User-Agent": "kiwoom-ai-trader/1.0"})
        self._lock = threading.Lock()
        self._token: _Token | None = None
        self._global_limiter = RateLimiter(settings.max_rps, name="global")
        self._tr_limiters = {
            tr: RateLimiter(rps, name=tr) for tr, rps in settings.tr_rate_limits.items()
        }
        self._consecutive_errors = 0
        self._last_error: str = ""

    # ------------------------------------------------------------------
    # 상태
    # ------------------------------------------------------------------
    @property
    def consecutive_errors(self) -> int:
        return self._consecutive_errors

    @property
    def last_error(self) -> str:
        return self._last_error

    def reset_error_counter(self) -> None:
        self._consecutive_errors = 0
        self._last_error = ""

    # ------------------------------------------------------------------
    # 인증
    # ------------------------------------------------------------------
    def get_token(self, force_refresh: bool = False) -> str:
        """유효한 접근토큰을 돌려준다(없으면 발급, 만료 임박이면 갱신)."""
        with self._lock:
            if not force_refresh and self._token and self._is_valid(self._token):
                return self._token.token

            if not force_refresh:
                cached = self._load_cached_token()
                if cached is not None:
                    self._token = cached
                    logger.info("접근토큰 캐시 사용(만료 %s)", cached.expires_at.isoformat())
                    return cached.token

            token = self._issue_token()
            self._token = token
            self._save_cached_token(token)
            return token.token

    def revoke_token(self) -> None:
        """현재 토큰을 폐기한다(선택 기능)."""
        token = self.get_token()
        try:
            self._session.post(
                f"{self.base_url}{REVOKE_PATH}",
                json={
                    "appkey": self.settings.kiwoom_app_key,
                    "secretkey": self.settings.kiwoom_secret_key,
                    "token": token,
                },
                timeout=self.settings.request_timeout_sec,
            )
        except requests.RequestException as exc:  # 폐기 실패는 치명적이지 않다
            logger.warning("토큰 폐기 실패: %s", exc)
        finally:
            self._token = None
            self._delete_cached_token()

    def _is_valid(self, token: _Token) -> bool:
        margin = timedelta(seconds=self.settings.token_refresh_margin_sec)
        return datetime.now(self._tz) + margin < token.expires_at

    def _issue_token(self) -> _Token:
        app_key = self.settings.kiwoom_app_key
        secret_key = self.settings.kiwoom_secret_key
        if not app_key or not secret_key:
            raise KiwoomAuthError(
                "KIWOOM_APP_KEY / KIWOOM_SECRET_KEY 가 없습니다. .env.example 을 복사해 "
                "키움 개발자 센터에서 발급받은 값을 넣으세요."
            )

        url = f"{self.base_url}{TOKEN_PATH}"
        payload = {
            "grant_type": "client_credentials",
            "appkey": app_key,
            "secretkey": secret_key,
        }
        last_exc: Exception | None = None
        for attempt in range(1, self.settings.max_retries + 1):
            try:
                resp = self._session.post(
                    url,
                    json=payload,
                    headers={"Content-Type": "application/json;charset=UTF-8"},
                    timeout=self.settings.request_timeout_sec,
                )
            except requests.RequestException as exc:
                last_exc = exc
                self._note_failure(f"토큰 발급 네트워크 오류: {exc}")
                self._sleep_backoff(attempt)
                continue

            if resp.status_code == 429:
                self._note_failure("토큰 발급 429")
                self._sleep_backoff(attempt, base=1.0)
                last_exc = KiwoomRateLimitError("토큰 발급 호출 한도 초과(429)")
                continue
            if resp.status_code >= 400:
                raise KiwoomAuthError(
                    f"토큰 발급 실패 HTTP {resp.status_code}: {resp.text[:300]}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise KiwoomAuthError(f"토큰 응답이 JSON 이 아닙니다: {resp.text[:300]}") from exc

            token = str(data.get("token") or "")
            if not token:
                raise KiwoomAuthError(f"토큰 응답에 token 이 없습니다: {data}")

            raw_expires = str(data.get("expires_dt") or "")
            expires_at = self._parse_expires(raw_expires)
            self._note_success()
            logger.info("접근토큰 발급 완료(만료 %s)", expires_at.isoformat())
            return _Token(token=token, expires_at=expires_at, raw_expires=raw_expires)

        raise KiwoomAuthError(f"토큰 발급에 실패했습니다: {last_exc}")

    def _parse_expires(self, raw: str) -> datetime:
        """``expires_dt`` (YYYYMMDDHHMMSS) 파싱. 실패 시 보수적으로 6시간 후 만료 취급."""
        raw = raw.strip()
        for fmt in ("%Y%m%d%H%M%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=self._tz)
            except ValueError:
                continue
        logger.warning("expires_dt 형식을 해석하지 못했습니다(%r). 6시간 후 만료로 간주합니다.", raw)
        return datetime.now(self._tz) + timedelta(hours=6)

    # --- 토큰 파일 캐시 ---------------------------------------------------
    def _cache_path(self) -> Path:
        return self.settings.token_cache_path

    def _load_cached_token(self) -> _Token | None:
        path = self._cache_path()
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("토큰 캐시 파일을 읽지 못했습니다: %s", path)
            return None

        if data.get("mode") != self.settings.trading_mode:
            return None
        if data.get("appkey_fp") != _appkey_fingerprint(self.settings.kiwoom_app_key):
            return None

        token = str(data.get("token") or "")
        expires_raw = str(data.get("expires_dt") or "")
        if not token:
            return None
        expires_at = self._parse_expires(expires_raw)
        candidate = _Token(token=token, expires_at=expires_at, raw_expires=expires_raw)
        return candidate if self._is_valid(candidate) else None

    def _save_cached_token(self, token: _Token) -> None:
        path = self._cache_path()
        payload = {
            "mode": self.settings.trading_mode,
            "appkey_fp": _appkey_fingerprint(self.settings.kiwoom_app_key),
            "token": token.token,
            "expires_dt": token.expires_at.strftime("%Y%m%d%H%M%S"),
            "saved_at": datetime.now(self._tz).isoformat(),
        }
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(path)
        except OSError as exc:
            logger.warning("토큰 캐시 저장 실패: %s", exc)

    def _delete_cached_token(self) -> None:
        try:
            self._cache_path().unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 공통 호출
    # ------------------------------------------------------------------
    def _acquire_limits(self, api_id: str) -> None:
        self._global_limiter.acquire()
        limiter = self._tr_limiters.get(api_id)
        if limiter is not None:
            limiter.acquire()

    def _headers(self, api_id: str, cont_yn: str = "N", next_key: str = "") -> dict[str, str]:
        return {
            "Content-Type": "application/json;charset=UTF-8",
            "authorization": f"Bearer {self.get_token()}",
            "api-id": api_id,
            "cont-yn": cont_yn,
            "next-key": next_key,
        }

    def _request(
        self,
        api_id: str,
        body: dict[str, Any] | None = None,
        *,
        cont_yn: str = "N",
        next_key: str = "",
        allow_retry: bool = True,
    ) -> tuple[dict[str, Any], Any]:
        """TR 1회 호출. 성공 시 (본문 dict, 응답 헤더)를 돌려준다."""
        path = TR_PATHS.get(api_id)
        if path is None:
            raise KiwoomError(f"등록되지 않은 TR 입니다: {api_id}")
        url = f"{self.base_url}{path}"
        payload = body or {}
        attempts = self.settings.max_retries if allow_retry else 1
        last_exc: Exception | None = None

        for attempt in range(1, attempts + 1):
            self._acquire_limits(api_id)
            try:
                resp = self._session.post(
                    url,
                    headers=self._headers(api_id, cont_yn, next_key),
                    json=payload,
                    timeout=self.settings.request_timeout_sec,
                )
            except requests.RequestException as exc:
                last_exc = KiwoomNetworkError(f"[{api_id}] 네트워크 오류: {exc}")
                self._note_failure(str(last_exc))
                if attempt < attempts:
                    self._sleep_backoff(attempt)
                    continue
                raise last_exc from exc

            # 401: 토큰 만료/폐기 → 강제 갱신 후 1회만 재시도
            if resp.status_code == 401 and allow_retry and attempt == 1:
                logger.warning("[%s] 401 응답 — 토큰을 강제 갱신합니다.", api_id)
                try:
                    self.get_token(force_refresh=True)
                except KiwoomAuthError as exc:
                    raise exc
                continue

            if resp.status_code == 429:
                last_exc = KiwoomRateLimitError(f"[{api_id}] 호출 한도 초과(429)")
                self._note_failure(str(last_exc))
                if attempt < attempts:
                    self._sleep_backoff(attempt, base=1.0)
                    continue
                raise last_exc

            if resp.status_code >= 500:
                last_exc = KiwoomNetworkError(
                    f"[{api_id}] 서버 오류 HTTP {resp.status_code}: {resp.text[:200]}"
                )
                self._note_failure(str(last_exc))
                if attempt < attempts:
                    self._sleep_backoff(attempt)
                    continue
                raise last_exc

            if resp.status_code >= 400:
                raise KiwoomError(
                    f"[{api_id}] HTTP {resp.status_code}: {resp.text[:300]}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise KiwoomError(f"[{api_id}] 응답이 JSON 이 아닙니다: {resp.text[:300]}") from exc

            return_code = data.get("return_code")
            if return_code not in _OK_CODES and return_code is not None:
                message = str(data.get("return_msg") or "")
                self._note_failure(f"[{api_id}] {return_code} {message}")
                # 업무 오류는 재시도하지 않는다(특히 주문은 중복 위험).
                raise KiwoomAPIError(api_id, return_code, message)

            self._note_success()
            return data, resp.headers

        raise last_exc or KiwoomError(f"[{api_id}] 알 수 없는 호출 실패")

    def _call_pages(
        self,
        api_id: str,
        body: dict[str, Any] | None = None,
        *,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        """연속조회(cont-yn/next-key)를 따라가며 최대 max_pages 페이지를 모은다."""
        pages: list[dict[str, Any]] = []
        cont_yn = "N"
        next_key = ""
        for _ in range(max(1, max_pages)):
            data, headers = self._request(api_id, body, cont_yn=cont_yn, next_key=next_key)
            pages.append(data)
            cont = str(headers.get("cont-yn") or "N").upper()
            next_key = str(headers.get("next-key") or "")
            if cont != "Y":
                break
            cont_yn = "Y"
        return pages

    # --- 오류 카운터/백오프 ------------------------------------------------
    def _note_success(self) -> None:
        self._consecutive_errors = 0

    def _note_failure(self, message: str) -> None:
        self._consecutive_errors += 1
        self._last_error = message
        logger.warning("API 오류 누적 %d회: %s", self._consecutive_errors, message)

    @staticmethod
    def _sleep_backoff(attempt: int, base: float = 0.5) -> None:
        delay = base * (2 ** (attempt - 1))
        time.sleep(min(delay, 5.0))

    # ------------------------------------------------------------------
    # 도메인 TR 래퍼
    # ------------------------------------------------------------------
    def stock_info(self, code: str) -> dict[str, Any]:
        """주식기본정보요청(ka10001). 원본 dict 를 돌려준다."""
        data, _ = self._request("ka10001", {"stk_cd": normalize_code(code)})
        return data

    def top_trading_value(
        self, mrkt_tp: str = "000", *, limit: int | None = None
    ) -> list[MarketRow]:
        """거래대금상위요청(ka10032).

        Args:
            mrkt_tp: 000 전체 / 001 코스피 / 101 코스닥
            limit: 앞에서 몇 개만 사용할지
        """
        data, _ = self._request(
            "ka10032",
            {
                "mrkt_tp": mrkt_tp,
                "mang_stk_incls": "0",
                # 1: KRX, 2: NXT, 3: 통합 — 모의투자는 KRX 만 지원한다.
                "stex_tp": {"KRX": "1", "NXT": "2", "SOR": "3"}.get(
                    self.settings.dmst_stex_tp, "1"
                ),
            },
        )
        rows: list[MarketRow] = []
        for item in data.get("trde_prica_upper") or []:
            rows.append(
                MarketRow(
                    code=normalize_code(item.get("stk_cd")),
                    name=str(item.get("stk_nm") or "").strip(),
                    price=to_price(item.get("cur_prc")),
                    change_pct=to_float(item.get("flu_rt")),
                    value_krw=to_float(item.get("trde_prica")) * 1_000_000.0,  # 백만 원 → 원
                    volume=to_int(item.get("now_trde_qty")),
                )
            )
        return rows[:limit] if limit is not None else rows

    def daily_bars(
        self,
        code: str,
        base_dt: str | None = None,
        *,
        max_pages: int = 3,
    ) -> list[DailyBar]:
        """주식일봉차트조회요청(ka10081). 날짜 오름차순으로 정렬해 돌려준다.

        Args:
            base_dt: 기준일자 YYYYMMDD. 생략하면 오늘(수정주가 적용).
            max_pages: 연속조회 최대 페이지 수(페이지당 약 100봉).
        """
        if base_dt is None:
            base_dt = datetime.now(self._tz).strftime("%Y%m%d")
        pages = self._call_pages(
            "ka10081",
            {"stk_cd": normalize_code(code), "base_dt": base_dt, "upd_stkpc_tp": "1"},
            max_pages=max_pages,
        )
        by_date: dict[str, DailyBar] = {}
        for page in pages:
            for row in page.get("stk_dt_pole_chart_qry") or []:
                date = str(row.get("dt") or "")
                if not date:
                    continue
                by_date[date] = DailyBar(
                    date=date,
                    open=to_price(row.get("open_pric")),
                    high=to_price(row.get("high_pric")),
                    low=to_price(row.get("low_pric")),
                    close=to_price(row.get("cur_prc")),
                    volume=to_int(row.get("trde_qty")),
                    value_krw=to_float(row.get("trde_prica")) * 1_000_000.0,
                )
        return [by_date[d] for d in sorted(by_date)]

    def account_numbers(self) -> list[str]:
        """계좌번호 조회(ka00001). 키움 REST 는 토큰이 계좌를 지정하므로 참고용."""
        data, _ = self._request("ka00001", {})
        numbers: list[str] = []
        for item in data.get("acct_list") or data.get("acnt_list") or []:
            value = str(item.get("acct_no") or item.get("acnt_no") or "").strip()
            if value:
                numbers.append(value)
        return numbers

    def balance(self, *, include_cash: bool = True) -> AccountBalance:
        """계좌평가잔고내역(kt00018) + 체결잔고(kt00005)로 계좌 스냅샷을 만든다."""
        data, _ = self._request(
            "kt00018",
            {"qry_tp": "1", "dmst_stex_tp": self.settings.dmst_stex_tp},
        )
        positions: list[Position] = []
        for row in data.get("acnt_evlt_remn_indv_tot") or []:
            qty = to_int(row.get("rmnd_qty"))
            if qty <= 0:
                continue
            positions.append(
                Position(
                    code=normalize_code(row.get("stk_cd")),
                    name=str(row.get("stk_nm") or "").strip(),
                    qty=qty,
                    sellable_qty=max(0, to_int(row.get("trde_able_qty"))),
                    avg_price=to_price(row.get("pur_pric")),
                    current_price=to_price(row.get("cur_prc")),
                    pnl_pct=to_float(row.get("prft_rt")),
                )
            )

        positions_eval = to_price(data.get("tot_evlt_amt"))
        total_pnl = to_float(data.get("tot_evlt_pl"))
        cash = 0.0

        if include_cash:
            try:
                cash_data, _ = self._request(
                    "kt00005", {"dmst_stex_tp": self.settings.dmst_stex_tp}
                )
                cash = to_price(cash_data.get("ord_alowa")) or to_price(cash_data.get("entr"))
            except KiwoomError as exc:
                # 예수금 TR 이 실패해도 잔고 자체는 쓸 수 있으므로 추정치로 대체한다.
                logger.warning("예수금 조회 실패 — 추정예탁자산으로 대체: %s", exc)

        if cash <= 0:
            estimated = to_price(data.get("prsm_dpst_aset_amt")) - positions_eval
            cash = max(0.0, estimated)

        return AccountBalance(
            cash=cash,
            positions_eval=positions_eval,
            total_pnl=total_pnl,
            positions=tuple(positions),
            as_of=datetime.now(self._tz),
        )

    def unfilled_orders(self) -> list[UnfilledOrder]:
        """미체결요청(ka10075). 응답 목록 키는 ``oso``."""
        data, _ = self._request(
            "ka10075",
            {"all_stk_tp": "0", "trde_tp": "0", "stk_cd": "", "stex_tp": "0"},
        )
        orders: list[UnfilledOrder] = []
        for row in data.get("oso") or []:
            io_tp = str(row.get("io_tp_nm") or "").strip()
            side: Side = "SELL" if "매도" in io_tp else "BUY"
            orders.append(
                UnfilledOrder(
                    code=normalize_code(row.get("stk_cd")),
                    name=str(row.get("stk_nm") or "").strip(),
                    order_no=str(row.get("ord_no") or "").strip(),
                    side=side,
                    qty=to_int(row.get("ord_qty")),
                    remaining_qty=to_int(row.get("oso_qty")),
                    price=to_price(row.get("ord_pric")),
                )
            )
        return orders

    def filled_orders(
        self, *, code: str | None = None, sell_tp: str = "0", max_pages: int = 3
    ) -> list[dict[str, Any]]:
        """체결요청(ka10076). 응답 목록 키는 ``cntr`` (정규화한 dict 목록)."""
        body = {
            "qry_tp": "1" if code else "0",
            "sell_tp": sell_tp,  # 0 전체 / 1 매도 / 2 매수
            "stex_tp": "0",
        }
        if code:
            body["stk_cd"] = normalize_code(code)
        pages = self._call_pages("ka10076", body, max_pages=max_pages)

        result: list[dict[str, Any]] = []
        for page in pages:
            for row in page.get("cntr") or []:
                result.append(
                    {
                        "order_no": str(row.get("ord_no") or "").strip(),
                        "code": normalize_code(row.get("stk_cd")),
                        "name": str(row.get("stk_nm") or "").strip(),
                        "side": "SELL" if "매도" in str(row.get("io_tp_nm") or "") else "BUY",
                        "order_price": to_price(row.get("ord_pric")),
                        "order_qty": to_int(row.get("ord_qty")),
                        "filled_price": to_price(row.get("cntr_pric")),
                        "filled_qty": to_int(row.get("cntr_qty")),
                        "remaining_qty": to_int(row.get("oso_qty")),
                        "order_status": str(row.get("ord_stt") or "").strip(),
                        "order_time": str(row.get("ord_tm") or "").strip(),
                        "fee": to_price(row.get("tdy_trde_cmsn")),
                        "tax": to_price(row.get("tdy_trde_tax")),
                    }
                )
        return result

    def buy(self, code: str, qty: int, price: float | None = None) -> OrderResult:
        """주식 매수주문(kt10000). price=None 이면 시장가."""
        return self._order("kt10000", "BUY", code, qty, price)

    def sell(self, code: str, qty: int, price: float | None = None) -> OrderResult:
        """주식 매도주문(kt10001). price=None 이면 시장가."""
        return self._order("kt10001", "SELL", code, qty, price)

    def _order(
        self, api_id: str, side: Side, code: str, qty: int, price: float | None
    ) -> OrderResult:
        if qty <= 0:
            raise ValueError("주문 수량은 1 이상이어야 합니다.")
        stock_code = normalize_code(code)
        if len(stock_code) != 6 or not stock_code.isdigit():
            raise ValueError(f"종목코드는 6자리 숫자여야 합니다: {code!r}")

        # 실전 모드는 Settings.validate() 에서 확인 문구를 이미 검사했지만,
        # 주문 직전에 한 번 더 확인해 사고를 막는다.
        if self.settings.is_real and (
            self.settings.real_trading_confirm != "I-UNDERSTAND-REAL-MONEY"
        ):
            raise KiwoomAuthError("실전 주문 확인 문구가 없어 주문을 중단합니다.")

        body: dict[str, Any] = {
            "dmst_stex_tp": self.settings.dmst_stex_tp,
            "stk_cd": stock_code,
            "ord_qty": str(int(qty)),
        }
        if price is not None:
            body["ord_uv"] = str(int(price))
            body["trde_tp"] = "0"  # 보통(지정가)
        else:
            body["trde_tp"] = "3"  # 시장가

        try:
            data, _ = self._request(api_id, body, allow_retry=False)
        except KiwoomNetworkError as exc:
            # 전송 자체가 불확실한 경우: 재주문 금지, 상태 확인 필요.
            raise OrderUncertainError(
                f"{side} 주문 결과를 확인할 수 없습니다(중복 주문 위험). "
                f"미체결/체결 내역을 먼저 확인하세요: {exc}"
            ) from exc

        order_no = str(data.get("ord_no") or "").strip()
        message = str(data.get("return_msg") or "")
        logger.info("%s 주문 접수: %s %s주 @ %s (주문번호 %s)", side, stock_code, qty, price, order_no)
        return OrderResult(
            ok=True,
            code=stock_code,
            side=side,
            qty=qty,
            price=price,
            order_no=order_no,
            message=message,
        )

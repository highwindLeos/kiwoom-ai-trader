"""국내주식 단기/스윙 정량 스크리너.

전략 개요
---------
1. 유니버스: 거래대금 상위 종목(ka10032) 중 관리종목/ETF/ETN/동전주를 제외.
2. 추세 필터: 현재가가 20일선 위에 있고, 20일선 자체가 상승(또는 횡보) 중.
3. 진입 패턴(둘 중 하나)
   - **변동성 돌파**: 현재가가 전일 고가를 넘고, 당일 상승률이 과하지 않을 때.
   - **눌림목**: 상승 추세 중 5일선 부근까지 눌렸다가 전일 종가 위로 반등할 때.
4. 진입가·손절가·목표가 계산
   - 손절은 기계적으로 -3%(설정값), 목표가는 최소 손익비 1.5배 지점.
   - 실제 청산은 ``risk_guard`` 의 손절/트레일링 스탑이 담당한다(목표가는 계획 참고값).

이 모듈은 순수 계산만 한다(네트워크/파일 접근 없음) — 단위 테스트가 쉽다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable, Literal, Sequence

from models import DailyBar, MarketRow

logger = logging.getLogger(__name__)

StrategyTag = Literal["breakout", "pullback"]

#: 종목명에 이 단어가 있으면 유니버스에서 제외(레버리지/인버스 ETF·ETN 등)
DEFAULT_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "KODEX",
    "TIGER",
    "ARIRANG",
    "KBSTAR",
    "HANARO",
    "SOL ",
    "ACE ",
    "ETF",
    "ETN",
    "레버리지",
    "인버스",
    "스팩",
    "리츠",
)


@dataclass(frozen=True)
class StrategyConfig:
    """스크리너 설정(``config.Settings`` 에서 필요한 값만 옮겨 담는다)."""

    min_trading_value_krw: float = 10_000_000_000.0
    breakout_k: float = 0.5
    min_reward_risk: float = 1.5
    max_extension_pct: float = 0.15
    stop_loss_pct: float = 0.03
    min_quant_score: float = 60.0
    max_change_pct: float = 8.0          # 당일 8% 초과 상승은 추격 금지
    min_price: float = 1_000.0           # 동전주 제외
    max_pullback_pct: float = 0.12       # 10일 고점 대비 눌림 허용 폭
    exclude_keywords: tuple[str, ...] = DEFAULT_EXCLUDE_KEYWORDS


@dataclass
class Candidate:
    """매수 후보 한 건(정량 스크리닝 통과)."""

    code: str
    name: str
    tag: StrategyTag
    last_price: float
    prev_close: float
    change_pct: float
    entry_price: float
    stop_price: float
    target_price: float
    reward_risk: float
    ma5: float
    ma20: float
    atr_pct: float
    trading_value_krw: float
    quant_score: float
    reasons: list[str] = field(default_factory=list)

    @property
    def tag_ko(self) -> str:
        return "변동성 돌파" if self.tag == "breakout" else "눌림목"

    def one_line(self) -> str:
        return (
            f"{self.name}({self.code}) [{self.tag_ko}] "
            f"현재 {self.last_price:,.0f}원 / 진입 {self.entry_price:,.0f} / "
            f"손절 {self.stop_price:,.0f} / 목표 {self.target_price:,.0f} "
            f"(점수 {self.quant_score:.1f})"
        )


# ---------------------------------------------------------------------------
# 계산 헬퍼
# ---------------------------------------------------------------------------


def moving_average(values: Sequence[float], window: int) -> float:
    """단순 이동평균. 값이 부족하면 0.0."""
    if window <= 0 or len(values) < window:
        return 0.0
    chunk = values[-window:]
    return sum(chunk) / float(window)


def average_true_range_pct(bars: Sequence[DailyBar], window: int = 14) -> float:
    """최근 window 일의 (고가-저가)/종가 평균을 %로 돌려준다(변동성 지표)."""
    if not bars:
        return 0.0
    recent = list(bars)[-window:]
    ranges = [(b.high - b.low) / b.close for b in recent if b.close > 0]
    if not ranges:
        return 0.0
    return (sum(ranges) / len(ranges)) * 100.0


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


# ---------------------------------------------------------------------------
# 스크리너
# ---------------------------------------------------------------------------


class Screener:
    """거래대금 상위 종목 + 일봉 데이터를 받아 매수 후보를 만든다."""

    def __init__(self, config: StrategyConfig | None = None) -> None:
        self.config = config or StrategyConfig()

    # 공개 API ---------------------------------------------------------
    def screen(
        self,
        rows: Iterable[MarketRow],
        bars_by_code: dict[str, Sequence[DailyBar]],
        today: date,
    ) -> list[Candidate]:
        """후보 목록을 점수 내림차순으로 돌려준다."""
        candidates: list[Candidate] = []
        for row in rows:
            bars = bars_by_code.get(row.code)
            if not bars:
                continue
            try:
                candidate = self.evaluate(row, bars, today)
            except Exception as exc:  # 한 종목 오류가 전체 스캔을 막지 않게 한다
                logger.warning("%s 스크리닝 중 오류: %s", row.code, exc)
                continue
            if candidate is not None and candidate.quant_score >= self.config.min_quant_score:
                candidates.append(candidate)

        candidates.sort(key=lambda c: c.quant_score, reverse=True)
        return candidates

    def evaluate(
        self, row: MarketRow, bars: Sequence[DailyBar], today: date
    ) -> Candidate | None:
        """종목 1개를 평가한다. 조건 미충족이면 None."""
        cfg = self.config

        # --- 기본 필터 ---------------------------------------------------
        if not row.code or len(row.code) != 6 or not row.code.isdigit():
            return None
        if row.price < cfg.min_price:
            return None
        if row.value_krw < cfg.min_trading_value_krw:
            return None
        if self._is_excluded_name(row.name):
            return None

        # --- 일봉 정리 ---------------------------------------------------
        ordered = sorted(bars, key=lambda b: b.date)
        today_str = today.strftime("%Y%m%d")
        # 오늘 봉(장중이면 현재가가 종가로 들어옴)은 추세 계산에서 제외한다.
        history = [b for b in ordered if b.date < today_str]
        if len(history) < 25:
            return None

        closes = [b.close for b in history]
        ma5 = moving_average(closes, 5)
        ma20 = moving_average(closes, 20)
        ma20_prev = moving_average(closes[:-5], 20)
        if ma5 <= 0 or ma20 <= 0 or ma20_prev <= 0:
            return None

        prev = history[-1]
        if prev.close <= 0:
            return None
        change_pct = (row.price / prev.close - 1.0) * 100.0
        extension = row.price / ma20 - 1.0

        # --- 추세 필터 ---------------------------------------------------
        trend_ok = (
            row.price > ma20
            and ma20 >= ma20_prev * 0.995
            and prev.close >= ma20 * 0.995
        )
        if not trend_ok:
            return None
        if extension > cfg.max_extension_pct:
            return None  # 20일선에서 너무 멀리 떨어진 추격 매수 금지
        if extension < -0.05:
            return None
        if change_pct > cfg.max_change_pct:
            return None  # 당일 급등 추격 금지
        if change_pct < -4.0:
            return None  # 급락 중 역추세 진입 금지

        # --- 패턴 판정 ---------------------------------------------------
        atr_pct = average_true_range_pct(history, window=14)
        tag, reasons = self._detect_pattern(row, prev, ma5, ma20, change_pct, atr_pct)
        if tag is None:
            return None

        # --- 진입/손절/목표 ----------------------------------------------
        entry = row.price
        stop = entry * (1.0 - cfg.stop_loss_pct)
        risk = entry - stop
        target = entry + cfg.min_reward_risk * risk
        reward_risk = cfg.min_reward_risk if risk > 0 else 0.0

        score = self._score(row, change_pct, ma20, ma20_prev, atr_pct)
        reasons.insert(
            0,
            f"거래대금 {row.value_krw / 100_000_000:,.0f}억 / 등락 {change_pct:+.2f}%",
        )

        candidate = Candidate(
            code=row.code,
            name=row.name or row.code,
            tag=tag,
            last_price=row.price,
            prev_close=prev.close,
            change_pct=change_pct,
            entry_price=round(entry, 2),
            stop_price=round(stop, 2),
            target_price=round(target, 2),
            reward_risk=round(reward_risk, 2),
            ma5=round(ma5, 2),
            ma20=round(ma20, 2),
            atr_pct=round(atr_pct, 2),
            trading_value_krw=row.value_krw,
            quant_score=round(score, 1),
            reasons=reasons,
        )
        logger.debug("후보: %s", candidate.one_line())
        return candidate

    # 내부 -------------------------------------------------------------
    def _is_excluded_name(self, name: str) -> bool:
        upper = (name or "").upper()
        return any(keyword.upper() in upper for keyword in self.config.exclude_keywords)

    def _detect_pattern(
        self,
        row: MarketRow,
        prev: DailyBar,
        ma5: float,
        ma20: float,
        change_pct: float,
        atr_pct: float,
    ) -> tuple[StrategyTag | None, list[str]]:
        """변동성 돌파/눌림목 중 해당하는 패턴을 찾는다."""
        cfg = self.config
        reasons: list[str] = []

        # 1) 전일 변동성 돌파: 전일 고가를 넘고, 상승 초입(0.3~8%)
        breakout_price = prev.open + cfg.breakout_k * max(0.0, prev.high - prev.low)
        if row.price > prev.high and 0.3 <= change_pct <= cfg.max_change_pct:
            reasons.append(f"전일 고가 {prev.high:,.0f}원 돌파")
            if row.price >= breakout_price > 0:
                reasons.append(f"변동성 돌파가 {breakout_price:,.0f}원 상회(k={cfg.breakout_k})")
            return "breakout", reasons

        # 2) 눌림목: 상승 추세 중 5일선 부근까지 조정 후 반등
        near_ma5 = -0.02 <= (row.price / ma5 - 1.0) <= 0.005
        rebound = row.price > prev.close
        if near_ma5 and rebound and row.price >= ma20 * 1.0:
            reasons.append(f"5일선({ma5:,.0f}) 부근 눌림 후 반등")
            reasons.append(f"20일선({ma20:,.0f}) 상방 유지")
            if atr_pct > 0:
                reasons.append(f"ATR {atr_pct:.1f}%")
            return "pullback", reasons

        return None, reasons

    def _score(
        self,
        row: MarketRow,
        change_pct: float,
        ma20: float,
        ma20_prev: float,
        atr_pct: float,
    ) -> float:
        """정량 점수 0~100 (유동성/추세/모멘텀/변동성 각 25점)."""
        cfg = self.config

        # 유동성: 최소 기준의 5배면 만점
        value_ratio = row.value_krw / max(cfg.min_trading_value_krw, 1.0)
        value_score = 25.0 * _clamp(value_ratio / 5.0)

        # 추세: 20일선 상승 기울기(0~1.5% 를 만점 구간으로)
        slope_pct = (ma20 / ma20_prev - 1.0) * 100.0 if ma20_prev > 0 else 0.0
        trend_score = 15.0 + 10.0 * _clamp(slope_pct / 1.5)

        # 모멘텀: 3%까지 증가, 3~6% 완만히 감소, 6% 초과 급감
        if change_pct <= 0:
            momentum_score = 0.0
        elif change_pct <= 3.0:
            momentum_score = 25.0 * (change_pct / 3.0)
        elif change_pct <= 6.0:
            momentum_score = 25.0 - 5.0 * (change_pct - 3.0)
        else:
            momentum_score = max(0.0, 10.0 - 2.0 * (change_pct - 6.0))

        # 변동성: 1.2~5% 가 적정, 너무 낮거나 높으면 감점
        if atr_pct < 1.2:
            vol_score = 25.0 * _clamp(atr_pct / 1.2)
        elif atr_pct <= 5.0:
            vol_score = 25.0
        else:
            vol_score = max(0.0, 25.0 - 5.0 * (atr_pct - 5.0))

        return min(100.0, value_score + trend_score + momentum_score + vol_score)

"""리스크 관리 — 킬 스위치, 중복 매수 방지, 주문 수량/가격 계산, 손절·트레일링 스탑.

이 모듈은 "무엇을 사고팔지"는 모른다. 전략이 만든 후보를 **얼마나, 가능한지**만
판단하고, 보유 종목의 **언제 팔지**를 기계적으로 결정한다.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal

from models import AccountBalance, Position

logger = logging.getLogger(__name__)

ExitAction = Literal["stop_loss", "trailing_stop", "none"]

#: 한국거래소 호가 단위(2023년 이후). 가격 구간별 tick.
_TICK_TABLE: tuple[tuple[float, int], ...] = (
    (2_000, 1),
    (5_000, 5),
    (20_000, 10),
    (50_000, 50),
    (200_000, 100),
    (500_000, 500),
    (float("inf"), 1_000),
)


def tick_size(price: float) -> int:
    """가격대별 호가 단위를 돌려준다."""
    for upper, tick in _TICK_TABLE:
        if price < upper:
            return tick
    return 1_000


def round_to_tick(price: float, side: Literal["buy", "sell"] = "buy") -> float:
    """호가 단위로 반올림한다.

    매수는 체결을 우선해 올림, 매도는 유리한 가격을 지키기 위해 내림한다.
    """
    if price <= 0:
        return 0.0
    tick = tick_size(price)
    if side == "buy":
        return float(math.ceil(price / tick) * tick)
    return float(math.floor(price / tick) * tick)


@dataclass(frozen=True)
class RiskConfig:
    """리스크 파라미터(``config.Settings`` 에서 옮겨 담는다)."""

    max_position_pct: float = 0.10
    daily_loss_limit_pct: float = 0.02
    stop_loss_pct: float = 0.03
    trailing_trigger_pct: float = 0.05
    trailing_gap_pct: float = 0.02
    max_api_errors: int = 5
    max_positions: int = 5
    cash_buffer_pct: float = 0.05
    entry_start: time = time(9, 5)
    entry_end: time = time(15, 10)


@dataclass
class PositionRisk:
    """보유 종목의 리스크 추적 상태."""

    code: str
    entry_price: float
    qty: int
    high_water: float
    opened_at: str = ""
    name: str = ""

    def __post_init__(self) -> None:
        if self.high_water <= 0:
            self.high_water = self.entry_price


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason: str = ""


@dataclass(frozen=True)
class ExitSignal:
    action: ExitAction
    reason: str = ""
    pnl_pct: float = 0.0


class RiskGuard:
    """킬 스위치 + 포지션 사이징 + 청산 규칙.

    상태(일 시작 자산, 킬 스위치, 당일 매수 이력)는 ``to_state()`` 로 직렬화해
    ``logs/state.json`` 에 저장한다. 프로세스를 재시작해도 같은 날의 킬 스위치가
    풀리지 않게 하기 위함이다.
    """

    def __init__(self, config: RiskConfig | None = None) -> None:
        self.cfg = config or RiskConfig()
        self.trading_date: date | None = None
        self.day_start_equity: float = 0.0
        self.halt_reason: str | None = None
        self.api_errors: int = 0
        self.traded_today: dict[str, str] = {}
        self.positions: dict[str, PositionRisk] = {}
        self.current_equity: float = 0.0

    # ------------------------------------------------------------------
    # 상태/일자
    # ------------------------------------------------------------------
    @property
    def halted(self) -> bool:
        return self.halt_reason is not None

    @property
    def day_pnl_pct(self) -> float:
        if self.day_start_equity <= 0:
            return 0.0
        return (self.current_equity / self.day_start_equity - 1.0) * 100.0

    def begin_day(self, today: date, equity: float) -> None:
        """일자가 바뀌면 킬 스위치/매수 이력을 초기화하고 기준 자산을 잡는다."""
        if self.trading_date != today:
            logger.info("거래일 시작: %s (기준자산 %.0f원)", today, equity)
            self.trading_date = today
            self.day_start_equity = equity if equity > 0 else 0.0
            self.halt_reason = None
            self.api_errors = 0
            self.traded_today.clear()
            self.positions.clear()
            self.current_equity = equity
            return

        if self.day_start_equity <= 0 and equity > 0:
            self.day_start_equity = equity
        self.current_equity = equity

    def update_equity(self, equity: float) -> None:
        """현재 총 평가자산으로 일일 손실 한도를 점검한다."""
        self.current_equity = equity
        if self.day_start_equity <= 0 or equity <= 0:
            return
        loss_pct = equity / self.day_start_equity - 1.0
        if loss_pct <= -self.cfg.daily_loss_limit_pct:
            self.halt(
                f"일일 손실 한도 도달({loss_pct * 100:+.2f}% ≤ "
                f"-{self.cfg.daily_loss_limit_pct * 100:.1f}%)"
            )

    def halt(self, reason: str) -> None:
        if not self.halted:
            logger.error("킬 스위치 작동: %s — 신규 매수를 중단합니다.", reason)
        self.halt_reason = reason

    def clear_halt(self) -> None:
        if self.halt_reason:
            logger.warning("킬 스위치를 수동 해제했습니다(사유: %s).", self.halt_reason)
        self.halt_reason = None
        self.api_errors = 0

    def register_api_result(self, ok: bool) -> None:
        """연속 API 오류가 한도를 넘으면 킬 스위치를 켠다."""
        if ok:
            self.api_errors = 0
            return
        self.api_errors += 1
        if self.api_errors >= self.cfg.max_api_errors:
            self.halt(f"연속 API 오류 {self.api_errors}회")

    # ------------------------------------------------------------------
    # 시간/포지션 동기화
    # ------------------------------------------------------------------
    def in_entry_window(self, now: time) -> bool:
        return self.cfg.entry_start <= now <= self.cfg.entry_end

    def sync_positions(self, balance: AccountBalance) -> None:
        """계좌 잔고를 기준으로 리스크 상태를 맞춘다.

        - 새로 보유한 종목은 평균매입가로 상태를 만든다.
        - 이미 상태가 있으면 수량/평균가만 갱신하고 고점(high_water)은 유지한다.
        - 잔고에서 사라진 종목은 상태를 제거한다.
        """
        seen: set[str] = set()
        for pos in balance.positions:
            seen.add(pos.code)
            state = self.positions.get(pos.code)
            if state is None:
                self.positions[pos.code] = PositionRisk(
                    code=pos.code,
                    entry_price=pos.avg_price or pos.current_price,
                    qty=pos.qty,
                    high_water=max(pos.avg_price, pos.current_price),
                    opened_at=datetime.now().isoformat(timespec="seconds"),
                    name=pos.name,
                )
            else:
                state.qty = pos.qty
                state.entry_price = pos.avg_price or state.entry_price
                state.high_water = max(state.high_water, pos.current_price)
                state.name = pos.name or state.name

        for code in list(self.positions.keys()):
            if code not in seen:
                del self.positions[code]

    def close_position(self, code: str) -> None:
        self.positions.pop(code, None)

    def mark_traded(self, code: str, reason: str = "") -> None:
        """당일 매수 이력을 남겨 같은 종목의 재진입을 막는다."""
        self.traded_today[code] = reason or "매수 실행"

    # ------------------------------------------------------------------
    # 매수 가능 판단 / 수량 계산
    # ------------------------------------------------------------------
    def can_open(
        self,
        *,
        code: str,
        now: datetime,
        held_codes: set[str],
        pending_buy_codes: set[str],
        equity: float,
        cash: float,
    ) -> RiskDecision:
        """신규 매수 1건이 가능한지 순서대로 점검한다."""
        if self.halted:
            return RiskDecision(False, f"킬 스위치: {self.halt_reason}")
        if not self.in_entry_window(now.time()):
            return RiskDecision(
                False,
                f"진입 시간대 아님({self.cfg.entry_start.strftime('%H:%M')}~"
                f"{self.cfg.entry_end.strftime('%H:%M')})",
            )
        if code in held_codes:
            return RiskDecision(False, "이미 보유 중")
        if code in pending_buy_codes:
            return RiskDecision(False, "미체결 매수 주문 존재")
        if code in self.traded_today:
            return RiskDecision(False, f"당일 매수 이력({self.traded_today[code]})")

        open_slots = self.cfg.max_positions - (len(held_codes) + len(pending_buy_codes))
        if open_slots <= 0:
            return RiskDecision(False, f"최대 보유 종목 수({self.cfg.max_positions}) 도달")

        min_cash = equity * self.cfg.cash_buffer_pct
        if cash <= min_cash:
            return RiskDecision(
                False, f"현금 여유 부족(주문가능 {cash:,.0f}원 ≤ 최소유지 {min_cash:,.0f}원)"
            )
        return RiskDecision(True, "ok")

    def size_position(self, equity: float, cash: float, price: float) -> int:
        """종목당 최대 비중과 현금 여유를 지키는 주문 수량."""
        if price <= 0 or equity <= 0 or cash <= 0:
            return 0
        budget_by_weight = equity * self.cfg.max_position_pct
        budget_by_cash = cash - equity * self.cfg.cash_buffer_pct
        budget = min(budget_by_weight, budget_by_cash)
        if budget <= 0:
            return 0
        qty = int(budget // price)
        # 10% 비중을 살짝이라도 넘지 않도록 한 번 더 확인
        while qty > 0 and qty * price > budget_by_weight:
            qty -= 1
        return max(0, qty)

    # ------------------------------------------------------------------
    # 청산 판단
    # ------------------------------------------------------------------
    def evaluate_exit(self, state: PositionRisk, current_price: float) -> ExitSignal:
        """손절(-3%) → 트레일링(+5% 후 고점 -2%) 순으로 청산 신호를 만든다."""
        if state.entry_price <= 0 or current_price <= 0:
            return ExitSignal("none", "", 0.0)

        state.high_water = max(state.high_water, current_price)
        pnl_pct = (current_price / state.entry_price - 1.0) * 100.0

        if pnl_pct <= -self.cfg.stop_loss_pct * 100.0:
            return ExitSignal(
                "stop_loss",
                f"손절 기준 -{self.cfg.stop_loss_pct * 100:.1f}% 이탈",
                pnl_pct,
            )

        peak_pct = (state.high_water / state.entry_price - 1.0) * 100.0
        trailing_line = state.high_water * (1.0 - self.cfg.trailing_gap_pct)
        if peak_pct >= self.cfg.trailing_trigger_pct * 100.0 and current_price <= trailing_line:
            return ExitSignal(
                "trailing_stop",
                f"고점 {state.high_water:,.0f}원 대비 -{self.cfg.trailing_gap_pct * 100:.1f}% 이탈",
                pnl_pct,
            )

        return ExitSignal("none", "", pnl_pct)

    # ------------------------------------------------------------------
    # 직렬화
    # ------------------------------------------------------------------
    def to_state(self) -> dict[str, object]:
        return {
            "trading_date": self.trading_date.isoformat() if self.trading_date else None,
            "day_start_equity": self.day_start_equity,
            "halt_reason": self.halt_reason,
            "api_errors": self.api_errors,
            "traded_today": dict(self.traded_today),
        }

    def load_state(self, data: dict[str, object]) -> None:
        """저장된 상태를 복원한다(잘못된 값은 무시)."""
        raw_date = data.get("trading_date")
        if isinstance(raw_date, str) and raw_date:
            try:
                self.trading_date = date.fromisoformat(raw_date)
            except ValueError:
                self.trading_date = None
        try:
            self.day_start_equity = float(data.get("day_start_equity") or 0.0)
        except (TypeError, ValueError):
            self.day_start_equity = 0.0
        reason = data.get("halt_reason")
        self.halt_reason = str(reason) if reason else None
        try:
            self.api_errors = int(data.get("api_errors") or 0)
        except (TypeError, ValueError):
            self.api_errors = 0
        traded = data.get("traded_today")
        if isinstance(traded, dict):
            self.traded_today = {str(k): str(v) for k, v in traded.items()}
        self.current_equity = self.day_start_equity

    @classmethod
    def from_settings(cls, settings: object) -> "RiskGuard":
        """``config.Settings`` 로부터 RiskGuard 를 만든다(순환 import 회피)."""
        return cls(
            RiskConfig(
                max_position_pct=getattr(settings, "max_position_pct"),
                daily_loss_limit_pct=getattr(settings, "daily_loss_limit_pct"),
                stop_loss_pct=getattr(settings, "stop_loss_pct"),
                trailing_trigger_pct=getattr(settings, "trailing_trigger_pct"),
                trailing_gap_pct=getattr(settings, "trailing_gap_pct"),
                max_api_errors=getattr(settings, "max_api_errors"),
                max_positions=getattr(settings, "max_positions"),
                cash_buffer_pct=getattr(settings, "cash_buffer_pct"),
                entry_start=getattr(settings, "entry_start"),
                entry_end=getattr(settings, "entry_end"),
            )
        )

"""모듈 간에 공유하는 값 객체(dataclass) 모음.

키움 API 원본 응답(문자열·부호·0 패딩)을 그대로 들고 다니지 않고,
여기 정의된 정규화된 객체로 바꾼 뒤 전략/리스크/실행 모듈이 사용한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Side = Literal["BUY", "SELL"]


@dataclass(frozen=True)
class DailyBar:
    """일봉 한 개(정규화됨).

    Attributes:
        date: YYYYMMDD
        open/high/low/close: 원 단위 가격(부호 제거)
        volume: 주 단위 거래량
        value_krw: 원 단위 거래대금(키움 응답은 백만 원 단위라 변환해서 담는다)
    """

    date: str
    open: float
    high: float
    low: float
    close: float
    volume: int
    value_krw: float


@dataclass(frozen=True)
class MarketRow:
    """거래대금 상위 등 시장 스냅샷 한 행."""

    code: str
    name: str
    price: float
    change_pct: float
    value_krw: float
    volume: int


@dataclass(frozen=True)
class Position:
    """계좌가 보유한 종목 한 건."""

    code: str
    name: str
    qty: int
    sellable_qty: int
    avg_price: float
    current_price: float
    pnl_pct: float = 0.0

    @property
    def eval_amount(self) -> float:
        return self.current_price * self.qty


@dataclass(frozen=True)
class AccountBalance:
    """계좌 스냅샷."""

    cash: float                 # 주문가능현금(추정치일 수 있음)
    positions_eval: float       # 보유 종목 평가금액 합계
    total_pnl: float            # 평가손익 합계
    positions: tuple[Position, ...] = ()
    as_of: datetime | None = None

    @property
    def equity(self) -> float:
        """총 평가자산 = 현금 + 보유 평가금액."""
        return self.cash + self.positions_eval

    @property
    def position_map(self) -> dict[str, Position]:
        return {p.code: p for p in self.positions}


@dataclass(frozen=True)
class UnfilledOrder:
    """미체결 주문 한 건."""

    code: str
    name: str
    order_no: str
    side: Side
    qty: int
    remaining_qty: int
    price: float


@dataclass(frozen=True)
class OrderResult:
    """주문 접수 결과."""

    ok: bool
    code: str
    side: Side
    qty: int
    price: float | None
    order_no: str = ""
    message: str = ""

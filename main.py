"""장중 자동매매 실행 진입점.

사용 예
-------
    python main.py --dry-run --once      # 자격증명/네트워크 없이 1회 점검(가상 체결)
    python main.py --once                # 모의투자 계좌로 1회 스캔
    python main.py                       # 장중 자동매매 루프(기본: 모의투자)
    python main.py --clear-halt          # 당일 킬 스위치 수동 해제

안전 원칙
---------
- 기본 모드는 모의투자이며, 실전은 ``.env`` 의 확인 문구가 있어야만 켜진다.
- ``--dry-run`` 은 실제 API 를 호출하지 않고 가상 데이터/가상 체결로 전체 흐름만 점검한다.
- 킬 스위치(일일 손실 한도/연속 API 오류)가 켜지면 신규 매수를 멈추고 청산만 관리한다.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import random
import re
import sys
import time
import zlib
from collections import Counter
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Protocol, Sequence
from zoneinfo import ZoneInfo

from ai_analyst import AiAnalyst, AiVerdict, NewsItem, load_news
from config import ConfigError, Settings
from kiwoom_client import (
    KiwoomAPIError,
    KiwoomAuthError,
    KiwoomClient,
    KiwoomError,
    KiwoomNetworkError,
    OrderUncertainError,
    normalize_code,
)
from models import AccountBalance, DailyBar, MarketRow, OrderResult, Position, UnfilledOrder
from risk_guard import RiskGuard, round_to_tick
from strategy import Candidate, Screener, StrategyConfig

logger = logging.getLogger(__name__)

#: 장 운영일 판별에 쓰는 추가 휴장일(YYYYMMDD). 키움/거래소 공지로 채워 넣으세요.
#: 주말은 자동 제외되며, 공휴일은 증권사 캘린더와 다를 수 있으므로 실전 전 확인이 필요하다.
KRX_EXTRA_HOLIDAYS: set[str] = set()

#: 매매일지 CSV 컬럼(순서 고정)
JOURNAL_FIELDS: tuple[str, ...] = (
    "ts",
    "mode",
    "event",
    "code",
    "name",
    "side",
    "qty",
    "price",
    "amount",
    "reason",
    "ai_confidence",
    "ai_flags",
    "order_no",
    "pnl_pct",
    "equity",
)


# ---------------------------------------------------------------------------
# 매매일지
# ---------------------------------------------------------------------------


class TradeJournal:
    """``logs/trade_journal.csv`` 에 매매/판단 이력을 한 줄씩 append 한다."""

    def __init__(self, path: Path, mode: str = "mock") -> None:
        self.path = Path(path)
        self.mode = mode
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._is_new = not self.path.exists() or self.path.stat().st_size == 0
        if self._is_new:
            # Excel 에서 한글이 깨지지 않도록 최초 생성 시에만 utf-8-sig(BOM) 사용
            with self.path.open("w", newline="", encoding="utf-8-sig") as fp:
                csv.DictWriter(fp, fieldnames=JOURNAL_FIELDS).writeheader()

    def write(
        self,
        event: str,
        *,
        code: str = "",
        name: str = "",
        side: str = "",
        qty: int = 0,
        price: float = 0.0,
        amount: float = 0.0,
        reason: str = "",
        ai_confidence: int = -1,
        ai_flags: str = "",
        order_no: str = "",
        pnl_pct: float = 0.0,
        equity: float = 0.0,
        now: datetime | None = None,
    ) -> None:
        row = {
            "ts": (now or datetime.now()).isoformat(timespec="seconds"),
            "mode": self.mode,
            "event": event,
            "code": code,
            "name": name,
            "side": side,
            "qty": qty,
            "price": round(price, 2),
            "amount": round(amount, 2),
            "reason": reason,
            "ai_confidence": ai_confidence,
            "ai_flags": ai_flags,
            "order_no": order_no,
            "pnl_pct": round(pnl_pct, 4),
            "equity": round(equity, 2),
        }
        try:
            with self.path.open("a", newline="", encoding="utf-8") as fp:
                csv.DictWriter(fp, fieldnames=JOURNAL_FIELDS).writerow(row)
        except OSError as exc:
            # 파일 잠금(Excel 등)으로 일지 기록이 실패해도 매매 루프는 계속한다.
            logger.error("매매일지 기록 실패(%s): %s", self.path, exc)


# ---------------------------------------------------------------------------
# 브로커 인터페이스
# ---------------------------------------------------------------------------


class Broker(Protocol):
    """실거래(KiwoomClient)와 가상 체결(PaperBroker)이 공통으로 따르는 규약."""

    def balance(self) -> AccountBalance: ...
    def daily_bars(self, code: str, base_dt: str | None = None) -> list[DailyBar]: ...
    def top_trading_value(self, limit: int | None = None) -> list[MarketRow]: ...
    def unfilled_orders(self) -> list[UnfilledOrder]: ...
    def filled_orders(self) -> list[dict[str, object]]: ...
    def buy(self, code: str, qty: int, price: float | None = None) -> OrderResult: ...
    def sell(self, code: str, qty: int, price: float | None = None) -> OrderResult: ...


# ---------------------------------------------------------------------------
# 드라이런용 가상 시장/체결기
# ---------------------------------------------------------------------------


PAPER_UNIVERSE: tuple[tuple[str, str, float], ...] = (
    ("005930", "삼성전자", 72_000.0),
    ("000660", "SK하이닉스", 198_000.0),
    ("035420", "NAVER", 215_000.0),
    ("247540", "에코프로비엠", 168_000.0),
    ("058470", "리노공업", 195_000.0),
)


class PaperBroker:
    """자격증명·네트워크 없이 도는 드라이런 전용 가상 브로커.

    - 종목별 일봉을 결정적으로(같은 날짜면 같은 값) 생성한다.
    - 지정된 한 종목은 '오늘 전일 고가 돌파' 상황으로 만들어 스크리너/AI/리스크
      흐름이 실제로 매수까지 이어지는지 확인할 수 있게 한다.
    - 체결은 지정가 그대로 즉시 체결된다고 가정한다(슬리피지/수수료 미반영).
    """

    def __init__(self, cash: float = 10_000_000.0, today: date | None = None) -> None:
        self._cash = float(cash)
        self._today = today or date.today()
        self._bars: dict[str, list[DailyBar]] = {}
        self._positions: dict[str, Position] = {}
        self._trades: list[OrderResult] = []
        for code, _, _ in PAPER_UNIVERSE:
            self._bars[code] = self._generate_bars(code)

    # --- 가상 데이터 ---------------------------------------------------
    def _generate_bars(self, code: str) -> list[DailyBar]:
        base = next(price for c, _, price in PAPER_UNIVERSE if c == code)
        rnd = random.Random(zlib.crc32(f"{code}:{self._today.isoformat()}".encode()))
        dates = self._trading_days(self._today, 70)
        bars: list[DailyBar] = []
        close = base * (0.82 + rnd.uniform(0.0, 0.08))
        for index, day in enumerate(dates):
            drift = base * 0.0022  # 완만한 상승 추세
            noise = close * rnd.uniform(-0.013, 0.013)
            open_price = close * (1 + rnd.uniform(-0.004, 0.004))
            close = max(base * 0.5, close + drift + noise)
            high = max(open_price, close) * (1 + abs(rnd.uniform(0.0, 0.011)))
            low = min(open_price, close) * (1 - abs(rnd.uniform(0.0, 0.011)))
            volume = int(rnd.uniform(1_500_000, 6_000_000))
            bars.append(
                DailyBar(
                    date=day.strftime("%Y%m%d"),
                    open=round(open_price),
                    high=round(high),
                    low=round(low),
                    close=round(close),
                    volume=volume,
                    value_krw=round(close) * volume,
                )
            )

        # SK하이닉스: 오늘 전일 고가를 넘는 돌파 상황으로 고정(데모용)
        if code == "000660" and len(bars) >= 2:
            prev = bars[-2]
            today_open = prev.close * 1.004
            today_close = prev.high * 1.012
            bars[-1] = DailyBar(
                date=bars[-1].date,
                open=round(today_open),
                high=round(today_close * 1.003),
                low=round(prev.close * 0.997),
                close=round(today_close),
                volume=bars[-1].volume,
                value_krw=round(today_close) * bars[-1].volume,
            )
        return bars

    @staticmethod
    def _trading_days(end: date, count: int) -> list[date]:
        days: list[date] = []
        cursor = end
        while len(days) < count:
            if cursor.weekday() < 5:  # 월~금만
                days.append(cursor)
            cursor -= timedelta(days=1)
        return list(reversed(days))

    def _price(self, code: str) -> float:
        bars = self._bars.get(code)
        return bars[-1].close if bars else 0.0

    # --- Broker 구현 ---------------------------------------------------
    def balance(self) -> AccountBalance:
        positions: list[Position] = []
        eval_sum = 0.0
        for code, pos in self._positions.items():
            price = self._price(code) or pos.current_price
            eval_amount = price * pos.qty
            eval_sum += eval_amount
            pnl_pct = (price / pos.avg_price - 1) * 100 if pos.avg_price else 0.0
            positions.append(
                Position(
                    code=code,
                    name=pos.name,
                    qty=pos.qty,
                    sellable_qty=pos.qty,
                    avg_price=pos.avg_price,
                    current_price=price,
                    pnl_pct=pnl_pct,
                )
            )
        return AccountBalance(
            cash=self._cash,
            positions_eval=eval_sum,
            total_pnl=sum((p.current_price - p.avg_price) * p.qty for p in positions),
            positions=tuple(positions),
        )

    def daily_bars(self, code: str, base_dt: str | None = None) -> list[DailyBar]:
        bars = self._bars.get(code, [])
        if base_dt:
            bars = [b for b in bars if b.date <= base_dt]
        return list(bars)

    def top_trading_value(self, limit: int | None = None) -> list[MarketRow]:
        rows: list[MarketRow] = []
        for code, name, _ in PAPER_UNIVERSE:
            bars = self._bars[code]
            last, prev = bars[-1], bars[-2]
            rows.append(
                MarketRow(
                    code=code,
                    name=name,
                    price=float(last.close),
                    change_pct=(last.close / prev.close - 1) * 100,
                    value_krw=float(last.value_krw),
                    volume=last.volume,
                )
            )
        rows.sort(key=lambda r: r.value_krw, reverse=True)
        return rows[:limit] if limit else rows

    def unfilled_orders(self) -> list[UnfilledOrder]:
        return []

    def filled_orders(self) -> list[dict[str, object]]:
        return []

    def buy(self, code: str, qty: int, price: float | None = None) -> OrderResult:
        exec_price = float(price or self._price(code))
        amount = exec_price * qty
        if amount > self._cash:
            raise KiwoomError(f"[가상] 현금 부족: 필요 {amount:,.0f}원 / 보유 {self._cash:,.0f}원")
        name = next((n for c, n, _ in PAPER_UNIVERSE if c == code), code)
        existing = self._positions.get(code)
        if existing:
            total_qty = existing.qty + qty
            avg = (existing.avg_price * existing.qty + amount) / total_qty
            self._positions[code] = Position(code, name, total_qty, total_qty, avg, exec_price)
        else:
            self._positions[code] = Position(code, name, qty, qty, exec_price, exec_price)
        self._cash -= amount
        result = OrderResult(True, code, "BUY", qty, exec_price, order_no="PAPER", message="가상 체결")
        self._trades.append(result)
        return result

    def sell(self, code: str, qty: int, price: float | None = None) -> OrderResult:
        pos = self._positions.get(code)
        if pos is None or pos.qty < qty:
            raise KiwoomError(f"[가상] 보유 수량 부족: {code} {qty}주")
        exec_price = float(price or self._price(code))
        self._cash += exec_price * qty
        remaining = pos.qty - qty
        if remaining <= 0:
            del self._positions[code]
        else:
            self._positions[code] = Position(
                code, pos.name, remaining, remaining, pos.avg_price, exec_price
            )
        result = OrderResult(True, code, "SELL", qty, exec_price, order_no="PAPER", message="가상 체결")
        self._trades.append(result)
        return result

    @property
    def trades(self) -> list[OrderResult]:
        return list(self._trades)


# ---------------------------------------------------------------------------
# 매매 엔진
# ---------------------------------------------------------------------------


class TradingEngine:
    """스캔 → AI 검토 → 리스크 점검 → 주문 → 청산 관리의 한 사이클을 담당."""

    def __init__(
        self,
        settings: Settings,
        *,
        dry_run: bool = False,
        once: bool = False,
        use_ai: bool = True,
        symbols: Sequence[str] | None = None,
    ) -> None:
        self.s = settings
        self.dry_run = dry_run
        self.once = once or dry_run
        self._tz = ZoneInfo(settings.timezone)
        settings.ensure_dirs()

        self.journal = TradeJournal(
            settings.journal_path, mode="dry_run" if dry_run else settings.trading_mode
        )
        self.risk = RiskGuard.from_settings(settings)
        self._load_state()

        self.screener = Screener(
            StrategyConfig(
                min_trading_value_krw=settings.min_trading_value_krw,
                breakout_k=settings.breakout_k,
                min_reward_risk=settings.min_reward_risk,
                max_extension_pct=settings.max_extension_pct,
                stop_loss_pct=settings.stop_loss_pct,
                min_quant_score=settings.min_quant_score,
            )
        )
        # 드라이런은 외부 호출을 하지 않기 위해 항상 규칙 기반으로 동작한다.
        self.analyst = AiAnalyst(settings, force_rule_based=dry_run or not use_ai)

        self.broker: Broker
        if dry_run:
            self.broker = PaperBroker(today=self._now().date())
        else:
            self.broker = KiwoomClient(settings)

        self._symbols = [normalize_code(s) for s in (symbols or []) if normalize_code(s)]
        self._candidates: list[Candidate] = []
        self._candidates_at: datetime | None = None
        self._last_equity: float = 0.0
        self._stats: Counter[str] = Counter()
        self._seen_fills: set[str] = set()
        self._started_hms: str = self._now().strftime("%H%M%S")

        # --- 대시보드 상태(화면용 스냅샷, logs/dashboard_state.json) ---
        self._dashboard_path = settings.log_path / "dashboard_state.json"
        self._ai_logs: list[dict[str, object]] = []
        self._recent_orders: list[dict[str, object]] = []
        self._equity_curve: list[dict[str, object]] = []
        self._last_balance: AccountBalance | None = None
        self._last_unfilled: list[UnfilledOrder] = []
        self._realized_pnl_krw: float = 0.0
        self._wins: int = 0
        self._losses: int = 0

    # ------------------------------------------------------------------
    # 상태 파일
    # ------------------------------------------------------------------
    def _load_state(self) -> None:
        path = self.s.state_path
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("상태 파일을 읽지 못했습니다(%s): %s", path, exc)
            return
        if isinstance(data, dict):
            self.risk.load_state(data)

    def _save_state(self) -> None:
        path = self.s.state_path
        payload = self.risk.to_state()
        payload["saved_at"] = self._now().isoformat(timespec="seconds")
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            logger.warning("상태 파일 저장 실패: %s", exc)

    # ------------------------------------------------------------------
    # 대시보드 상태
    # ------------------------------------------------------------------
    def _write_dashboard_state(
        self, balance: AccountBalance | None, now: datetime
    ) -> None:
        """모니터링 대시보드가 읽는 스냅샷을 원자적으로 저장한다.

        파일 쓰기 실패가 매매 루프를 멈추지 않도록 모든 예외를 삼킨다.
        """
        if balance is None:
            balance = self._last_balance
        if balance is None:
            return

        risk_cfg = self.risk.cfg
        positions: list[dict[str, object]] = []
        for pos in balance.positions:
            state = self.risk.positions.get(pos.code)
            entry = state.entry_price if state and state.entry_price > 0 else pos.avg_price
            high_water = max(state.high_water if state else pos.current_price, pos.current_price)
            trigger_price = entry * (1.0 + risk_cfg.trailing_trigger_pct)
            trailing_line = high_water * (1.0 - risk_cfg.trailing_gap_pct)
            positions.append(
                {
                    "code": pos.code,
                    "name": pos.name,
                    "qty": pos.qty,
                    "sellable_qty": pos.sellable_qty,
                    "avg_price": entry,
                    "current_price": pos.current_price,
                    "pnl_pct": pos.pnl_pct,
                    "eval_amount": pos.eval_amount,
                    "stop_price": entry * (1.0 - risk_cfg.stop_loss_pct),
                    "high_water": high_water,
                    "trailing_trigger_price": trigger_price,
                    "trailing_line": trailing_line,
                    "trail_active": high_water >= trigger_price,
                }
            )

        unrealized = balance.total_pnl
        payload: dict[str, object] = {
            "generated_at": now.isoformat(timespec="seconds"),
            "mode": "dry_run" if self.dry_run else self.s.trading_mode,
            "halt": {"active": self.risk.halted, "reason": self.risk.halt_reason},
            "api_errors": self.risk.api_errors,
            "account": {
                "equity": balance.equity,
                "cash": balance.cash,
                "positions_eval": balance.positions_eval,
                "day_start_equity": self.risk.day_start_equity,
                "day_pnl_krw": balance.equity - self.risk.day_start_equity
                if self.risk.day_start_equity > 0
                else 0.0,
                "day_pnl_pct": self.risk.day_pnl_pct,
                "realized_pnl_krw": self._realized_pnl_krw,
                "unrealized_pnl_krw": unrealized,
            },
            "risk": {
                "daily_loss_limit_pct": risk_cfg.daily_loss_limit_pct,
                "stop_loss_pct": risk_cfg.stop_loss_pct,
                "trailing_trigger_pct": risk_cfg.trailing_trigger_pct,
                "trailing_gap_pct": risk_cfg.trailing_gap_pct,
                "max_position_pct": risk_cfg.max_position_pct,
                "max_positions": risk_cfg.max_positions,
                "cash_buffer_pct": risk_cfg.cash_buffer_pct,
                "max_api_errors": risk_cfg.max_api_errors,
            },
            "positions": positions,
            "ai_logs": self._ai_logs[-30:],
            "unfilled": [
                {
                    "code": order.code,
                    "name": order.name,
                    "side": order.side,
                    "qty": order.qty,
                    "remaining_qty": order.remaining_qty,
                    "price": order.price,
                    "order_no": order.order_no,
                }
                for order in self._last_unfilled
            ],
            "orders": self._recent_orders[-40:],
            "stats": {
                "buy": self._stats["buy"],
                "sell": self._stats["sell"],
                "reject": self._stats["reject"],
                "win_rate": (self._wins / (self._wins + self._losses) * 100.0)
                if (self._wins + self._losses) > 0
                else 0.0,
            },
            "equity_curve": self._equity_curve[-240:],
        }

        tmp = self._dashboard_path.with_suffix(".tmp")
        try:
            self._dashboard_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._dashboard_path)
        except OSError as exc:
            logger.debug("대시보드 상태 저장 실패: %s", exc)

    def _record_ai(self, candidate: Candidate, verdict: AiVerdict, now: datetime) -> None:
        self._ai_logs.append(
            {
                "ts": now.isoformat(timespec="seconds"),
                "code": candidate.code,
                "name": candidate.name,
                "approve": verdict.approve,
                "confidence": verdict.confidence,
                "engine": verdict.engine,
                "summary": verdict.summary,
                "flags": list(verdict.risk_flags),
            }
        )

    def _record_order(
        self,
        *,
        event: str,
        code: str,
        name: str,
        side: str,
        qty: int,
        price: float,
        amount: float,
        reason: str,
        order_no: str = "",
        pnl_pct: float = 0.0,
        now: datetime,
    ) -> None:
        self._recent_orders.append(
            {
                "ts": now.isoformat(timespec="seconds"),
                "event": event,
                "code": code,
                "name": name,
                "side": side,
                "qty": qty,
                "price": price,
                "amount": amount,
                "reason": reason,
                "order_no": order_no,
                "pnl_pct": pnl_pct,
            }
        )

    # ------------------------------------------------------------------
    # 시각/장 운영
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self.dry_run:
            # 드라이런은 장중 시각으로 고정해 진입 시간 제한까지 함께 점검한다.
            return datetime.combine(date.today(), dtime(10, 30), tzinfo=self._tz)
        return datetime.now(self._tz)

    @staticmethod
    def _is_market_day(day: date) -> bool:
        if day.weekday() >= 5:
            return False
        return day.strftime("%Y%m%d") not in KRX_EXTRA_HOLIDAYS

    # ------------------------------------------------------------------
    # 실행
    # ------------------------------------------------------------------
    def run(self) -> int:
        self._log_startup()
        today = self._now().date()
        if not self.dry_run and not self._is_market_day(today):
            logger.warning("%s 는 장 운영일이 아닙니다(주말/휴장). 종료합니다.", today)
            return 0

        try:
            if self.once:
                self._cycle()
                self._print_summary()
                return 0

            logger.info("장중 루프 시작 (poll %d초). Ctrl+C 로 중단할 수 있습니다.", self.s.poll_interval_sec)
            while True:
                now = self._now()
                if now.time() > self.s.market_close:
                    logger.info("장 마감(%s) — 루프를 종료합니다.", now.strftime("%H:%M"))
                    break
                self._cycle()
                time.sleep(max(5, self.s.poll_interval_sec))
        except KeyboardInterrupt:
            logger.warning("사용자 중단(Ctrl+C). 미체결 주문은 자동 취소하지 않습니다 — 직접 확인하세요.")
            self._report_open_orders()
            return 130
        finally:
            self._save_state()
        return 0

    def _log_startup(self) -> None:
        if self.s.is_real:
            logger.warning("=" * 72)
            logger.warning("!! 실전 투자 모드(TRADING_MODE=real) — 실제 계좌로 주문이 나갑니다 !!")
            logger.warning("!! 손실은 전적으로 사용자 책임입니다. 소액으로 먼저 검증하세요.   !!")
            logger.warning("=" * 72)
        else:
            logger.info("모의투자 모드(mock) — 도메인: %s", self.s.base_url)
        logger.info(
            "설정: 종목당 %.0f%%, 일손실한도 -%.1f%%, 손절 -%.1f%%, 트레일링 +%.1f%% 후 고점 -%.1f%%, 진입 %s~%s",
            self.s.max_position_pct * 100,
            self.s.daily_loss_limit_pct * 100,
            self.s.stop_loss_pct * 100,
            self.s.trailing_trigger_pct * 100,
            self.s.trailing_gap_pct * 100,
            self.s.entry_start.strftime("%H:%M"),
            self.s.entry_end.strftime("%H:%M"),
        )
        if self.dry_run:
            logger.info("드라이런: 가상 데이터/가상 체결로 동작합니다(네트워크 호출 없음).")
        logger.info("AI 애널리스트: %s", self.analyst.engine)

    # ------------------------------------------------------------------
    # 1 사이클
    # ------------------------------------------------------------------
    def _cycle(self) -> None:
        now = self._now()
        logger.info("── 사이클 %s ──", now.strftime("%Y-%m-%d %H:%M:%S"))

        try:
            balance = self.broker.balance()
        except KiwoomAuthError:
            raise
        except KiwoomError as exc:
            self._api_failed(exc)
            return

        self.risk.begin_day(now.date(), balance.equity)
        self.risk.sync_positions(balance)
        self.risk.update_equity(balance.equity)
        self._last_equity = balance.equity
        self._last_balance = balance
        self._save_state()

        # 자산 곡선은 사이클당 1점(같은 시각 중복 방지)
        stamp = now.isoformat(timespec="seconds")
        if not self._equity_curve or self._equity_curve[-1].get("ts") != stamp:
            self._equity_curve.append({"ts": stamp, "equity": balance.equity})
        self._write_dashboard_state(balance, now)

        logger.info(
            "자산 %s원 | 현금 %s원 | 보유 %d종목 | 당일 %+.2f%%",
            f"{balance.equity:,.0f}",
            f"{balance.cash:,.0f}",
            len(balance.positions),
            self.risk.day_pnl_pct,
        )

        if self.risk.halted:
            logger.error("킬 스위치 작동 중: %s — 신규 매수 중단", self.risk.halt_reason)
            self.journal.write(
                "HALT", reason=self.risk.halt_reason or "", equity=balance.equity, now=now
            )
            return

        self._track_fills(now)

        # 장 시작 전에는 청산도 하지 않는다(동시호가/장전 주문 방지).
        if now.time() < dtime(9, 0):
            logger.info("장 시작 전(%s) — 대기합니다.", now.strftime("%H:%M"))
            return

        self._manage_exits(balance, now)
        if self.risk.halted:
            return
        if self._stats["sell"] > 0:
            refreshed = self._refresh_balance()
            if refreshed is not None:
                balance = refreshed
                self._write_dashboard_state(balance, now)
        if not self.risk.in_entry_window(now.time()):
            logger.info(
                "신규 진입 시간대 아님(%s~%s) — 청산 관리만 수행",
                self.s.entry_start.strftime("%H:%M"),
                self.s.entry_end.strftime("%H:%M"),
            )
            return

        pending = self._safe_unfilled()
        if self.risk.halted:
            return
        candidates = self._get_candidates(now)
        if not candidates:
            logger.info("매수 후보 없음")
            return

        # 매수 후 현금/보유 종목을 로컬에서 갱신해 kt00018 재호출(초당 1회)을 아낀다.
        self._try_entries(candidates, balance, pending, now)
        if self._stats["buy"] > 0:
            refreshed = self._refresh_balance()
            if refreshed is not None:
                balance = refreshed
                self._last_balance = balance
        self._write_dashboard_state(balance, now)

    def _track_fills(self, now: datetime) -> None:
        """신규 체결(ka10076)을 매매일지에 남긴다. 실패해도 매매 루프는 계속한다."""
        try:
            fills = self.broker.filled_orders()
        except (KiwoomError, AttributeError) as exc:
            logger.debug("체결 내역 조회 생략: %s", exc)
            return

        for fill in fills:
            order_time = str(fill.get("order_time") or "")
            if order_time and order_time < self._started_hms:
                continue  # 이 프로세스 시작 전 체결은 중복 기록하지 않는다
            key = "|".join(
                str(fill.get(k, ""))
                for k in ("order_no", "order_time", "filled_qty", "filled_price")
            )
            if key in self._seen_fills:
                continue
            self._seen_fills.add(key)
            qty = int(fill.get("filled_qty") or 0)
            price = float(fill.get("filled_price") or 0.0)
            if qty <= 0:
                continue
            self.journal.write(
                "FILL",
                code=str(fill.get("code") or ""),
                name=str(fill.get("name") or ""),
                side=str(fill.get("side") or ""),
                qty=qty,
                price=price,
                amount=price * qty,
                reason=f"체결 확인({fill.get('order_status') or '-'})",
                order_no=str(fill.get("order_no") or ""),
                equity=self._last_equity,
                now=now,
            )
            self._record_order(
                event="FILL",
                code=str(fill.get("code") or ""),
                name=str(fill.get("name") or ""),
                side=str(fill.get("side") or ""),
                qty=qty,
                price=price,
                amount=price * qty,
                reason=f"체결 확인({fill.get('order_status') or '-'})",
                order_no=str(fill.get("order_no") or ""),
                now=now,
            )

    # ------------------------------------------------------------------
    # 청산
    # ------------------------------------------------------------------
    def _manage_exits(self, balance: AccountBalance, now: datetime) -> None:
        pending = self._safe_unfilled()
        pending_sell: Counter[str] = Counter(
            {o.code: o.remaining_qty for o in pending if o.side == "SELL"}
        )

        for pos in balance.positions:
            state = self.risk.positions.get(pos.code)
            if state is None:
                self.risk.sync_positions(balance)
                state = self.risk.positions.get(pos.code)
            if state is None:
                continue

            signal = self.risk.evaluate_exit(state, pos.current_price)
            if signal.action == "none":
                logger.debug(
                    "%s 보유 %d주 / 평단 %.0f / 현재 %.0f (%+.2f%%) — 청산 조건 미충족",
                    pos.name, pos.qty, pos.avg_price, pos.current_price, signal.pnl_pct,
                )
                continue

            sellable = max(0, pos.sellable_qty - pending_sell.get(pos.code, 0))
            if sellable <= 0:
                logger.warning(
                    "%s 청산 신호(%s)지만 매도 가능 수량이 없습니다(가능 %d, 미체결 매도 %d)",
                    pos.name, signal.action, pos.sellable_qty, pending_sell.get(pos.code, 0),
                )
                continue

            price = None if self.s.sell_market_order else round_to_tick(
                pos.current_price * 0.999, side="sell"
            )
            logger.warning(
                "%s 청산: %s (%+.2f%%) — %d주 %s",
                pos.name, signal.reason, signal.pnl_pct, sellable,
                "시장가" if price is None else f"지정가 {price:,.0f}원",
            )
            try:
                result = self.broker.sell(pos.code, sellable, price)
            except OrderUncertainError as exc:
                logger.error("매도 결과 불확실: %s", exc)
                self.risk.halt("매도 주문 결과 불확실 — 수동 확인 필요")
                self._save_state()
                return
            except KiwoomError as exc:
                self._api_failed(exc)
                continue

            self.journal.write(
                "SELL",
                code=pos.code,
                name=pos.name,
                side="SELL",
                qty=sellable,
                price=result.price or pos.current_price,
                amount=(result.price or pos.current_price) * sellable,
                reason=f"{signal.action}: {signal.reason}",
                order_no=result.order_no,
                pnl_pct=signal.pnl_pct,
                equity=self._last_equity,
                now=now,
            )
            exec_price = result.price or pos.current_price
            self._realized_pnl_krw += (exec_price - state.entry_price) * sellable
            if signal.pnl_pct > 0:
                self._wins += 1
            elif signal.pnl_pct < 0:
                self._losses += 1
            self._record_order(
                event="SELL",
                code=pos.code,
                name=pos.name,
                side="SELL",
                qty=sellable,
                price=exec_price,
                amount=exec_price * sellable,
                reason=f"{signal.action}: {signal.reason}",
                order_no=result.order_no,
                pnl_pct=signal.pnl_pct,
                now=now,
            )
            self.risk.close_position(pos.code)
            self._stats["sell"] += 1
            self._save_state()

    # ------------------------------------------------------------------
    # 스캔
    # ------------------------------------------------------------------
    def _get_candidates(self, now: datetime) -> list[Candidate]:
        if (
            self._candidates_at is not None
            and (now - self._candidates_at).total_seconds() < self.s.scan_interval_sec
        ):
            logger.info("스캔 캐시 사용(%d개, %s)", len(self._candidates), self._candidates_at.strftime("%H:%M:%S"))
            return self._candidates

        rows = self._universe_rows()
        if not rows:
            return []

        bars_by_code: dict[str, list[DailyBar]] = {}
        failures = 0
        for row in rows:
            try:
                bars_by_code[row.code] = self.broker.daily_bars(row.code)
                failures = 0
            except KiwoomError as exc:
                failures += 1
                logger.warning("%s 일봉 조회 실패: %s", row.code, exc)
                self.risk.register_api_result(False)
                if failures >= self.s.max_api_errors:
                    self.risk.halt(f"일봉 연속 조회 실패 {failures}회")
                    self._save_state()
                    return []

        candidates = self.screener.screen(rows, bars_by_code, now.date())
        self._candidates = candidates[: self.s.top_candidates]
        self._candidates_at = now
        self._stats["scan"] += 1
        logger.info("스캔 완료: 유니버스 %d종목 → 후보 %d개", len(rows), len(self._candidates))
        for candidate in self._candidates:
            logger.info("  · %s", candidate.one_line())
        return self._candidates

    def _universe_rows(self) -> list[MarketRow]:
        if self._symbols:
            rows: list[MarketRow] = []
            for code in self._symbols:
                try:
                    bars = self.broker.daily_bars(code)
                except KiwoomError as exc:
                    logger.warning("%s 일봉 조회 실패: %s", code, exc)
                    continue
                if len(bars) < 2:
                    continue
                last, prev = bars[-1], bars[-2]
                name = code
                if isinstance(self.broker, KiwoomClient):
                    try:
                        name = str(self.broker.stock_info(code).get("stk_nm") or code)
                    except KiwoomError:
                        name = code
                rows.append(
                    MarketRow(
                        code=code,
                        name=name,
                        price=last.close,
                        change_pct=(last.close / prev.close - 1) * 100 if prev.close else 0.0,
                        value_krw=last.value_krw,
                        volume=last.volume,
                    )
                )
            return rows

        try:
            return self.broker.top_trading_value(limit=self.s.universe_size)
        except KiwoomError as exc:
            self._api_failed(exc)
            return []

    # ------------------------------------------------------------------
    # 매수
    # ------------------------------------------------------------------
    def _try_entries(
        self,
        candidates: Sequence[Candidate],
        balance: AccountBalance,
        pending: Sequence[UnfilledOrder],
        now: datetime,
    ) -> None:
        equity = balance.equity
        cash = balance.cash
        held = {p.code for p in balance.positions}
        pending_buy = {o.code for o in pending if o.side == "BUY"}

        for candidate in candidates:
            news = self._news_for(candidate.code)
            verdict = self.analyst.analyze(candidate, news)
            self._log_verdict(candidate, verdict, news, now, equity)

            if not verdict.approve:
                self._reject(candidate, f"AI 거부: {verdict.summary}", verdict, now, equity)
                continue
            if verdict.confidence < self.s.ai_min_confidence:
                self._reject(
                    candidate,
                    f"AI 신뢰도 {verdict.confidence} < 기준 {self.s.ai_min_confidence}",
                    verdict, now, equity,
                )
                continue

            decision = self.risk.can_open(
                code=candidate.code,
                now=now,
                held_codes=held,
                pending_buy_codes=pending_buy,
                equity=equity,
                cash=cash,
            )
            if not decision.allowed:
                self._reject(candidate, decision.reason, verdict, now, equity)
                continue

            qty = self.risk.size_position(equity, cash, candidate.entry_price)
            if qty <= 0:
                self._reject(candidate, "주문 수량 0(비중/현금 부족)", verdict, now, equity)
                continue

            price = round_to_tick(candidate.entry_price * (1.0 + self.s.buy_slippage_pct), side="buy")
            amount = price * qty
            if amount > cash:  # 슬리피지 반영 후 현금 초과 방지
                qty = int(cash // price)
                amount = price * qty
            if qty <= 0:
                self._reject(candidate, "슬리피지 반영 후 수량 0", verdict, now, equity)
                continue

            logger.info(
                "매수 주문: %s %d주 @ %s원 (금액 %s원, 비중 %.1f%%)",
                candidate.name, qty, f"{price:,.0f}", f"{amount:,.0f}",
                amount / equity * 100 if equity else 0.0,
            )
            try:
                result = self.broker.buy(candidate.code, qty, price)
            except OrderUncertainError as exc:
                logger.error("매수 결과 불확실: %s", exc)
                self.journal.write(
                    "ERROR", code=candidate.code, name=candidate.name, side="BUY",
                    qty=qty, price=price, reason=str(exc)[:200], equity=equity, now=now,
                )
                self.risk.halt("매수 주문 결과 불확실 — 수동 확인 필요")
                self._save_state()
                return
            except KiwoomError as exc:
                self._api_failed(exc)
                continue

            self.journal.write(
                "BUY",
                code=candidate.code,
                name=candidate.name,
                side="BUY",
                qty=qty,
                price=result.price or price,
                amount=amount,
                reason=f"{candidate.tag_ko} | {verdict.summary} | {'; '.join(candidate.reasons[:3])}",
                ai_confidence=verdict.confidence,
                ai_flags=verdict.flags_text,
                order_no=result.order_no,
                equity=equity,
                now=now,
            )
            self._record_order(
                event="BUY",
                code=candidate.code,
                name=candidate.name,
                side="BUY",
                qty=qty,
                price=result.price or price,
                amount=amount,
                reason=f"{candidate.tag_ko} | AI {verdict.confidence} | {'; '.join(candidate.reasons[:2])}",
                order_no=result.order_no,
                now=now,
            )
            self.risk.mark_traded(candidate.code, f"{candidate.tag_ko} 진입")
            held.add(candidate.code)
            cash -= amount
            self._stats["buy"] += 1
            self._save_state()

    def _news_for(self, code: str) -> list[NewsItem]:
        if self.dry_run:
            # 데모용 가상 뉴스(SK하이닉스만 긍정 뉴스 제공)
            if code == "000660":
                return [
                    NewsItem(
                        title="SK하이닉스, HBM4 공급 계약 체결… 내년 물량 확대",
                        summary="주요 고객사와 HBM4 공급 계약을 체결했다는 소식.",
                        source="드라이런 예시",
                        published="2026-12-08 09:10",
                    )
                ]
            return []
        return load_news(self.s.news_path, code)

    def _log_verdict(
        self,
        candidate: Candidate,
        verdict: AiVerdict,
        news: Sequence[NewsItem],
        now: datetime,
        equity: float,
    ) -> None:
        logger.info(
            "AI[%s] %s → approve=%s confidence=%d flags=%s | %s",
            verdict.engine, candidate.name, verdict.approve, verdict.confidence,
            verdict.risk_flags or "-", verdict.summary,
        )
        self.journal.write(
            "AI",
            code=candidate.code,
            name=candidate.name,
            reason=f"{verdict.engine}: {verdict.summary} (뉴스 {len(news)}건)",
            ai_confidence=verdict.confidence,
            ai_flags=verdict.flags_text,
            equity=equity,
            now=now,
        )
        self._record_ai(candidate, verdict, now)

    def _reject(
        self,
        candidate: Candidate,
        reason: str,
        verdict: AiVerdict,
        now: datetime,
        equity: float,
    ) -> None:
        logger.info("매수 보류: %s — %s", candidate.name, reason)
        self.journal.write(
            "REJECT",
            code=candidate.code,
            name=candidate.name,
            reason=reason,
            ai_confidence=verdict.confidence,
            ai_flags=verdict.flags_text,
            equity=equity,
            now=now,
        )
        self._record_order(
            event="REJECT",
            code=candidate.code,
            name=candidate.name,
            side="",
            qty=0,
            price=0.0,
            amount=0.0,
            reason=reason,
            now=now,
        )
        self._stats["reject"] += 1

    # ------------------------------------------------------------------
    # 공통
    # ------------------------------------------------------------------
    def _safe_unfilled(self) -> list[UnfilledOrder]:
        try:
            orders = self.broker.unfilled_orders()
            self._last_unfilled = orders
            return orders
        except KiwoomError as exc:
            self._api_failed(exc)
            return []

    def _refresh_balance(self) -> AccountBalance | None:
        """주문/체결 후 계좌 스냅샷을 다시 읽는다(실패해도 루프는 계속)."""
        try:
            balance = self.broker.balance()
        except KiwoomError as exc:
            logger.warning("잔고 재조회 실패: %s", exc)
            return None
        self._last_balance = balance
        self.risk.sync_positions(balance)
        return balance

    def _api_failed(self, exc: Exception) -> None:
        logger.error("API 오류: %s", exc)
        self.risk.register_api_result(False)
        self.journal.write("ERROR", reason=str(exc)[:200], equity=self._last_equity, now=self._now())
        self._save_state()

    def _report_open_orders(self) -> None:
        try:
            orders = self.broker.unfilled_orders()
        except KiwoomError as exc:
            logger.warning("미체결 확인 실패: %s", exc)
            return
        if not orders:
            logger.info("미체결 주문 없음")
            return
        for order in orders:
            logger.warning(
                "미체결: %s %s %d주 @ %s (주문번호 %s)",
                order.name, order.side, order.remaining_qty, f"{order.price:,.0f}", order.order_no,
            )

    def _print_summary(self) -> None:
        try:
            balance = self.broker.balance()
        except KiwoomError as exc:
            logger.warning("요약용 잔고 조회 실패: %s", exc)
            return

        print("\n" + "=" * 60)
        print("드라이런 요약" if self.dry_run else "실행 요약")
        print("=" * 60)
        print(f"총 평가자산 : {balance.equity:,.0f}원 (현금 {balance.cash:,.0f}원)")
        print(f"당일 손익률 : {self.risk.day_pnl_pct:+.2f}%")
        print(f"보유 종목   : {len(balance.positions)}개")
        for pos in balance.positions:
            print(
                f"  - {pos.name}({pos.code}) {pos.qty}주 / 평단 {pos.avg_price:,.0f}원 / "
                f"현재 {pos.current_price:,.0f}원 ({pos.pnl_pct:+.2f}%)"
            )
        print(f"매수 {self._stats['buy']}건 / 매도 {self._stats['sell']}건 / 보류 {self._stats['reject']}건")
        print(f"매매일지   : {self.s.journal_path}")
        print(f"상태 파일  : {self.s.state_path}")
        print(f"대시보드   : python dashboard.py  →  http://127.0.0.1:8765")
        print("=" * 60 + "\n")


# ---------------------------------------------------------------------------
# 로깅/CLI
# ---------------------------------------------------------------------------


def setup_logging(log_dir: Path, level: str = "INFO") -> None:
    """콘솔 + 파일(일자별) 로깅."""
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if root.handlers:  # 중복 초기화 방지(테스트/재호출)
        return

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.addHandler(console)

    file_handler = logging.FileHandler(
        log_dir / f"trader_{datetime.now():%Y%m%d}.log", encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="키움 REST API 기반 국내주식 단기/스윙 AI 자동매매(모의투자 기본)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="자격증명/네트워크 없이 가상 데이터·가상 체결로 1회 점검",
    )
    parser.add_argument("--once", action="store_true", help="장중 루프 대신 1회만 실행")
    parser.add_argument("--no-ai", action="store_true", help="LLM 호출 없이 규칙 기반 애널리스트만 사용")
    parser.add_argument(
        "--symbols", default="", help="쉼표로 구분한 종목코드(지정 시 해당 종목만 스캔)"
    )
    parser.add_argument("--clear-halt", action="store_true", help="당일 킬 스위치 상태를 수동 해제")
    parser.add_argument(
        "--log-level", default="INFO", help="DEBUG / INFO / WARNING / ERROR (기본 INFO)"
    )
    return parser.parse_args(argv)


def clear_halt(settings: Settings) -> int:
    """``logs/state.json`` 의 킬 스위치를 수동으로 해제한다."""
    path = settings.state_path
    if not path.exists():
        print("상태 파일이 없습니다. 해제할 킬 스위치도 없습니다.")
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"상태 파일을 읽지 못했습니다: {exc}")
        return 1
    if isinstance(data, dict) and data.get("halt_reason"):
        print(f"킬 스위치 해제: {data['halt_reason']}")
        data["halt_reason"] = None
        data["api_errors"] = 0
        data["cleared_at"] = datetime.now().isoformat(timespec="seconds")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        print("작동 중인 킬 스위치가 없습니다.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        settings = Settings.load()
    except ConfigError as exc:
        print(f"[설정 오류] {exc}", file=sys.stderr)
        return 2

    settings.ensure_dirs()
    setup_logging(settings.log_path, args.log_level)

    if args.clear_halt:
        return clear_halt(settings)

    symbols = [s for s in re.split(r"[,\s]+", args.symbols) if s]
    engine = TradingEngine(
        settings,
        dry_run=args.dry_run,
        once=args.once,
        use_ai=not args.no_ai,
        symbols=symbols,
    )
    try:
        return engine.run()
    except KiwoomAuthError as exc:
        logger.error("인증 오류: %s", exc)
        return 3
    except KiwoomAPIError as exc:
        logger.error("키움 API 업무 오류: %s", exc)
        return 4
    except KiwoomNetworkError as exc:
        logger.error("네트워크 오류: %s", exc)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())

"""핵심 로직 스모크 테스트(네트워크/자격증명 불필요).

실행:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from ai_analyst import AiAnalyst, NewsItem, RuleBasedAnalyst
from config import Settings
from kiwoom_client import normalize_code, to_float, to_price
from main import PaperBroker, TradingEngine
from models import MarketRow
from risk_guard import PositionRisk, RiskConfig, RiskGuard, round_to_tick, tick_size
from strategy import Candidate, Screener, StrategyConfig

TZ = ZoneInfo("Asia/Seoul")
TODAY = date(2026, 12, 8)  # 화요일


def make_candidate(**overrides: object) -> Candidate:
    base = dict(
        code="000660",
        name="SK하이닉스",
        tag="breakout",
        last_price=200_000.0,
        prev_close=194_000.0,
        change_pct=3.1,
        entry_price=200_000.0,
        stop_price=194_000.0,
        target_price=209_000.0,
        reward_risk=1.5,
        ma5=197_000.0,
        ma20=188_000.0,
        atr_pct=2.2,
        trading_value_krw=600_000_000_000.0,
        quant_score=88.0,
        reasons=["테스트"],
    )
    base.update(overrides)
    return Candidate(**base)  # type: ignore[arg-type]


class TestParsing(unittest.TestCase):
    def test_normalize_code(self) -> None:
        self.assertEqual(normalize_code("A005930"), "005930")
        self.assertEqual(normalize_code("005930"), "005930")
        self.assertEqual(normalize_code("J123456"), "123456")

    def test_price_helpers(self) -> None:
        self.assertEqual(to_price("-72,500"), 72_500.0)
        self.assertEqual(to_price(""), 0.0)
        self.assertEqual(to_float("-1.25"), -1.25)
        self.assertEqual(to_float("000000000012000"), 12_000.0)

    def test_tick_rounding(self) -> None:
        self.assertEqual(tick_size(1_500), 1)
        self.assertEqual(tick_size(3_000), 5)
        self.assertEqual(tick_size(15_000), 10)
        self.assertEqual(tick_size(120_000), 100)
        self.assertEqual(round_to_tick(15_003, "buy"), 15_010.0)
        self.assertEqual(round_to_tick(15_009, "sell"), 15_000.0)
        self.assertEqual(round_to_tick(72_503, "buy"), 72_600.0)  # 5만~20만 구간 tick=100


class TestRiskGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = RiskGuard(
            RiskConfig(
                max_position_pct=0.10,
                daily_loss_limit_pct=0.02,
                stop_loss_pct=0.03,
                trailing_trigger_pct=0.05,
                trailing_gap_pct=0.02,
                max_positions=5,
                cash_buffer_pct=0.05,
                entry_start=time(9, 5),
                entry_end=time(15, 10),
            )
        )
        self.guard.begin_day(TODAY, 10_000_000.0)

    def test_daily_loss_halts(self) -> None:
        self.guard.update_equity(9_900_000.0)  # -1%
        self.assertFalse(self.guard.halted)
        self.guard.update_equity(9_790_000.0)  # -2.1%
        self.assertTrue(self.guard.halted)
        self.assertIn("일일 손실", self.guard.halt_reason or "")

    def test_duplicate_and_window(self) -> None:
        now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
        blocked = self.guard.can_open(
            code="005930",
            now=now,
            held_codes={"005930"},
            pending_buy_codes=set(),
            equity=10_000_000.0,
            cash=5_000_000.0,
        )
        self.assertFalse(blocked.allowed)

        outside = self.guard.can_open(
            code="005930",
            now=datetime(2026, 12, 8, 15, 30, tzinfo=TZ),
            held_codes=set(),
            pending_buy_codes=set(),
            equity=10_000_000.0,
            cash=5_000_000.0,
        )
        self.assertFalse(outside.allowed)
        self.assertIn("진입 시간", outside.reason)

        ok = self.guard.can_open(
            code="005930",
            now=now,
            held_codes=set(),
            pending_buy_codes=set(),
            equity=10_000_000.0,
            cash=5_000_000.0,
        )
        self.assertTrue(ok.allowed, ok.reason)

    def test_size_position_respects_weight_and_cash(self) -> None:
        # 총자산 1,000만 원의 10% = 100만 원 → 72,000원짜리 13주
        qty = self.guard.size_position(equity=10_000_000.0, cash=5_000_000.0, price=72_000.0)
        self.assertEqual(qty, 13)

        # 현금이 부족하면 현금-버퍼 기준으로 줄어든다.
        qty_cash_limited = self.guard.size_position(10_000_000.0, 800_000.0, 72_000.0)
        self.assertLessEqual(qty_cash_limited * 72_000.0, 800_000.0 - 500_000.0 + 1)

    def test_trailing_stop(self) -> None:
        state = PositionRisk(code="005930", entry_price=100_000.0, qty=10, high_water=100_000.0)
        self.assertEqual(self.guard.evaluate_exit(state, 104_000.0).action, "none")
        self.assertEqual(self.guard.evaluate_exit(state, 106_000.0).action, "none")  # 고점 갱신
        signal = self.guard.evaluate_exit(state, 103_800.0)  # 고점 106,000 → -2.07%
        self.assertEqual(signal.action, "trailing_stop")
        self.assertGreater(signal.pnl_pct, 0)

    def test_stop_loss_priority(self) -> None:
        state = PositionRisk(code="005930", entry_price=100_000.0, qty=10, high_water=100_000.0)
        signal = self.guard.evaluate_exit(state, 96_900.0)
        self.assertEqual(signal.action, "stop_loss")


class TestScreener(unittest.TestCase):
    def test_breakout_candidate_from_paper_market(self) -> None:
        broker = PaperBroker(today=TODAY)
        rows = broker.top_trading_value()
        bars = {row.code: broker.daily_bars(row.code) for row in rows}
        screener = Screener(StrategyConfig(min_quant_score=0.0))
        candidates = screener.screen(rows, bars, TODAY)

        self.assertTrue(candidates, "가상 시장에서 후보가 나와야 한다")
        hot = next((c for c in candidates if c.code == "000660"), None)
        self.assertIsNotNone(hot)
        assert hot is not None
        self.assertEqual(hot.tag, "breakout")
        self.assertAlmostEqual(hot.stop_price, hot.entry_price * 0.97, places=1)
        self.assertAlmostEqual(hot.target_price, hot.entry_price + 1.5 * (hot.entry_price - hot.stop_price), places=1)

    def test_min_trading_value_filter(self) -> None:
        broker = PaperBroker(today=TODAY)
        rows = [
            MarketRow(code="005930", name="삼성전자", price=72_000.0, change_pct=1.0,
                      value_krw=1_000.0, volume=10)
        ]
        bars = {"005930": broker.daily_bars("005930")}
        self.assertEqual(Screener().screen(rows, bars, TODAY), [])


class TestAiAnalyst(unittest.TestCase):
    def test_rule_based_blocks_negative_news(self) -> None:
        verdict = RuleBasedAnalyst().analyze(
            make_candidate(),
            [NewsItem(title="회사, 500억 원 유상증자 결정")],
        )
        self.assertFalse(verdict.approve)
        self.assertTrue(any("유상증자" in flag for flag in verdict.risk_flags))

    def test_rule_based_no_news_is_low_confidence(self) -> None:
        verdict = RuleBasedAnalyst().analyze(make_candidate(), [])
        self.assertTrue(verdict.approve)
        self.assertLess(verdict.confidence, 60)

    def test_strict_json_parse(self) -> None:
        analyst = AiAnalyst(Settings(), force_rule_based=True)
        good = analyst._parse_verdict(
            '```json\n{"approve": true, "confidence": 72, "risk_flags": [], "summary": "ok"}\n```'
        )
        self.assertTrue(good.approve)
        self.assertEqual(good.confidence, 72)

        with self.assertRaises(ValueError):
            analyst._parse_verdict('{"approve": true, "confidence": 72}')
        with self.assertRaises(ValueError):
            analyst._parse_verdict(
                '{"approve": "yes", "confidence": 72, "risk_flags": [], "summary": "ok"}'
            )
        with self.assertRaises(ValueError):
            analyst._parse_verdict(
                '{"approve": true, "confidence": 72, "risk_flags": [], "summary": "ok", "x": 1}'
            )

    def test_flags_downgrade_approval(self) -> None:
        analyst = AiAnalyst(Settings(), force_rule_based=True)
        verdict = analyst._parse_verdict(
            '{"approve": true, "confidence": 90, "risk_flags": ["관리종목"], "summary": "ok"}'
        )
        self.assertFalse(verdict.approve)


class TestDryRunEngine(unittest.TestCase):
    def test_dry_run_cycle_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                log_dir=str(Path(tmp) / "logs"),
                news_dir=str(Path(tmp) / "news"),
                ai_enabled=False,
            )
            engine = TradingEngine(settings, dry_run=True)
            self.assertEqual(engine.run(), 0)

            journal = Path(tmp) / "logs" / "trade_journal.csv"
            self.assertTrue(journal.exists())
            with journal.open(encoding="utf-8-sig") as fp:
                rows = list(csv.DictReader(fp))
            events = {row["event"] for row in rows}
            self.assertIn("AI", events)
            self.assertTrue({"BUY", "REJECT"} & events)
            # 드라이런 일지에는 mode=dry_run 으로 남아 실제 주문과 구분된다.
            self.assertTrue(all(row["mode"] == "dry_run" for row in rows))


if __name__ == "__main__":
    unittest.main()

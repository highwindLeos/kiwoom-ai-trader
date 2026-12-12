"""대시보드 스모크 테스트(서버 포함, 네트워크 외부 호출 없음).

실행:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import csv
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import dashboard as d


class TestStateAndRender(unittest.TestCase):
    def test_sample_state_has_all_sections(self) -> None:
        state = d.sample_state()
        for key in ("account", "risk", "positions", "ai_logs", "orders", "stats", "equity_curve", "halt"):
            self.assertIn(key, state)
        self.assertGreaterEqual(len(state["positions"]), 3)
        self.assertGreaterEqual(len(state["ai_logs"]), 3)
        self.assertGreaterEqual(len(state["equity_curve"]), 10)

    def test_normalize_state_fills_defaults(self) -> None:
        state = d.normalize_state({"mode": "real", "account": {"equity": "12345"}})
        self.assertEqual(state["mode"], "real")
        self.assertAlmostEqual(state["account"]["equity"], 12345.0)
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["risk"]["stop_loss_pct"], 0.03)

    def test_render_page_complete(self) -> None:
        state = d.sample_state()
        html = d.render_page(state, state["orders"], refresh_sec=10)
        self.assertEqual(html.count("{{"), 0, "치환되지 않은 템플릿 변수 존재")
        for needle in ("KIWOOM", "총 평가자산", "보유 종목", "AI 애널리스트", "최근 주문", "킬 스위치", "riskbar"):
            self.assertIn(needle, html)

    def test_render_empty_state(self) -> None:
        state = d.normalize_state({"mode": "mock"})
        html = d.render_page(state, [])
        self.assertEqual(html.count("{{"), 0)
        self.assertIn("보유 종목이 없습니다", html)
        self.assertIn("주문 이력이 없습니다", html)

    def test_position_gauge_is_bounded(self) -> None:
        state = d.sample_state()
        risk = state["risk"]
        for position in state["positions"]:
            view = d._position_view(position, risk)
            self.assertGreaterEqual(view["marker_pos"], 0)
            self.assertLessEqual(view["marker_pos"], 100)
            self.assertAlmostEqual(view["stop_price"], position["avg_price"] * 0.97, places=0)


class TestJournal(unittest.TestCase):
    def test_load_journal_orders_filters_and_sorts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trade_journal.csv"
            with path.open("w", newline="", encoding="utf-8-sig") as fp:
                writer = csv.DictWriter(fp, fieldnames=d.JOURNAL_FIELDS)
                writer.writeheader()
                base = {
                    "mode": "dry_run", "code": "005930", "name": "삼성전자",
                    "side": "BUY", "qty": 2, "price": 70000, "amount": 140000,
                    "reason": "test", "ai_confidence": 70, "ai_flags": "",
                    "order_no": "1", "pnl_pct": 0, "equity": 1000000,
                }
                writer.writerow({**base, "ts": "2026-12-08T09:10:00+09:00", "event": "AI"})
                writer.writerow({**base, "ts": "2026-12-08T09:11:00+09:00", "event": "BUY"})
                writer.writerow({**base, "ts": "2026-12-08T09:12:00+09:00", "event": "SELL", "pnl_pct": 1.5})
            rows = d.load_journal_orders(path, limit=10)
            self.assertEqual([r["event"] for r in rows], ["SELL", "BUY"])  # 최신순, AI 제외

    def test_ensure_sample_files_does_not_clobber_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            journal = log_dir / "trade_journal.csv"
            journal.write_text("keep me", encoding="utf-8")
            state_path, journal_path = d.ensure_sample_files(log_dir)
            self.assertTrue(state_path.exists())
            self.assertEqual(journal_path.read_text(encoding="utf-8"), "keep me")
            payload = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["mode"], "dry_run")


class TestServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        log_dir = Path(self.tmp.name)
        self.state_path, self.journal_path = d.ensure_sample_files(log_dir, force_journal=True)
        self.httpd = d.DashboardServer(
            ("127.0.0.1", 0), d.make_handler(self.state_path, self.journal_path, 10)
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _get(self, path: str) -> tuple[int, str]:
        url = f"http://127.0.0.1:{self.port}{path}"
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read().decode("utf-8")

    def test_endpoints(self) -> None:
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("KIWOOM", body)

        status, body = self._get("/api/state")
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"]["mode"], "dry_run")
        self.assertGreaterEqual(len(payload["orders"]), 1)

        status, body = self._get("/health")
        self.assertEqual((status, body), (200, "ok"))

    def test_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/does-not-exist")
        self.assertEqual(ctx.exception.code, 404)


if __name__ == "__main__":
    unittest.main()

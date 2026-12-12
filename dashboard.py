"""매매 모니터링 대시보드 (표준 라이브러리만 사용).

실행
----
    python dashboard.py --dry-run          # 샘플 상태 생성 후 http://127.0.0.1:8765
    python dashboard.py                    # logs/dashboard_state.json 을 그대로 표시
    python dashboard.py --dry-run --generate-only   # 샘플 상태만 생성하고 종료

설계
----
- 외부 패키지/CDN 없이 ``http.server`` + 인라인 CSS/SVG 로 동작한다.
- 읽기 전용이다. 주문/설정 변경 API 는 의도적으로 두지 않았다.
- 기본 바인딩은 ``127.0.0.1``(로컬 전용). 계좌 정보가 담기므로 외부 공개 금지.
- 데이터 소스
    * ``logs/dashboard_state.json`` : 계좌/보유/리스크/AI 로그/자산 곡선 (main.py 가 기록)
    * ``logs/trade_journal.csv``    : 주문·체결·보류 이력 (main.py 가 append)

main.py 와의 결합을 피하려고 상태 스키마를 이 파일에서 독립적으로 정의하고,
누락된 키는 ``normalize_state()`` 에서 안전한 기본값으로 채운다.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import logging
import math
import os
import sys
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

logger = logging.getLogger("dashboard")

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = BASE_DIR / "templates" / "dashboard.html"
TZ = ZoneInfo("Asia/Seoul")

#: 매매일지 컬럼(main.JOURNAL_FIELDS 와 동일하게 유지)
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

ORDER_EVENTS = {"BUY", "SELL", "FILL", "REJECT", "ERROR", "HALT", "UNFILLED"}

MODE_LABELS = {
    "mock": ("MOCK · 모의투자", "mode-mock"),
    "real": ("REAL · 실전투자", "mode-real"),
    "dry_run": ("DRY RUN · 가상", "mode-dry"),
}


# ---------------------------------------------------------------------------
# 포맷/유틸
# ---------------------------------------------------------------------------


def _f(value: Any, default: float = 0.0) -> float:
    """문자열/None 이 섞인 상태 파일을 안전하게 float 으로."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "")
    if text in ("", "-", "+"):
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _i(value: Any, default: int = 0) -> int:
    return int(_f(value, float(default)))


def won(value: Any, *, sign: bool = False) -> str:
    number = _f(value)
    if sign:
        return f"{number:+,.0f}원"
    return f"{number:,.0f}원"


def pct(value: Any, *, digits: int = 2) -> str:
    return f"{_f(value):+.{digits}f}%"


def pnl_class(value: Any) -> str:
    number = _f(value)
    if number > 0:
        return "up"
    if number < 0:
        return "down"
    return "flat"


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _short_time(ts: str) -> str:
    """ISO/문자열 시각을 화면용 HH:MM:SS 로."""
    text = str(ts or "").strip()
    if not text:
        return "-"
    try:
        return datetime.fromisoformat(text).strftime("%H:%M:%S")
    except ValueError:
        return text[-8:] if len(text) >= 8 else text


def _short_reason(text: str, limit: int = 60) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 상태 로딩/정규화
# ---------------------------------------------------------------------------


def default_state() -> dict[str, Any]:
    """대시보드가 기대하는 최소 상태 구조."""
    return {
        "generated_at": "",
        "mode": "mock",
        "halt": {"active": False, "reason": None},
        "account": {
            "equity": 0.0,
            "cash": 0.0,
            "positions_eval": 0.0,
            "day_start_equity": 0.0,
            "day_pnl_krw": 0.0,
            "day_pnl_pct": 0.0,
            "realized_pnl_krw": 0.0,
            "unrealized_pnl_krw": 0.0,
        },
        "risk": {
            "daily_loss_limit_pct": 0.02,
            "stop_loss_pct": 0.03,
            "trailing_trigger_pct": 0.05,
            "trailing_gap_pct": 0.02,
            "max_position_pct": 0.10,
            "max_positions": 5,
            "cash_buffer_pct": 0.05,
            "max_api_errors": 5,
        },
        "api_errors": 0,
        "positions": [],
        "ai_logs": [],
        "unfilled": [],
        "orders": [],
        "stats": {"buy": 0, "sell": 0, "reject": 0, "win_rate": 0.0},
        "equity_curve": [],
    }


def normalize_state(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """누락/형변환 문제를 흡수해 렌더링이 깨지지 않게 한다."""
    state = default_state()
    if not raw:
        return state

    state["generated_at"] = str(raw.get("generated_at") or "")
    mode = str(raw.get("mode") or "mock")
    state["mode"] = mode if mode in MODE_LABELS else "mock"

    halt = raw.get("halt") or {}
    if isinstance(halt, dict):
        state["halt"] = {
            "active": bool(halt.get("active")),
            "reason": halt.get("reason"),
        }

    for section in ("account", "risk", "stats"):
        value = raw.get(section)
        if isinstance(value, dict):
            state[section].update(value)

    for key, value in state["account"].items():
        state["account"][key] = _f(value)
    for key in ("daily_loss_limit_pct", "stop_loss_pct", "trailing_trigger_pct",
                "trailing_gap_pct", "max_position_pct", "cash_buffer_pct"):
        state["risk"][key] = _f(state["risk"].get(key), default_state()["risk"][key])
    state["risk"]["max_positions"] = _i(
        state["risk"].get("max_positions"), default_state()["risk"]["max_positions"]
    )
    state["risk"]["max_api_errors"] = _i(
        state["risk"].get("max_api_errors"), default_state()["risk"]["max_api_errors"]
    )
    state["api_errors"] = _i(raw.get("api_errors"), 0)
    state["stats"]["buy"] = _i(state["stats"].get("buy"))
    state["stats"]["sell"] = _i(state["stats"].get("sell"))
    state["stats"]["reject"] = _i(state["stats"].get("reject"))
    state["stats"]["win_rate"] = _f(state["stats"].get("win_rate"))

    positions = raw.get("positions")
    state["positions"] = [p for p in positions if isinstance(p, dict)] if isinstance(positions, list) else []
    ai_logs = raw.get("ai_logs")
    state["ai_logs"] = [x for x in ai_logs if isinstance(x, dict)] if isinstance(ai_logs, list) else []
    unfilled = raw.get("unfilled")
    state["unfilled"] = [x for x in unfilled if isinstance(x, dict)] if isinstance(unfilled, list) else []
    orders = raw.get("orders")
    state["orders"] = [x for x in orders if isinstance(x, dict)] if isinstance(orders, list) else []

    curve = raw.get("equity_curve")
    if isinstance(curve, list):
        state["equity_curve"] = [
            {"ts": str(p.get("ts", "")), "equity": _f(p.get("equity"))}
            for p in curve
            if isinstance(p, dict)
        ]
    return state


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return default_state()
    try:
        return normalize_state(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        logger.warning("상태 파일을 읽지 못했습니다(%s): %s", path, exc)
        return default_state()


def load_journal_orders(path: Path, limit: int = 40) -> list[dict[str, Any]]:
    """매매일지 CSV 에서 주문/체결/보류 이벤트만 최신순으로 뽑는다."""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as fp:
            for row in csv.DictReader(fp):
                event = str(row.get("event") or "").strip().upper()
                if event not in ORDER_EVENTS:
                    continue
                rows.append(
                    {
                        "ts": str(row.get("ts") or ""),
                        "event": event,
                        "code": str(row.get("code") or ""),
                        "name": str(row.get("name") or ""),
                        "side": str(row.get("side") or ""),
                        "qty": _i(row.get("qty")),
                        "price": _f(row.get("price")),
                        "amount": _f(row.get("amount")),
                        "reason": str(row.get("reason") or ""),
                        "order_no": str(row.get("order_no") or ""),
                        "pnl_pct": _f(row.get("pnl_pct")),
                        "ai_confidence": _i(row.get("ai_confidence"), -1),
                    }
                )
    except (OSError, csv.Error) as exc:
        logger.warning("매매일지를 읽지 못했습니다(%s): %s", path, exc)
        return []
    return rows[-limit:][::-1]


# ---------------------------------------------------------------------------
# 샘플 상태(드라이런 데모)
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def sample_state(now: datetime | None = None) -> dict[str, Any]:
    """대시보드를 바로 확인할 수 있는 현실적인 샘플 상태.

    실제 엔진을 돌리지 않으므로 네트워크/자격증명이 필요 없고,
    UI 의 모든 패널(보유/리스크/AI/주문/자산곡선)이 채워진다.
    """
    now = now or datetime.now(TZ).replace(microsecond=0)

    def ago(minutes: int) -> str:
        return _iso(now - timedelta(minutes=minutes))

    equity = 12_438_500.0
    cash = 6_742_500.0
    curve: list[dict[str, Any]] = []
    base = 11_980_000.0
    for index in range(28):
        drift = (equity - base) * (index / 27)
        wobble = math.sin(index * 1.7) * 26_000 + math.cos(index * 0.6) * 14_000
        curve.append(
            {
                "ts": ago((27 - index) * 7),
                "equity": round(base + drift + wobble),
            }
        )
    curve[-1]["equity"] = equity

    positions = [
        {
            "code": "000660",
            "name": "SK하이닉스",
            "qty": 12,
            "sellable_qty": 12,
            "avg_price": 198_400.0,
            "current_price": 211_500.0,
            "pnl_pct": 6.60,
            "stop_price": 192_448.0,
            "high_water": 213_000.0,
            "trailing_trigger_price": 208_320.0,
            "trailing_line": 208_740.0,
            "trail_active": True,
            "eval_amount": 2_538_000.0,
        },
        {
            "code": "035420",
            "name": "NAVER",
            "qty": 8,
            "sellable_qty": 8,
            "avg_price": 215_000.0,
            "current_price": 209_500.0,
            "pnl_pct": -2.56,
            "stop_price": 208_550.0,
            "high_water": 215_000.0,
            "trailing_trigger_price": 225_750.0,
            "trailing_line": 210_700.0,
            "trail_active": False,
            "eval_amount": 1_676_000.0,
        },
        {
            "code": "005930",
            "name": "삼성전자",
            "qty": 20,
            "sellable_qty": 20,
            "avg_price": 72_800.0,
            "current_price": 74_100.0,
            "pnl_pct": 1.79,
            "stop_price": 70_616.0,
            "high_water": 74_500.0,
            "trailing_trigger_price": 76_440.0,
            "trailing_line": 73_010.0,
            "trail_active": False,
            "eval_amount": 1_482_000.0,
        },
    ]

    ai_logs = [
        {
            "ts": ago(3),
            "code": "000660",
            "name": "SK하이닉스",
            "approve": True,
            "confidence": 82,
            "engine": "openai",
            "summary": "HBM4 공급 계약으로 실적 모멘텀 지속, 악재 없음",
            "flags": [],
        },
        {
            "ts": ago(9),
            "code": "005930",
            "name": "삼성전자",
            "approve": True,
            "confidence": 71,
            "engine": "openai",
            "summary": "외국인 순매수 3일 연속, 반도체 업황 개선",
            "flags": [],
        },
        {
            "ts": ago(14),
            "code": "247540",
            "name": "에코프로비엠",
            "approve": False,
            "confidence": 34,
            "engine": "openai",
            "summary": "유상증자 결정 공시 — 단기 수급 부담",
            "flags": ["악재:유상증자", "희석"],
        },
        {
            "ts": ago(21),
            "code": "058470",
            "name": "리노공업",
            "approve": False,
            "confidence": 55,
            "engine": "rule",
            "summary": "뉴스·공시 정보가 없어 신뢰도 낮게 산정",
            "flags": ["NO_NEWS_INFO"],
        },
        {
            "ts": ago(28),
            "code": "035420",
            "name": "NAVER",
            "approve": True,
            "confidence": 64,
            "engine": "openai",
            "summary": "커머스 광고 매출 회복, 목표가 상향 보고서",
            "flags": [],
        },
    ]

    unfilled = [
        {
            "code": "005930",
            "name": "삼성전자",
            "side": "SELL",
            "qty": 5,
            "remaining_qty": 5,
            "price": 74_300.0,
            "order_no": "0001842",
        }
    ]

    orders = [
        {
            "ts": ago(2),
            "event": "BUY",
            "code": "000660",
            "name": "SK하이닉스",
            "side": "BUY",
            "qty": 12,
            "price": 198_400.0,
            "amount": 2_380_800.0,
            "reason": "변동성 돌파 | AI 승인 82 | 거래대금 5,120억",
            "order_no": "0001838",
            "pnl_pct": 0.0,
        },
        {
            "ts": ago(6),
            "event": "FILL",
            "code": "000660",
            "name": "SK하이닉스",
            "side": "BUY",
            "qty": 12,
            "price": 198_400.0,
            "amount": 2_380_800.0,
            "reason": "체결 확인(완료)",
            "order_no": "0001838",
            "pnl_pct": 0.0,
        },
        {
            "ts": ago(11),
            "event": "SELL",
            "code": "091990",
            "name": "셀트리온헬스케어",
            "side": "SELL",
            "qty": 15,
            "price": 71_200.0,
            "amount": 1_068_000.0,
            "reason": "trailing_stop: 고점 73,800원 대비 -2.0% 이탈",
            "order_no": "0001831",
            "pnl_pct": 4.85,
        },
        {
            "ts": ago(16),
            "event": "REJECT",
            "code": "247540",
            "name": "에코프로비엠",
            "side": "",
            "qty": 0,
            "price": 0.0,
            "amount": 0.0,
            "reason": "AI 거부: 유상증자 결정 공시 — 단기 수급 부담",
            "order_no": "",
            "pnl_pct": 0.0,
        },
        {
            "ts": ago(23),
            "event": "BUY",
            "code": "035420",
            "name": "NAVER",
            "side": "BUY",
            "qty": 8,
            "price": 215_000.0,
            "amount": 1_720_000.0,
            "reason": "눌림목 | AI 승인 64 | 5일선 부근 반등",
            "order_no": "0001824",
            "pnl_pct": 0.0,
        },
        {
            "ts": ago(31),
            "event": "ERROR",
            "code": "",
            "name": "",
            "side": "",
            "qty": 0,
            "price": 0.0,
            "amount": 0.0,
            "reason": "일봉 조회 실패: HTTP 429 (호출 한도) — 백오프 후 재시도",
            "order_no": "",
            "pnl_pct": 0.0,
        },
    ]

    return {
        "generated_at": _iso(now),
        "mode": "dry_run",
        "halt": {
            "active": False,
            "reason": None,
        },
        "account": {
            "equity": equity,
            "cash": cash,
            "positions_eval": sum(p["eval_amount"] for p in positions),
            "day_start_equity": 11_995_000.0,
            "day_pnl_krw": equity - 11_995_000.0,
            "day_pnl_pct": (equity / 11_995_000.0 - 1.0) * 100.0,
            "realized_pnl_krw": 51_800.0,
            "unrealized_pnl_krw": sum(
                (p["current_price"] - p["avg_price"]) * p["qty"] for p in positions
            ),
        },
        "risk": {
            "daily_loss_limit_pct": 0.02,
            "stop_loss_pct": 0.03,
            "trailing_trigger_pct": 0.05,
            "trailing_gap_pct": 0.02,
            "max_position_pct": 0.10,
            "max_positions": 5,
            "cash_buffer_pct": 0.05,
            "max_api_errors": 5,
        },
        "api_errors": 0,
        "positions": positions,
        "ai_logs": ai_logs,
        "unfilled": unfilled,
        "orders": orders,
        "stats": {"buy": 6, "sell": 4, "reject": 3, "win_rate": 75.0},
        "equity_curve": curve,
    }


def sample_journal_rows(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """샘플 상태의 주문을 매매일지 형식으로 변환."""
    rows: list[dict[str, Any]] = []
    for order in state.get("orders", []):
        rows.append(
            {
                "ts": order.get("ts", ""),
                "mode": "dry_run",
                "event": order.get("event", ""),
                "code": order.get("code", ""),
                "name": order.get("name", ""),
                "side": order.get("side", ""),
                "qty": order.get("qty", 0),
                "price": order.get("price", 0.0),
                "amount": order.get("amount", 0.0),
                "reason": order.get("reason", ""),
                "ai_confidence": order.get("ai_confidence", -1),
                "ai_flags": order.get("ai_flags", ""),
                "order_no": order.get("order_no", ""),
                "pnl_pct": order.get("pnl_pct", 0.0),
                "equity": order.get("equity", state.get("account", {}).get("equity", 0.0)),
            }
        )
    return rows


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def ensure_sample_files(log_dir: Path, *, force_journal: bool = False) -> tuple[Path, Path]:
    """드라이런용 샘플 상태/일지를 만든다(기존 실데이터는 덮어쓰지 않는다)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    state_path = log_dir / "dashboard_state.json"
    journal_path = log_dir / "trade_journal.csv"

    state = sample_state()
    write_json_atomic(state_path, state)

    should_write_journal = force_journal or not journal_path.exists() or journal_path.stat().st_size == 0
    if should_write_journal:
        with journal_path.open("w", newline="", encoding="utf-8-sig") as fp:
            writer = csv.DictWriter(fp, fieldnames=JOURNAL_FIELDS)
            writer.writeheader()
            for row in sample_journal_rows(state):
                writer.writerow(row)
    else:
        logger.info("기존 매매일지를 유지합니다(덮어쓰지 않음): %s", journal_path)
    return state_path, journal_path


# ---------------------------------------------------------------------------
# SVG 차트
# ---------------------------------------------------------------------------


def svg_sparkline(points: Sequence[Mapping[str, Any]], width: int = 620, height: int = 128) -> str:
    """자산 곡선 스파크라인(영역 + 라인 + 마지막 점)."""
    values = [_f(p.get("equity")) for p in points if _f(p.get("equity")) > 0]
    if len(values) < 2:
        return (
            f'<svg class="spark-svg" viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
            f'role="img" aria-label="자산 곡선 데이터 없음">'
            f'<line x1="0" y1="{height / 2}" x2="{width}" y2="{height / 2}" '
            f'stroke="rgba(122,140,170,.25)" stroke-dasharray="6 8"/>'
            f'<text x="{width / 2}" y="{height / 2 - 10}" text-anchor="middle" '
            f'fill="#7a8caa" font-size="13">자산 곡선 수집 중</text></svg>'
        )

    pad_x, pad_top, pad_bottom = 6.0, 14.0, 12.0
    low, high = min(values), max(values)
    span = high - low if high != low else 1.0
    step = (width - pad_x * 2) / (len(values) - 1)
    coords: list[tuple[float, float]] = []
    for index, value in enumerate(values):
        x = pad_x + step * index
        y = pad_top + (1 - (value - low) / span) * (height - pad_top - pad_bottom)
        coords.append((x, y))

    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    area = f"{coords[0][0]:.1f},{height - pad_bottom} {line} {coords[-1][0]:.1f},{height - pad_bottom}"
    last_x, last_y = coords[-1]
    rising = values[-1] >= values[0]
    color = "#2ee6a8" if rising else "#ff5c7a"
    grid = "".join(
        f'<line x1="0" y1="{height * f:.0f}" x2="{width}" y2="{height * f:.0f}" '
        f'stroke="rgba(122,140,170,.10)"/>'
        for f in (0.25, 0.5, 0.75)
    )
    return (
        f'<svg class="spark-svg" viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
        f'role="img" aria-label="자산 곡선">'
        f"<defs><linearGradient id=\"sparkFill\" x1=\"0\" y1=\"0\" x2=\"0\" y2=\"1\">"
        f'<stop offset="0%" stop-color="{color}" stop-opacity=".32"/>'
        f'<stop offset="100%" stop-color="{color}" stop-opacity="0"/>'
        f"</linearGradient></defs>"
        f"{grid}"
        f'<polygon points="{area}" fill="url(#sparkFill)"/>'
        f'<polyline points="{line}" fill="none" stroke="{color}" stroke-width="2.4" '
        f'stroke-linejoin="round" stroke-linecap="round"/>'
        f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="4.2" fill="{color}"/>'
        f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="8" fill="{color}" opacity=".18"/>'
        f"</svg>"
    )


def svg_loss_gauge(used_pct: float, limit_pct: float) -> str:
    """일일 손실 한도 사용률 반원 게이지."""
    used = _clamp(used_pct, 0, 100)
    if used < 50:
        color = "#2ee6a8"
    elif used < 80:
        color = "#ffb020"
    else:
        color = "#ff5c7a"

    # 반원 경로 길이 = π * r (r=82)
    arc_len = math.pi * 82
    dash = arc_len * used / 100

    return f"""
    <svg class="gauge-svg" viewBox="0 0 220 128" role="img" aria-label="일일 손실 한도 사용률 {used:.0f}%">
      <defs>
        <linearGradient id="gaugeGrad" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" stop-color="#2ee6a8"/>
          <stop offset="55%" stop-color="#ffb020"/>
          <stop offset="100%" stop-color="#ff5c7a"/>
        </linearGradient>
      </defs>
      <path d="M 28 112 A 82 82 0 0 1 192 112" fill="none"
            stroke="rgba(122,140,170,.18)" stroke-width="15" stroke-linecap="round"/>
      <path d="M 28 112 A 82 82 0 0 1 192 112" fill="none"
            stroke="{color}" stroke-width="15" stroke-linecap="round"
            stroke-dasharray="{dash:.1f} {arc_len:.1f}"/>
      <text x="110" y="94" text-anchor="middle" class="gauge-value" fill="{color}">{used:.0f}%</text>
      <text x="110" y="116" text-anchor="middle" class="gauge-label">한도 -{limit_pct:.1f}% 사용</text>
      <text x="28" y="126" text-anchor="middle" class="gauge-tick">0</text>
      <text x="192" y="126" text-anchor="middle" class="gauge-tick">-{limit_pct:.1f}%</text>
    </svg>
    """


def svg_ring(value: float, *, size: int = 58, stroke: int = 6, color: str = "#2ee6a8") -> str:
    """AI 신뢰도 링(0~100)."""
    radius = (size - stroke) / 2
    circumference = 2 * math.pi * radius
    filled = circumference * _clamp(value) / 100.0
    center = size / 2
    return (
        f'<svg class="ring-svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}" '
        f'role="img" aria-label="신뢰도 {value:.0f}">'
        f'<circle cx="{center}" cy="{center}" r="{radius}" fill="none" '
        f'stroke="rgba(122,140,170,.18)" stroke-width="{stroke}"/>'
        f'<circle cx="{center}" cy="{center}" r="{radius}" fill="none" stroke="{color}" '
        f'stroke-width="{stroke}" stroke-linecap="round" '
        f'stroke-dasharray="{filled:.1f} {circumference:.1f}" '
        f'transform="rotate(-90 {center} {center})"/>'
        f'<text x="{center}" y="{center + 4.5}" text-anchor="middle" class="ring-text" fill="{color}">'
        f"{_clamp(value):.0f}</text></svg>"
    )


# ---------------------------------------------------------------------------
# HTML 조각 렌더링
# ---------------------------------------------------------------------------


def _position_view(position: Mapping[str, Any], risk: Mapping[str, Any]) -> dict[str, Any]:
    """보유 종목 1건을 화면용 값으로 계산(손절/트레일링 위치 포함)."""
    entry = _f(position.get("avg_price"))
    current = _f(position.get("current_price"))
    qty = _i(position.get("qty"))
    pnl_pct = _f(position.get("pnl_pct"))
    if pnl_pct == 0 and entry > 0 and current > 0:
        pnl_pct = (current / entry - 1.0) * 100.0

    stop_pct = _f(risk.get("stop_loss_pct"), 0.03)
    trigger_pct = _f(risk.get("trailing_trigger_pct"), 0.05)
    gap_pct = _f(risk.get("trailing_gap_pct"), 0.02)

    stop_price = _f(position.get("stop_price")) or entry * (1 - stop_pct)
    trigger_price = _f(position.get("trailing_trigger_price")) or entry * (1 + trigger_pct)
    high_water = max(_f(position.get("high_water"), current), current)
    trailing_line = _f(position.get("trailing_line")) or high_water * (1 - gap_pct)
    trail_active = bool(position.get("trail_active")) or high_water >= trigger_price

    low = stop_price * 0.997 if stop_price > 0 else 0.0
    high_bound = max(current, trigger_price, trailing_line) * 1.01
    span = high_bound - low if high_bound > low else 1.0
    marker_pos = _clamp((current - low) / span * 100)
    entry_pos = _clamp((entry - low) / span * 100)
    trigger_pos = _clamp((trigger_price - low) / span * 100)

    return {
        "code": str(position.get("code") or ""),
        "name": str(position.get("name") or position.get("code") or ""),
        "qty": qty,
        "avg_price": entry,
        "current_price": current,
        "pnl_pct": pnl_pct,
        "pnl_class": pnl_class(pnl_pct),
        "eval_amount": _f(position.get("eval_amount")) or current * qty,
        "stop_price": stop_price,
        "trailing_line": trailing_line,
        "trail_active": trail_active,
        "marker_pos": marker_pos,
        "entry_pos": entry_pos,
        "trigger_pos": trigger_pos,
        "stop_pct": stop_pct * 100,
        "trigger_pct": trigger_pct * 100,
    }


def render_positions(positions: Sequence[Mapping[str, Any]], risk: Mapping[str, Any]) -> str:
    if not positions:
        return (
            '<tr><td colspan="8" class="empty">'
            "<b>보유 종목이 없습니다.</b> 엔진이 매수하면 이곳에 손절/트레일링 게이지와 함께 표시됩니다."
            "</td></tr>"
        )

    rows: list[str] = []
    for position in positions:
        view = _position_view(position, risk)
        trail_cell = (
            f'<span class="badge tiny ok">익절 대기</span>'
            f'<span class="sub">기준 {won(view["trailing_line"])}</span>'
            if view["trail_active"]
            else f'<span class="badge tiny idle">대기</span>'
            f'<span class="sub">+{view["trigger_pct"]:.0f}% 도달 시</span>'
        )
        rows.append(
            f"""
            <tr>
              <td class="stock">
                <span class="stock-name">{esc(view["name"])}</span>
                <span class="stock-code">{esc(view["code"])}</span>
              </td>
              <td class="num">{view["qty"]:,}주</td>
              <td class="num">{won(view["avg_price"])}</td>
              <td class="num strong">{won(view["current_price"])}</td>
              <td class="num {view["pnl_class"]}">{pct(view["pnl_pct"])}
                  <span class="sub">{won(view["eval_amount"])}</span></td>
              <td class="num down-soft">{won(view["stop_price"])}
                  <span class="sub">-{view["stop_pct"]:.1f}%</span></td>
              <td>{trail_cell}</td>
              <td class="risk-cell">
                <div class="riskbar" title="현재가 위치: 손절~트레일링 구간">
                  <span class="riskbar-track"></span>
                  <span class="riskbar-entry" style="left:{view["entry_pos"]:.1f}%"></span>
                  <span class="riskbar-trigger" style="left:{view["trigger_pos"]:.1f}%"></span>
                  <span class="riskbar-marker {view["pnl_class"]}" style="left:{view["marker_pos"]:.1f}%"></span>
                </div>
                <div class="riskbar-labels">
                  <span>손절</span><span>진입</span><span>+{view["trigger_pct"]:.0f}%</span>
                </div>
              </td>
            </tr>
            """
        )
    return "".join(rows)


def render_ai_logs(logs: Sequence[Mapping[str, Any]], *, limit: int = 8) -> str:
    if not logs:
        return (
            '<div class="empty-card"><b>AI 판단 로그가 없습니다.</b>'
            "<span>스캔이 돌면 승인/보류 판단이 이곳에 쌓입니다.</span></div>"
        )

    cards: list[str] = []
    for entry in list(logs)[-limit:][::-1]:
        approve = bool(entry.get("approve"))
        confidence = _clamp(_f(entry.get("confidence")))
        color = "#2ee6a8" if approve else "#ff5c7a"
        badge = (
            '<span class="badge tiny approve">승인</span>'
            if approve
            else '<span class="badge tiny hold">보류</span>'
        )
        flags = entry.get("flags") or entry.get("risk_flags") or []
        if isinstance(flags, str):
            flags = [f for f in flags.split("|") if f]
        chips = "".join(f'<span class="chip">{esc(flag)}</span>' for flag in flags[:4])
        if not chips:
            chips = '<span class="chip ok">리스크 없음</span>'

        cards.append(
            f"""
            <article class="ai-card {"ai-approve" if approve else "ai-hold"}">
              <div class="ai-ring">{svg_ring(confidence, color=color)}</div>
              <div class="ai-body">
                <div class="ai-top">
                  <div>
                    <span class="stock-name">{esc(entry.get("name") or entry.get("code"))}</span>
                    <span class="stock-code">{esc(entry.get("code"))}</span>
                  </div>
                  {badge}
                </div>
                <p class="ai-summary">{esc(entry.get("summary") or "-")}</p>
                <div class="ai-tags">{chips}</div>
                <div class="ai-meta">
                  <span>{esc(entry.get("engine") or "rule")}</span>
                  <span>{_short_time(str(entry.get("ts") or ""))}</span>
                </div>
              </div>
            </article>
            """
        )
    return "".join(cards)


def _event_meta(event: str) -> tuple[str, str]:
    mapping = {
        "BUY": ("매수", "buy"),
        "SELL": ("매도", "sell"),
        "FILL": ("체결", "fill"),
        "REJECT": ("보류", "reject"),
        "ERROR": ("오류", "error"),
        "HALT": ("중단", "halt"),
        "UNFILLED": ("미체결", "unfilled"),
    }
    return mapping.get(event, (event or "-", "idle"))


def render_orders(
    jobs: Sequence[Mapping[str, Any]], unfilled: Sequence[Mapping[str, Any]] = ()
) -> str:
    rows: list[str] = []

    for order in unfilled:
        side = str(order.get("side") or "")
        side_label = "매도" if side == "SELL" else "매수"
        rows.append(
            f"""
            <tr class="row-unfilled">
              <td class="mono muted">대기</td>
              <td><span class="badge tiny unfilled">미체결</span></td>
              <td class="stock"><span class="stock-name">{esc(order.get("name") or order.get("code"))}</span>
                  <span class="stock-code">{esc(order.get("code"))}</span></td>
              <td><span class="side {side.lower()}">{side_label}</span></td>
              <td class="num">{_i(order.get("remaining_qty") or order.get("qty")):,}주</td>
              <td class="num">{won(order.get("price"))}</td>
              <td class="num muted">-</td>
              <td class="reason">주문번호 {esc(order.get("order_no") or "-")}</td>
              <td class="num flat">-</td>
            </tr>
            """
        )

    for order in jobs:
        event = str(order.get("event") or "").upper()
        label, css = _event_meta(event)
        side = str(order.get("side") or "").upper()
        side_html = (
            f'<span class="side {"sell" if side == "SELL" else "buy"}">'
            f'{"매도" if side == "SELL" else "매수"}</span>'
            if side in {"BUY", "SELL"}
            else '<span class="muted">-</span>'
        )
        pnl = _f(order.get("pnl_pct"))
        pnl_html = (
            f'<span class="{pnl_class(pnl)}">{pct(pnl)}</span>'
            if event in {"SELL", "FILL"} and pnl
            else '<span class="muted">-</span>'
        )
        rows.append(
            f"""
            <tr>
              <td class="mono muted">{_short_time(str(order.get("ts") or ""))}</td>
              <td><span class="badge tiny {css}">{label}</span></td>
              <td class="stock"><span class="stock-name">{esc(order.get("name") or order.get("code") or "-")}</span>
                  <span class="stock-code">{esc(order.get("code"))}</span></td>
              <td>{side_html}</td>
              <td class="num">{_i(order.get("qty")):,}주</td>
              <td class="num">{won(order.get("price")) if _f(order.get("price")) else "-"}</td>
              <td class="num">{won(order.get("amount")) if _f(order.get("amount")) else "-"}</td>
              <td class="reason" title="{esc(order.get("reason"))}">{esc(_short_reason(str(order.get("reason") or "")))}</td>
              <td class="num">{pnl_html}</td>
            </tr>
            """
        )

    if not rows:
        return (
            '<tr><td colspan="9" class="empty"><b>주문 이력이 없습니다.</b>'
            "매매일지(logs/trade_journal.csv)가 쌓이면 이곳에 표시됩니다.</td></tr>"
        )
    return "".join(rows)


def render_stats(stats: Mapping[str, Any]) -> str:
    buy = _i(stats.get("buy"))
    sell = _i(stats.get("sell"))
    reject = _i(stats.get("reject"))
    win_rate = _f(stats.get("win_rate"))
    total = max(1, buy + sell)
    return f"""
      <div class="stat-row"><span>매수</span><b class="up">{buy}</b></div>
      <div class="stat-row"><span>매도</span><b class="down">{sell}</b></div>
      <div class="stat-row"><span>보류</span><b class="warn">{reject}</b></div>
      <div class="stat-row"><span>승률</span><b>{win_rate:.0f}%</b></div>
      <div class="stat-bar"><i style="width:{min(100, buy / total * 100):.0f}%"></i></div>
      <p class="stat-note">매수 {buy} / 매도 {sell} 기준</p>
    """


# ---------------------------------------------------------------------------
# 페이지 렌더링
# ---------------------------------------------------------------------------


def render_page(
    state: Mapping[str, Any],
    orders: Sequence[Mapping[str, Any]],
    *,
    refresh_sec: int = 10,
    state_path: Path | None = None,
    journal_path: Path | None = None,
) -> str:
    """대시보드 HTML 전체를 만든다(템플릿 플레이스홀더 치환)."""
    state = normalize_state(state)
    # 매매일지/상태 파일 어느 쪽에서 왔든 최신순으로 통일한다.
    orders = sorted(
        (o for o in orders if isinstance(o, Mapping)),
        key=lambda o: str(o.get("ts") or ""),
        reverse=True,
    )
    account = state["account"]
    risk = state["risk"]
    halt = state["halt"]

    mode_label, mode_class = MODE_LABELS.get(str(state["mode"]), MODE_LABELS["mock"])
    halt_active = bool(halt.get("active"))
    halt_label = "HALT · 신규 매수 중단" if halt_active else "정상 가동"
    halt_class = "halt-on" if halt_active else "halt-off"

    equity = _f(account.get("equity"))
    cash = _f(account.get("cash"))
    day_pnl_krw = _f(account.get("day_pnl_krw"))
    day_pnl_pct = _f(account.get("day_pnl_pct"))
    realized = _f(account.get("realized_pnl_krw"))
    unrealized = _f(account.get("unrealized_pnl_krw"))

    limit_pct = _f(risk.get("daily_loss_limit_pct"), 0.02) * 100
    used_pct = 0.0 if day_pnl_pct >= 0 else min(100.0, abs(day_pnl_pct) / limit_pct * 100)

    generated = str(state.get("generated_at") or "-")
    try:
        generated_display = datetime.fromisoformat(generated).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        generated_display = generated

    mapping = {
        "MODE_LABEL": esc(mode_label),
        "MODE_CLASS": mode_class,
        "HALT_LABEL": esc(halt_label),
        "HALT_CLASS": halt_class,
        "HALT_REASON": esc(halt.get("reason") or "킬 스위치 정상"),
        "EQUITY": won(equity),
        "CASH": won(cash),
        "POSITIONS_EVAL": won(account.get("positions_eval")),
        "DAY_PNL": won(day_pnl_krw, sign=True),
        "DAY_PNL_CLASS": pnl_class(day_pnl_krw),
        "DAY_PNL_PCT": pct(day_pnl_pct),
        "REALIZED": won(realized, sign=True),
        "UNREALIZED": won(unrealized, sign=True),
        "REALIZED_CLASS": pnl_class(realized),
        "UNREALIZED_CLASS": pnl_class(unrealized),
        "SPARKLINE": svg_sparkline(state["equity_curve"]),
        "LOSS_GAUGE": svg_loss_gauge(used_pct, limit_pct),
        "LOSS_USED": f"{used_pct:.0f}",
        "STOP_LOSS": f"-{_f(risk.get('stop_loss_pct'), 0.03) * 100:.1f}%",
        "TRAIL_TRIGGER": f"+{_f(risk.get('trailing_trigger_pct'), 0.05) * 100:.1f}%",
        "TRAIL_GAP": f"-{_f(risk.get('trailing_gap_pct'), 0.02) * 100:.1f}%",
        "MAX_POSITION": f"{_f(risk.get('max_position_pct'), 0.10) * 100:.0f}%",
        "MAX_POSITIONS": str(_i(risk.get("max_positions"), 5)),
        "POSITION_ROWS": render_positions(state["positions"], risk),
        "POSITION_COUNT": str(len(state["positions"])),
        "AI_CARDS": render_ai_logs(state["ai_logs"]),
        "AI_COUNT": str(len(state["ai_logs"])),
        "ORDER_ROWS": render_orders(orders, state["unfilled"]),
        "ORDER_COUNT": str(len(orders) + len(state["unfilled"])),
        "STATS": render_stats(state["stats"]),
        "GENERATED_AT": esc(generated_display),
        "STAMP": esc(state.get("generated_at") or ""),
        "LOSS_LIMIT": f"{limit_pct:.1f}",
        "CASH_RATIO": f"{(cash / equity * 100) if equity > 0 else 0.0:.1f}%",
        "CASH_BUFFER": f"{_f(risk.get('cash_buffer_pct'), 0.05) * 100:.0f}%",
        "HALT_STATE_CLASS": "on" if halt_active else "",
        "HALT_SHORT": "신규 매수 중단" if halt_active else "정상 가동 중",
        "API_ERRORS": str(_i(state.get("api_errors"), 0)),
        "MAX_API_ERRORS": str(_i(risk.get("max_api_errors"), 5)),
        "REFRESH_SEC": str(refresh_sec),
        "STATE_PATH": esc(str(state_path or "logs/dashboard_state.json")),
        "JOURNAL_PATH": esc(str(journal_path or "logs/trade_journal.csv")),
        "MODE_NOTE": (
            "실제 계좌 데이터입니다. 화면을 외부에 노출하지 마세요."
            if state["mode"] == "real"
            else "모의/가상 데이터입니다. 실제 주문이 아닙니다."
        ),
    }

    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    for key, value in mapping.items():
        template = template.replace("{{" + key + "}}", str(value))

    # 치환되지 않은 플레이스홀더가 있으면 조용히 비우지 말고 로그로 알린다.
    if "{{" in template:
        logger.warning("치환되지 않은 템플릿 변수가 있습니다.")
    return template


# ---------------------------------------------------------------------------
# HTTP 서버
# ---------------------------------------------------------------------------


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(
    state_path: Path,
    journal_path: Path,
    refresh_sec: int,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "KiwoomDashboard/1.0"

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler 규약)
            path = urlparse(self.path).path
            try:
                if path in ("/", "/index.html"):
                    state = load_state(state_path)
                    orders = load_journal_orders(journal_path) or state["orders"]
                    page = render_page(
                        state,
                        orders,
                        refresh_sec=refresh_sec,
                        state_path=state_path,
                        journal_path=journal_path,
                    )
                    self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/api/state":
                    state = load_state(state_path)
                    orders = load_journal_orders(journal_path) or state["orders"]
                    orders = sorted(
                        orders, key=lambda o: str(o.get("ts") or ""), reverse=True
                    )
                    payload = {"state": state, "orders": orders}
                    self._send(
                        200,
                        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                elif path == "/health":
                    self._send(200, b"ok", "text/plain; charset=utf-8")
                elif path == "/favicon.ico":
                    self._send(204, b"", "image/x-icon")
                else:
                    self._send(404, b"not found", "text/plain; charset=utf-8")
            except BrokenPipeError:
                return
            except Exception as exc:  # 대시보드가 죽지 않게 마지막 방어선
                logger.exception("요청 처리 실패: %s", exc)
                self._send(500, b"internal error", "text/plain; charset=utf-8")

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("%s - %s", self.address_string(), fmt % args)

    return Handler


def serve(
    state_path: Path,
    journal_path: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    refresh_sec: int = 10,
    open_browser: bool = False,
) -> None:
    handler = make_handler(state_path, journal_path, refresh_sec)
    httpd = DashboardServer((host, port), handler)
    actual_port = httpd.server_address[1]
    url = f"http://{host}:{actual_port}"
    print("=" * 64)
    print(" 키움 AI 자동매매 — 모니터링 대시보드")
    print("=" * 64)
    print(f" 접속 주소 : {url}")
    print(f" 상태 파일 : {state_path}")
    print(f" 매매일지  : {journal_path}")
    print(f" 자동 갱신 : {refresh_sec}초 (페이지 새로고침)")
    if host not in ("127.0.0.1", "localhost"):
        print(" ⚠ 외부 인터페이스에 바인딩되었습니다. 계좌 정보 노출에 주의하세요.")
    print(" 종료: Ctrl+C")
    print("=" * 64)
    sys.stdout.flush()
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n대시보드를 종료합니다.")
    finally:
        httpd.server_close()


def _log_dir_from_env() -> Path:
    raw = os.getenv("LOG_DIR", "logs")
    path = Path(raw)
    return path if path.is_absolute() else BASE_DIR / path


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="키움 AI 자동매매 모니터링 대시보드(읽기 전용)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="샘플 상태/매매일지를 생성해 UI를 바로 확인",
    )
    parser.add_argument(
        "--generate-only",
        action="store_true",
        help="샘플 상태만 생성하고 서버는 띄우지 않음(--dry-run 과 함께)",
    )
    parser.add_argument("--host", default=os.getenv("DASHBOARD_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("DASHBOARD_PORT", "8765")))
    parser.add_argument(
        "--refresh", type=int, default=int(os.getenv("DASHBOARD_REFRESH_SEC", "10"))
    )
    parser.add_argument("--open", action="store_true", help="브라우저를 자동으로 연다")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    log_dir = _log_dir_from_env()
    state_path = log_dir / "dashboard_state.json"
    journal_path = log_dir / "trade_journal.csv"

    if args.dry_run:
        state_path, journal_path = ensure_sample_files(log_dir)
        print(f"샘플 상태 생성: {state_path}")
        print(f"샘플 매매일지: {journal_path} (없을 때만 생성, 기존 파일 유지)")
        if args.generate_only:
            print("--generate-only: 서버를 띄우지 않고 종료합니다.")
            return 0
    elif not state_path.exists():
        print(f"상태 파일이 없습니다: {state_path}")
        print("먼저 `python main.py --dry-run --once` 를 실행하거나,")
        print("`python dashboard.py --dry-run` 으로 샘플 화면을 확인하세요.")
        print("(빈 대시보드로 서버는 계속 실행됩니다)")

    try:
        serve(
            state_path,
            journal_path,
            host=args.host,
            port=args.port,
            refresh_sec=max(2, args.refresh),
            open_browser=args.open,
        )
    except OSError as exc:
        print(f"서버를 시작하지 못했습니다: {exc}", file=sys.stderr)
        print("다른 포트를 사용해 보세요: python dashboard.py --port 8766", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

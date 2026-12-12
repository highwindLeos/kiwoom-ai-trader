"""AI 애널리스트 — 정량 통과 종목의 뉴스·공시를 검토해 매수 승인 여부를 JSON 으로만 받는다.

핵심 원칙
---------
1. **AI 는 가격/수량을 계산하지 않는다.** 진입가·손절가·목표가·주문수량은 모두
   ``strategy``/``risk_guard`` 코드가 계산한다. AI 는 "매수 승인 여부, 신뢰도,
   리스크 플래그"만 돌려준다.
2. **출력은 엄격한 JSON 하나**여야 한다. 형식이 어긋나면 **매수 거부(fail-closed)** 로
   처리한다. 자연어 응답을 해석해서 승인으로 바꾸는 일은 없다.
3. API 키가 없거나 ``AI_ENABLED=false`` 면 규칙 기반 fallback 으로 동작한다.
   규칙 기반은 악재 키워드 차단용 최소 장치이며, 실제 투자 판단 품질은 보장하지 않는다.

뉴스 입력 형식(``data/news/{종목코드}.json``)
---------------------------------------------
    [
      {"title": "…", "summary": "…", "source": "…", "published": "2026-12-08 09:10"},
      ...
    ]
또는 ``{"items": [...]}``. ``{종목코드}.txt`` 는 한 줄에 한 건(제목만)으로 읽는다.
뉴스/공시 수집은 이 패키지에 포함되어 있지 않다 — 사용자가 채우거나 별도 수집기를 붙인다.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import requests

from config import Settings
from strategy import Candidate

logger = logging.getLogger(__name__)

#: AI 가 반드시 지켜야 하는 JSON 키(추가 키가 있으면 형식 위반으로 본다)
REQUIRED_KEYS: frozenset[str] = frozenset({"approve", "confidence", "risk_flags", "summary"})

MAX_NEWS_ITEMS = 10
MAX_FLAGS = 10

#: 규칙 기반 fallback 이 악재로 보는 키워드(부분 일치)
NEGATIVE_KEYWORDS: tuple[str, ...] = (
    "유상증자",
    "무상감자",
    "감자",
    "관리종목",
    "불성실공시",
    "횡령",
    "배임",
    "소송",
    "상장폐지",
    "거래정지",
    "전환사채",
    "신주인수권",
    "CB ",
    "블록딜",
    "최대주주",
    "지분 매도",
    "지분매도",
    "실적 부진",
    "실적부진",
    "영업손실",
    "적자",
    "리콜",
    "제재",
    "과징금",
    "압수수색",
    "상장적격성",
    "감사의견",
    "자본잠식",
    "투자경고",
    "투자주의",
    "단기과열",
    "화재",
    "가동 중단",
    "공급 중단",
)

#: 규칙 기반 fallback 이 긍정 신호로 보는 키워드(신뢰도 가산)
POSITIVE_KEYWORDS: tuple[str, ...] = (
    "수주",
    "계약",
    "공급",
    "실적 개선",
    "흑자",
    "최대 실적",
    "신제품",
    "임상",
    "승인",
    "증설",
    "자사주",
    "배당",
    "호조",
)


# ---------------------------------------------------------------------------
# 값 객체
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewsItem:
    """뉴스/공시 한 건."""

    title: str
    summary: str = ""
    source: str = ""
    published: str = ""


@dataclass(frozen=True)
class AiVerdict:
    """AI(또는 규칙 기반) 판단 결과."""

    approve: bool
    confidence: int
    risk_flags: list[str] = field(default_factory=list)
    summary: str = ""
    engine: str = "rule"       # rule / openai / openai-error
    raw: str = ""              # 디버깅용 원문(일지에는 저장하지 않음)

    @property
    def flags_text(self) -> str:
        return "|".join(self.risk_flags)


# ---------------------------------------------------------------------------
# 뉴스 로딩
# ---------------------------------------------------------------------------


def load_news(news_dir: Path, code: str, limit: int = MAX_NEWS_ITEMS) -> list[NewsItem]:
    """``data/news/{code}.json`` 또는 ``.txt`` 에서 뉴스를 읽는다. 없으면 빈 목록."""
    base = Path(news_dir)
    if not base.exists():
        return []

    json_path = base / f"{code}.json"
    if json_path.exists():
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("뉴스 파일 파싱 실패(%s): %s", json_path, exc)
            return []
        items = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            logger.warning("뉴스 파일 형식이 올바르지 않습니다: %s", json_path)
            return []
        result: list[NewsItem] = []
        for item in items[:limit]:
            if isinstance(item, str):
                result.append(NewsItem(title=item))
            elif isinstance(item, dict):
                result.append(
                    NewsItem(
                        title=str(item.get("title") or "").strip(),
                        summary=str(item.get("summary") or "").strip(),
                        source=str(item.get("source") or "").strip(),
                        published=str(item.get("published") or "").strip(),
                    )
                )
        return [n for n in result if n.title or n.summary]

    txt_path = base / f"{code}.txt"
    if txt_path.exists():
        try:
            lines = txt_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            logger.warning("뉴스 파일 읽기 실패(%s): %s", txt_path, exc)
            return []
        return [NewsItem(title=line.strip()) for line in lines if line.strip()][:limit]

    return []


# ---------------------------------------------------------------------------
# 규칙 기반 fallback
# ---------------------------------------------------------------------------


class RuleBasedAnalyst:
    """외부 AI 없이 키워드만으로 악재를 차단하는 보수적 fallback.

    한계: 문맥을 이해하지 못하고, '유상증자 철회' 같은 긍정적 문맥도 악재로 본다.
    실전 투입 전에는 반드시 실제 LLM 또는 사람의 검토를 붙이는 것을 권한다.
    """

    def analyze(self, candidate: Candidate, news: Sequence[NewsItem]) -> AiVerdict:
        if not news:
            # 정보가 없으면 '승인'이지만 신뢰도를 낮게 준다.
            # 기본 임계값(60)에서는 매수되지 않으므로 사실상 보류된다.
            return AiVerdict(
                approve=True,
                confidence=40,
                risk_flags=["NO_NEWS_INFO"],
                summary="뉴스·공시 정보가 없어 신뢰도를 낮게 산정",
                engine="rule",
            )

        text = " ".join(f"{n.title} {n.summary}" for n in news)
        flags = self._find_flags(text)
        if flags:
            return AiVerdict(
                approve=False,
                confidence=max(0, 20 - 5 * (len(flags) - 1)),
                risk_flags=flags[:MAX_FLAGS],
                summary="악재 키워드가 확인되어 매수 거부",
                engine="rule",
            )

        positives = [kw for kw in POSITIVE_KEYWORDS if kw in text]
        confidence = int(min(65.0, max(30.0, candidate.quant_score * 0.6 + 20.0 + 3.0 * len(positives))))
        summary = "악재 키워드 없음"
        if positives:
            summary += f" / 긍정 키워드 {len(positives)}건"
        return AiVerdict(
            approve=True,
            confidence=confidence,
            risk_flags=[],
            summary=summary,
            engine="rule",
        )

    @staticmethod
    def _find_flags(text: str) -> list[str]:
        flags: list[str] = []
        for keyword in NEGATIVE_KEYWORDS:
            if keyword in text:
                flags.append(f"악재:{keyword.strip()}")
        # 중복 제거(순서 유지)
        return list(dict.fromkeys(flags))


# ---------------------------------------------------------------------------
# AI 애널리스트
# ---------------------------------------------------------------------------


SYSTEM_PROMPT = """당신은 국내주식 단기/스윙 매매의 보조 애널리스트입니다.
주어진 종목의 정량 지표와 최근 뉴스·공시 요약만 근거로 매수 승인 여부를 판단합니다.

출력은 아래 JSON 객체 **하나만** 출력하세요. 설명, 인사말, 마크다운, 코드블록을 붙이지 마세요.
{"approve": true, "confidence": 0, "risk_flags": [], "summary": ""}

규칙:
- approve: true 또는 false (불리언)
- confidence: 0~100 정수. 정보가 부족하거나 불확실하면 낮게.
- risk_flags: 문자열 배열. 악재가 있으면 "유상증자", "관리종목", "횡령/배임", "실적악화"처럼 짧게.
- summary: 80자 이내 한 문장.
- 제공된 뉴스/공시에 없는 사실을 추론하거나 만들어내지 마세요.
- 다음이 확인되면 반드시 approve=false: 유상증자/감자, 관리종목 지정, 횡령·배임, 소송,
  상장폐지 사유, 거래정지, 불성실공시, 전환사채 대량 발행, 실적 급감, 최대주주 지분 매도.
- 뉴스·공시가 제공되지 않았으면 approve=false, confidence=0.
- 목표가, 손절가, 주문수량, 주문가격은 절대 계산하지 마세요. 그 값은 다른 코드가 계산합니다.
"""


class AiAnalyst:
    """OpenAI 호환 Chat Completions 또는 규칙 기반 fallback."""

    def __init__(self, settings: Settings, *, force_rule_based: bool = False) -> None:
        self.settings = settings
        self._rule = RuleBasedAnalyst()
        use_openai = (
            not force_rule_based
            and settings.ai_enabled
            and bool(settings.openai_api_key)
        )
        self.engine = "openai" if use_openai else "rule"
        if self.engine == "rule" and settings.ai_enabled and not force_rule_based:
            logger.warning(
                "OPENAI_API_KEY 가 없어 규칙 기반 애널리스트로 동작합니다. "
                "실전 전에는 AI 검토를 붙이는 것을 권합니다."
            )

    def analyze(self, candidate: Candidate, news: Sequence[NewsItem]) -> AiVerdict:
        """후보 1건에 대한 판단. 어떤 경우에도 예외를 밖으로 던지지 않는다."""
        if self.engine == "rule":
            return self._rule.analyze(candidate, news)
        try:
            return self._analyze_with_llm(candidate, news)
        except Exception as exc:  # 네트워크/파싱/형식 오류 모두 fail-closed
            logger.warning("AI 분석 실패 — 매수 거부로 처리: %s", exc)
            return AiVerdict(
                approve=False,
                confidence=0,
                risk_flags=["AI_ERROR"],
                summary=f"AI 호출/응답 오류: {type(exc).__name__}",
                engine="openai-error",
            )

    # 내부 -------------------------------------------------------------
    def _analyze_with_llm(self, candidate: Candidate, news: Sequence[NewsItem]) -> AiVerdict:
        user_payload = {
            "종목": {
                "코드": candidate.code,
                "이름": candidate.name,
                "전략": candidate.tag_ko,
                "현재가": candidate.last_price,
                "당일등락률": round(candidate.change_pct, 2),
                "20일선": candidate.ma20,
                "ATR퍼센트": candidate.atr_pct,
                "정량점수": candidate.quant_score,
                "정량근거": candidate.reasons[:5],
            },
            "뉴스": [
                {
                    "제목": n.title,
                    "요약": n.summary,
                    "출처": n.source,
                    "시각": n.published,
                }
                for n in news[:MAX_NEWS_ITEMS]
            ],
        }

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(user_payload, ensure_ascii=False),
            },
        ]
        text = self._chat(messages)
        return self._parse_verdict(text)

    def _chat(self, messages: list[dict[str, str]]) -> str:
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.settings.ai_model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": 300,
            "response_format": {"type": "json_object"},
        }
        resp = requests.post(
            url, headers=headers, json=payload, timeout=self.settings.ai_timeout_sec
        )
        if resp.status_code == 400 and "response_format" in resp.text:
            # 일부 OpenAI 호환 서버는 response_format 을 지원하지 않는다 → 1회만 재시도
            payload.pop("response_format", None)
            resp = requests.post(
                url, headers=headers, json=payload, timeout=self.settings.ai_timeout_sec
            )
        resp.raise_for_status()
        data = resp.json()
        try:
            return str(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError(f"Chat Completions 응답 구조가 예상과 다릅니다: {data}") from exc

    def _parse_verdict(self, text: str) -> AiVerdict:
        """엄격한 JSON 검증. 한 항목이라도 형식이 어긋나면 ValueError."""
        cleaned = (text or "").strip()
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"JSON 객체를 찾을 수 없습니다: {text[:200]!r}")
        data = json.loads(cleaned[start : end + 1])

        if not isinstance(data, dict):
            raise ValueError("응답이 JSON 객체가 아닙니다.")
        keys = set(data.keys())
        if keys != REQUIRED_KEYS:
            raise ValueError(f"JSON 키가 규격과 다릅니다: {sorted(keys)}")

        approve = data["approve"]
        if not isinstance(approve, bool):
            raise ValueError("approve 는 불리언이어야 합니다.")

        confidence = data["confidence"]
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError("confidence 는 숫자여야 합니다.")
        confidence = int(max(0, min(100, confidence)))

        flags = data["risk_flags"]
        if not isinstance(flags, list) or any(not isinstance(f, str) for f in flags):
            raise ValueError("risk_flags 는 문자열 배열이어야 합니다.")
        flags = [f.strip()[:40] for f in flags if f.strip()][:MAX_FLAGS]

        summary = data["summary"]
        if not isinstance(summary, str):
            raise ValueError("summary 는 문자열이어야 합니다.")
        summary = summary.strip()[:200]

        # 악재 플래그가 있는데 approve=true 라면 거부로 강등한다(보수적 해석).
        if flags and approve:
            approve = False
            summary = (summary + " / 리스크 플래그로 승인 강등").strip()

        return AiVerdict(
            approve=approve,
            confidence=confidence,
            risk_flags=flags,
            summary=summary,
            engine="openai",
            raw=text[:500],
        )

"""
company_context.py (공용)
-------------------------
회사 맥락 조립 — 러너가 `claude -p`에 실어 보낼 재료 (SPEC-RUNNER-001 요구 1).

이전 구현은 **기계의 로컬 문서 폴더**를 읽었다. 그래서 한 기계에서 여러 회사를
다루면 남의 회사 업무에 다른 회사 서류가 실렸다 (실측으로 확인한 결함).
이 모듈은 **회사 스코프 DB만** 읽는다 — 경계를 코드가 아니라 RLS가 지킨다.

[HARD] 코어 규약 (`_shared/CLAUDE.md` 3층 규칙): 우리 환경을 아무것도 모른다.
볼트 경로도, 우리 프로젝트 이름도, 우리 에이전트 명단도 없다. 서류는 인자로
주어지고, 조립은 순수 함수다.

── 3층은 순서가 있다 ───────────────────────────────────────
    사실(fact) → 절차(procedure) → 교훈(lesson)

"무엇이 참인가" 다음에 "어떻게 하는가", 마지막에 "무엇을 하지 말 것인가" 순이다.
예산이 모자라 잘릴 때 **교훈이 먼저 잘리는** 순서이기도 한데, 의도한 것이다 —
사실 없이 만든 글은 지어낸 글이 되지만, 교훈 없이 만든 글은 한 번 반려될 뿐이다.

── 예산 ────────────────────────────────────────────────────
글자 수로 센다. 토크나이저를 싣지 않으려는 것이고(러너 다이어트), 한국어는
대략 글자당 1토큰 안쪽이라 상한으로는 충분히 안전하다. 정확한 토큰 수가 필요한
자리가 아니다 — 프롬프트가 터지지 않게 막는 것이 목적이다.
"""

from __future__ import annotations

from typing import Any

# 층 순서 = 조립 순서 = 잘리는 역순.
KINDS = ("fact", "procedure", "lesson")

_HEAD = {
    "fact": "회사 사실",
    "procedure": "하는 방법",
    "lesson": "하지 말 것",
}

# 기본 상한 (글자). 넘으면 뒤쪽 층부터 줄인다.
DEFAULT_BUDGET = 12_000

# 서류 하나가 통째로 예산을 먹지 않게 하는 개별 상한.
PER_DOC = 2_000


def _clip(text: str, limit: int) -> str:
    """길면 자르되, 잘렸다는 것을 숨기지 않는다."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …(줄임)"


def select(documents: list, *, kind: str) -> list:
    """그 층의 살아있는 서류만, 최근 갱신 순 (순수)."""
    out = [d for d in documents
           if isinstance(d, dict)
           and str(d.get("kind") or "fact") == kind
           and d.get("enabled", True)
           and str(d.get("body") or "").strip()]
    return sorted(out, key=lambda d: str(d.get("updated_at") or ""), reverse=True)


def build(documents: list, *, budget: int = DEFAULT_BUDGET,
          per_doc: int = PER_DOC) -> str:
    """서류 목록 → 프롬프트에 실을 한 덩어리 (순수 함수).

    서류가 하나도 없으면 **빈 문자열**이다. 그게 정직한 상태다 — 새로 연 회사는
    아직 아무것도 안 올렸고, 없는 맥락을 지어내면 그 위에서 글이 만들어진다.
    """
    if not isinstance(documents, (list, tuple)):
        return ""

    parts: list[str] = []
    used = 0
    for kind in KINDS:
        chosen = select(documents, kind=kind)
        if not chosen:
            continue
        block: list[str] = []
        for d in chosen:
            body = _clip(str(d.get("body") or ""), per_doc)
            title = str(d.get("title") or "").strip()
            piece = f"- {title}: {body}" if title else f"- {body}"
            if used + len(piece) > budget:
                break            # 예산 초과 — 이 층은 여기까지
            block.append(piece)
            used += len(piece)
        if block:
            parts.append(f"[{_HEAD[kind]}]\n" + "\n".join(block))
    return "\n\n".join(parts)


def summary(documents: list) -> str:
    """무엇이 실렸는지 한 줄 (로그용). 내용이 아니라 개수만 — 서류는 회사 자산이다."""
    counts = [f"{_HEAD[k]} {len(select(documents, kind=k))}건" for k in KINDS]
    return " · ".join(counts)


# ── IO ───────────────────────────────────────────────────────
def fetch(client, *, limit: int = 100) -> list:
    """이 회사의 서류 (RLS가 자기 회사만 준다).

    실패를 빈 목록으로 바꾸지 않는다 — 맥락 없이 만든 글과 맥락이 원래 없는 글은
    다르고, 전자는 조회가 고장 났다는 신호다. 삼킬지는 호출부가 정한다.
    """
    return client.select("document", select="kind,title,body,enabled,updated_at",
                         enabled="eq.true", order="updated_at.desc",
                         limit=str(limit))

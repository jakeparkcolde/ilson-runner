"""
publish_gate.py (공용)
----------------------
결재함의 승인 건 → "지금 이걸 내보내도 되는가"의 판정 (SPEC-PUBLISH-001 요구 3·6).

**네트워크가 없다.** 판정과 조립만 한다 — 실제 발행은 `meta_publish`가, 중복
방지는 `execution` 표의 UNIQUE가 맡는다. 여기가 순수해야 "안 나가야 할 것이
나가는" 경우를 네트워크 없이 다 세어볼 수 있다.

── 왜 조립이 여기 한 곳인가 ────────────────────────────────
원본(tide.pub)은 본문+해시태그 조립 규칙이 **5곳에 복제**돼 있다:
`api/social/publish` 2회 · `cron/publish` · `schedule/retry` · `topics/publish-now`.
2026-08-09 사고 3건이 정확히 이 병에서 났다 — 같은 규칙을 두 곳에 손으로 복제해
웹 승인만 예약 시각을 버렸고, 웹 승인만 링크 댓글을 안 달았다.

요구 3이 "승인 경로가 늘어도 언제·무엇을 낼지 정하는 코드는 한 곳"이라고 요구한
자리이므로, 옮기며 하나로 모은다.

── 안 나가야 할 것을 세 겹으로 막는다 ─────────────────────
  ① 상태     — 'queued'(승인)만. pending·rejected·cancelled·published는 안 나간다.
  ② 시작선   — 회사의 `publish_since` 이후에 승인된 건만.
               **없으면 아무것도 안 나간다** (설정을 깜빡한 것이 "과거 전부 발행"이
               되면 안 된다. 실측: 이관 시점 결재함에 이미 나간 queued가 107건이었다.)
  ③ 예약     — `scheduled_at`이 미래면 아직이다.
그리고 넷째 겹은 DB에 있다 — `execution.approval_id` UNIQUE (중복 집행 차단).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# 승인 = 예약 큐잉. 이 시스템에 `approved`라는 상태는 없다
# (20260809225111 마이그레이션 주석 참고).
APPROVED = "queued"

SUPPORTED_PLATFORMS = ("threads", "instagram")

# 안 내보내는 사유 — 화면·로그가 같은 낱말을 쓴다.
SKIP_NOT_APPROVED = "not_approved"
SKIP_BEFORE_START = "before_start"
SKIP_NOT_DUE = "not_due"
SKIP_NO_PLATFORM = "no_platform"
SKIP_EMPTY = "empty"

_WHY = {
    SKIP_NOT_APPROVED: "승인된 건이 아니에요",
    SKIP_BEFORE_START: "러너 집행 시작선 이전 건이에요",
    SKIP_NOT_DUE: "예약 시각이 아직이에요",
    SKIP_NO_PLATFORM: "어디로 낼지가 없어요",
    SKIP_EMPTY: "내보낼 내용이 비어 있어요",
}


class GateError(ValueError):
    """판정할 수 없다 — 조용히 통과시키지 않는다."""


def _as_utc(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(
        tzinfo=timezone.utc)


def compose_text(payload: Any) -> str:
    """본문 + 해시태그를 한 덩어리로 (원본과 같은 규칙, 이제 한 곳).

    원본: `content + (해시태그 있으면 "\\n\\n" + "#태그" 공백 이음)`.
    태그의 `#`는 붙여 주고, 이미 `#`로 시작하면 두 번 붙이지 않는다.
    """
    if not isinstance(payload, dict):
        return ""
    content = str(payload.get("content") or "").strip()
    raw_tags = payload.get("hashtags")
    tags = [str(t).strip().lstrip("#") for t in raw_tags] if isinstance(
        raw_tags, (list, tuple)) else []
    tags = [t for t in tags if t]
    if not tags:
        return content
    return f"{content}\n\n" + " ".join(f"#{t}" for t in tags)


def media_of(payload: Any) -> list:
    """발행에 쓸 미디어 목록 (없으면 빈 목록 = 텍스트 글)."""
    if not isinstance(payload, dict):
        return []
    for key in ("slides", "images", "image_urls"):
        got = payload.get(key)
        if isinstance(got, (list, tuple)) and got:
            return list(got)
    one = payload.get("image_url") or payload.get("imageUrl")
    return [one] if one else []


def decide(approval: dict, *, now: datetime, publish_since: Any) -> dict:
    """이 건을 지금 내보내도 되는가 (순수).

    반환: {"go": bool, "why": 사유코드, "label": 사람말, "platform": ..., "text": ...}

    `go`가 True인 것만 집행한다. 사유를 코드로 돌려주는 이유는 화면과 로그가
    같은 낱말을 쓰게 하기 위해서다 — "왜 안 나갔지"의 답이 갈리면 안 된다.
    """
    if not isinstance(approval, dict):
        raise GateError(f"결재 건 모양이 아니다: {approval!r}")

    def no(why: str) -> dict:
        return {"go": False, "why": why, "label": _WHY[why],
                "platform": "", "text": ""}

    if str(approval.get("status") or "") != APPROVED:
        return no(SKIP_NOT_APPROVED)

    # ② 시작선 — 없으면 아무것도 안 나간다. 안전한 쪽이 기본이다.
    start = _as_utc(publish_since)
    if start is None:
        return no(SKIP_BEFORE_START)
    decided = _as_utc(approval.get("decided_at")) or _as_utc(
        approval.get("created_at"))
    if decided is None or decided <= start:
        return no(SKIP_BEFORE_START)

    # ③ 예약 시각 — 없으면 "지금 내도 되는 것"으로 본다(승인 시점이 곧 지시다).
    when = _as_utc(approval.get("scheduled_at"))
    if when is not None and when > now:
        return no(SKIP_NOT_DUE)

    platform = str(approval.get("platform") or "").strip().lower()
    if platform not in SUPPORTED_PLATFORMS:
        return no(SKIP_NO_PLATFORM)

    text = compose_text(approval.get("payload"))
    media = media_of(approval.get("payload"))
    if not text and not media:
        return no(SKIP_EMPTY)
    # 인스타는 이미지가 필수다 — 텍스트만 있는 건을 보내면 플랫폼이 거부한다.
    if platform == "instagram" and not media:
        return no(SKIP_EMPTY)

    return {"go": True, "why": "", "label": "내보낼 수 있어요",
            "platform": platform, "text": text, "media": media}

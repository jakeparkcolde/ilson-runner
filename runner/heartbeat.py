"""
heartbeat.py
------------
러너 생존 신호 — 현황판의 "사무실 불" (SPEC-RUNNER-001 요구사항 5).

러너가 살아 있으면 주기적으로 `public.runner.last_beat_at`을 찍고, 현황판은 그
시각 하나로 사무실에 불이 켜졌는지 판단한다.

**네 가지 상태를 뭉뚱그리지 않는다.** 이게 이 모듈의 핵심이다.

    없음      러너를 등록한 적이 없다        → "아직 사무소를 차리지 않았어요"
    설치 전   등록은 했는데 한 번도 안 뛰었다 → "코드는 드렸는데 아직 안 켜졌어요"
    켜짐      최근에 뛰었다                  → "일하고 있어요"
    꺼짐      한동안 안 뛰었다               → "꺼져 있어요"

"없음"과 "설치 전"과 "꺼짐"을 전부 "꺼짐"으로 뭉치면, 사장님은 기계가 고장 난 줄
알고 껐다 켠다 — 정작 설치를 안 한 것인데. 반대로 셋을 다 "준비 중"으로 뭉치면
진짜 장애가 조용히 묻힌다. 모르는 것을 아는 척하지 않는 것과 같은 규율이다.

**한 번 놓친 것으로 꺼졌다고 하지 않는다.** 판정 창을 박동 주기의 3배로 둔다.
네트워크가 한 번 끊기거나 기계가 잠깐 바쁜 것으로 "사무실 불이 꺼졌습니다" 알림이
가면, 그 알림은 곧 무시된다. 두 번 연속 놓쳐야 꺼진 것으로 본다.

시각은 전부 UTC 인식 datetime으로 다룬다. naive datetime은 거부한다 — 시간대를
잃은 시각으로 "몇 분 지났나"를 재면 9시간짜리 오판이 난다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

BEAT_EVERY = timedelta(minutes=5)        # 러너가 찍는 주기
ON_WITHIN = BEAT_EVERY * 3               # 이 안에 뛰었으면 켜진 것 (한 번 놓쳐도 봐준다)
ALERT_AFTER = timedelta(hours=24)        # 이만큼 꺼져 있으면 사장님께 알린다

NONE = "none"            # 러너 행 자체가 없다
NEVER = "never"          # 등록만 되고 한 번도 안 뛰었다
ON = "on"
OFF = "off"
UNKNOWN = "unknown"      # 시각을 읽을 수 없다 — 켜졌다고도 꺼졌다고도 하지 않는다

_LABEL = {
    NONE: "아직 사무소를 차리지 않았어요",
    NEVER: "코드는 드렸는데 아직 안 켜졌어요",
    ON: "일하고 있어요",
    OFF: "꺼져 있어요",
    UNKNOWN: "상태를 알 수 없어요",
}


@dataclass(frozen=True)
class Beat:
    """판정 결과. `state`로 분기하고 `label`을 화면에 쓴다."""
    state: str
    label: str
    since: timedelta | None      # 마지막 박동 이후 경과 (모르면 None)
    needs_alert: bool            # 오래 꺼져 있어 알릴 때가 됐는가


def _as_utc(value) -> datetime | None:
    """DB에서 온 시각을 UTC 인식 datetime으로. 못 읽으면 None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if dt.tzinfo is None:
        # 시간대 없는 시각은 받지 않는다 — 9시간 어긋난 판정보다 "모른다"가 낫다.
        return None
    return dt.astimezone(timezone.utc)


def judge(last_beat_at, *, now: datetime, exists: bool = True) -> Beat:
    """마지막 박동 시각 하나로 사무실 불을 판정한다 (순수 함수).

    `exists=False`는 러너 행 자체가 없는 경우 — 설치를 안 한 것이지 고장이 아니다.
    """
    if not exists:
        return Beat(NONE, _LABEL[NONE], None, False)

    beat = _as_utc(last_beat_at)
    if beat is None:
        state = NEVER if (last_beat_at is None or last_beat_at == "") else UNKNOWN
        return Beat(state, _LABEL[state], None, False)

    now_utc = now.astimezone(timezone.utc) if now.tzinfo else None
    if now_utc is None:
        return Beat(UNKNOWN, _LABEL[UNKNOWN], None, False)

    since = now_utc - beat
    if since < timedelta(0):
        # 미래 시각 — 기계 시계가 앞서 있다. 꺼졌다고 할 근거는 없으므로 켜진 것으로
        # 보되 경과를 0으로 둔다(음수 경과를 화면에 흘리지 않는다).
        return Beat(ON, _LABEL[ON], timedelta(0), False)
    if since <= ON_WITHIN:
        return Beat(ON, _LABEL[ON], since, False)
    return Beat(OFF, _LABEL[OFF], since, since >= ALERT_AFTER)


def ago_text(since: timedelta | None) -> str:
    """경과를 사람 말로. 판정과 분리해 둔다 — 화면 문구만 바뀔 때 로직을 안 건드린다."""
    if since is None:
        return ""
    s = int(since.total_seconds())
    if s < 60:
        return "방금"
    if s < 3600:
        return f"{s // 60}분 전"
    if s < 86400:
        return f"{s // 3600}시간 전"
    return f"{s // 86400}일 전"


def beat_payload(*, now: datetime, agent_version: str = "") -> dict:
    """러너가 DB에 쓸 내용. 쓰기 자체는 호출부(자격증명을 쥔 쪽)가 한다.

    이 모듈은 네트워크를 모른다 — 순수하게 유지해야 판정을 테스트할 수 있고,
    러너에 실을 때도 가볍다.
    """
    payload = {"last_beat_at": now.astimezone(timezone.utc).isoformat()}
    if agent_version:
        payload["agent_version"] = agent_version
    return payload

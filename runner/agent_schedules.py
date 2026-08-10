"""
agent_schedules.py
------------------
정기 에이전트의 **주기 정의**와 완료 판정 마커 (SPEC-RUNNER-001 수용기준 2).

원래 이 셋은 `claude_auth_check.py` 안에 있었다. 그 파일은 결번 감지 말고도
우리 Discord 웹훅·healthchecks 데드맨 스위치·맥 알림창을 들고 있는 651줄짜리
**우리 운영 도구**인데, 러너의 캐치업(`catchup.py`)이 여기 있는 선언 셋을 빌려
쓴다는 이유 하나로 통째로 러너에 실려 있었다.

    catchup.py → claude_auth_check.py (651줄, 우리 알림 경로 포함)
                 ↳ 실제로 필요한 것은 아래 셋뿐

선언을 이리로 옮겨 그 고리를 끊는다. 러너는 이 작은 파일만 지고 가고,
우리 알림 경로는 러너에 실리지 않는다 — 값이 비어서 조용한 것이 아니라
**코드가 없어서** 없는 상태가 된다. 그게 "러너에는 우리 비밀 없음"의 뜻이다.

기존 이름은 `claude_auth_check`에서도 그대로 import 된다. 부르던 곳을 전부
고치지 않고 옮기기 위한 것이고, 그쪽이 정본이 아니라 이쪽이 정본이다.

⚠️ `AGENT_SCHEDULES`는 **우리 회사 명단**이다 (`sellable-module.md`가 금지한
"팀 명단 하드코딩"). 남의 회사 러너에는 맞지 않는 표라, 언젠가 주입식으로
바꿔야 한다 — 이번 작업의 범위는 알림 경로를 떼는 데까지다.
"""

from __future__ import annotations

from dataclasses import dataclass

# 완료 판정 문자열 (heartbeat.sh와 동일 규약, _shared/CLAUDE.md 5장)
COMPLETION_MARKER = "작업 완료"


@dataclass(frozen=True)
class AgentSchedule:
    """정기 에이전트 스케줄. cadence로 예정일을 계산한다."""
    name: str
    log_glob: str          # AGENTS_ROOT 기준 상대, "{date}" 플레이스홀더 포함
    cadence: str           # "daily" | "weekly" | "monthly"
    weekday: int = 1       # weekly: isoweekday (1=Mon..7=Sun)
    day: int = 1           # monthly: 1..28


# 실제 로그 파일명 패턴 검증 완료 (2026-07-03):
#   KC: curator-{date}.log / order-desk·crm·analyst: {date}.log / research: research-{date}.log
AGENT_SCHEDULES: tuple[AgentSchedule, ...] = (
    AgentSchedule("knowledge-curator", "knowledge-curator/logs/curator-{date}.log", "daily"),
    AgentSchedule("order-desk", "order-desk/logs/{date}.log", "daily"),
    AgentSchedule("research", "research/logs/research-{date}.log", "weekly", weekday=1),
    AgentSchedule("crm", "crm/logs/{date}.log", "weekly", weekday=1),
    AgentSchedule("analyst", "analyst/logs/{date}.log", "monthly", day=1),
    # INFRA-001 E-1: 캐치업 대상 확장과 함께 누락 감지에도 편입 (2026-07-17)
    AgentSchedule("collector", "collector/logs/{date}.log", "daily"),
    AgentSchedule("propose", "propose/logs/{date}.log", "monthly", day=1),
)

"""
catchup.py — 스케줄 결번 캐치업 판단 (SPEC-INFRA-001 E-1)
----------------------------------------------------------
launchd `StartCalendarInterval`은 수면·꺼짐 중 예정 시각이 지나면 **그냥 결번**한다.
ledger의 D-3 캐치업(시간별 tick + durable 게이트)을 함대 전체로 일반화한 순수 판단 모듈.

역할 분리:
- 결번 **감지 증거**(로그 존재 + "작업 완료" 마커)와 **주기 정의**(AGENT_SCHEDULES)는
  claude_auth_check가 소유 — 여기서 재사용 (중복 선언 금지).
- 에이전트별 **정책**은 orchestrator agents_registry의 `catchup` 필드가 소유 —
  본 모듈은 인자로 받는다 (_shared → orchestrator 역참조 금지).
- **실행/경보**는 orchestrator 상주 데몬의 시간별 tick이 담당 (수면 복귀 후 1h 내 반응).
  본 모듈은 "무엇을 해야 하는가"만 결정론적으로 답한다.

정책 문법 (registry `catchup` 필드):
- "none"            : 캐치업 안 함 — 결번은 경보만 (auth-check 일일 경보와 별개로,
                      결번 확정 시 1회 안내)
- "same-day"        : 예정 당일에 한해 지연 실행 (자정 지나면 경보만)
- "window-N-days"   : 예정일로부터 N일 이내면 지연 실행 (예: 월간 리포트 window-3-days)

dedup: 같은 (agent, 예정일)에 대한 run/alert는 durable state로 1회만.

주의: import 부수효과 없음 (U-4 패턴). state는 _shared/state/catchup.json (gitignore).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

# 감지 증거·주기 정의 재사용 (같은 _shared/tools — sys.path 동일 전제)
#
# 예전엔 claude_auth_check에서 가져왔다. 그 파일은 결번 감지 말고도 우리 Discord
# 웹훅·healthchecks 데드맨 스위치를 들고 있는 651줄짜리 우리 운영 도구라,
# 선언 셋을 빌리는 대가로 러너가 우리 알림 경로를 통째로 지고 갔다
# (RUNNER-001 수용기준 2 "러너에는 우리 비밀 없음"). 정본을 agent_schedules로
# 옮겨 그 고리를 끊었다 — 러너는 이제 작은 이 파일만 지고 간다.
from agent_schedules import (  # noqa: F401 — AgentSchedule은 타입 참조용
    AGENT_SCHEDULES,
    AgentSchedule,
    COMPLETION_MARKER,
)

AGENTS_ROOT = Path(__file__).resolve().parent.parent.parent
STATE_PATH = Path(__file__).resolve().parent.parent / "state" / "catchup.json"

# 예정 시각 (KST hour) — launchd plist StartCalendarInterval과 손동기화 (2026-07-17 실측).
# plist 변경 시 여기도 갱신 (auth_check AGENT_SCHEDULES가 cadence를, 여기가 시각을 소유).
DUE_HOURS: dict[str, int] = {
    "knowledge-curator": 23,
    "order-desk": 8,
    "research": 10,
    "crm": 9,
    "analyst": 9,
    "collector": 7,
    "propose": 9,
}

# 예정 시각 + 유예(진행 중 여지) 이후부터 결번으로 판정
GRACE_MIN = 90

_WINDOW_RE = re.compile(r"^window-(\d+)-days$")


@dataclass(frozen=True)
class CatchupAction:
    """orchestrator tick이 수행할 1건의 결정."""
    agent: str
    due_date: date
    kind: str          # "run" | "alert"
    reason: str        # 사람용 한 줄


def parse_policy(policy: str) -> int | None:
    """정책 → 실행 허용 윈도(일). none→None, same-day→0, window-N-days→N. 그 외 None."""
    if policy == "same-day":
        return 0
    m = _WINDOW_RE.match(policy or "")
    if m:
        return int(m.group(1))
    return None  # "none" 및 미상 → 실행 안 함


def scheduled_dates_between(sched: AgentSchedule, start: date, end: date) -> list[date]:
    """[start, end] 구간의 예정일 목록 (cadence 전개, 과거→최근 순)."""
    out: list[date] = []
    d = start
    while d <= end:
        if sched.cadence == "daily":
            out.append(d)
        elif sched.cadence == "weekly" and d.isoweekday() == sched.weekday:
            out.append(d)
        elif sched.cadence == "monthly" and d.day == sched.day:
            out.append(d)
        d += timedelta(days=1)
    return out


def evidence_ok(sched: AgentSchedule, due: date, *, root: Path | None = None) -> bool:
    """해당 예정일 실행 증거 — 로그 존재 + 완료 마커 (auth-check와 동일 기준)."""
    base = Path(root) if root is not None else AGENTS_ROOT
    log_path = base / sched.log_glob.format(date=due.strftime("%Y-%m-%d"))
    if not log_path.exists():
        return False
    try:
        return COMPLETION_MARKER in log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _due_passed(due: date, now: datetime, agent: str) -> bool:
    """예정일의 (시각+유예)가 지났는가 — 아직이면 결번 아님."""
    hour = DUE_HOURS.get(agent, 0)
    due_dt = datetime(due.year, due.month, due.day, hour, 0, tzinfo=now.tzinfo)
    return now >= due_dt + timedelta(minutes=GRACE_MIN)


def read_state(path: Path = STATE_PATH) -> dict:
    try:
        if Path(path).exists():
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def mark_done(agent: str, due: date, kind: str, *, now: datetime, path: Path = STATE_PATH) -> None:
    """(agent, 예정일) 처리 기록 — 재시작·재tick에도 1회만 (best-effort)."""
    try:
        state = read_state(path)
        done = state.setdefault("done", {})
        done[f"{agent}:{due.isoformat()}"] = {"kind": kind, "at": now.isoformat()}
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.parent / f".{p.name}.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass  # 기록 실패는 다음 tick 중복 위험만 — 실행측 증거 확인이 2차 방어


def decide(
    now: datetime,
    policies: dict[str, str],
    *,
    root: Path | None = None,
    state_path: Path = STATE_PATH,
    alert_window_days: int = 2,
) -> list[CatchupAction]:
    """지금 수행할 캐치업 결정 목록 (결정론).

    - run: 정책 윈도 내 최신 미실행 예정일 1건만 (오래된 월간분까지 소급 실행하지 않음
      — 과거분은 auth-check 경보 영역).
    - alert: 윈도를 벗어난(또는 정책 none) 최신 결번 1건 — 1회만 안내.
    """
    done = read_state(state_path).get("done", {})
    today = now.date()
    actions: list[CatchupAction] = []

    for sched in AGENT_SCHEDULES:
        policy = policies.get(sched.name, "none")
        window = parse_policy(policy)
        lookback = max(window or 0, alert_window_days)
        cands = [
            d for d in scheduled_dates_between(sched, today - timedelta(days=lookback), today)
            if _due_passed(d, now, sched.name)
        ]
        # 최신 예정일부터 — 실행/경보는 가장 최근 결번 1건만
        for due in reversed(cands):
            if evidence_ok(sched, due, root=root):
                break  # 최신이 정상이면 그 이전은 auth-check 영역
            key = f"{sched.name}:{due.isoformat()}"
            if key in done:
                break
            age = (today - due).days
            if window is not None and age <= window:
                actions.append(CatchupAction(
                    sched.name, due, "run",
                    f"{due} 예정({policy}) 결번 → 지연 실행",
                ))
            else:
                actions.append(CatchupAction(
                    sched.name, due, "alert",
                    f"{due} 예정 결번 — 정책({policy})상 미실행, 경보만",
                ))
            break  # agent당 1건
    return actions

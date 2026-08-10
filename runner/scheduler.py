"""
scheduler.py — 정기 실행 선언 단일화 (1단계: 공통 게이트 + 상태 도장)
--------------------------------------------------------------------

문제: 정기 실행에 관한 사실이 **6곳에 손동기화**되고 있다 —
모듈의 `should_run`/`read_state`/`mark_ran`, 봇의 `_xxx_tick`/`@tasks.loop`/
`on_ready` 기동 블록/`FORCE_ONCE` 게이트. 20개 루프가 이 패턴을 각자 복제한다.

이미 드리프트가 관측됐다. 같은 "마지막 실행 도장"을 네 가지 이름으로 부른다:
`last_run_date`(16) · `last_ran_date`(8) · `last_run_week`(8) · `last_recap_date`(2).
게이트 로직도 미묘하게 갈린다 — `weekdays` 튜플 vs `weekday` 단수,
`RUN_HOUR_KST` vs `RUN_FROM_HOUR`.

원칙: **정기 실행에 관한 사실은 여기 한 곳에만 선언**한다.
`agents_registry.py`가 에이전트 목록 4곳 손동기화를 없앤 것과 같은 처방이다.

이 모듈이 하는 것 (1단계):
  - 게이트 4축(요일·시각·주기·시작일)을 하나로 통일 (`should_run`)
  - 실행 도장을 한 파일·한 키 이름으로 통일 (`read_stamp` / `mark_ran`)
  - 계정별 스코프 도장 지원 (content_retro의 계정별 주1회 패턴)

이 모듈이 하지 않는 것:
  - 기존 20개 루프를 건드리지 않는다. 병행 가동이며, 새 스케줄부터 이쪽을 쓴다.
  - 봇 배선(tick/loop/기동)은 2단계 — 여기서는 순수 게이트만 다룬다.

전부 순수 함수 + 파일 IO 하나. LLM·네트워크·발송 경로 없음.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# 상태 저장은 _shared/tools/state_store.py 한 곳으로 모였다 (SPEC-TENANT-001 M3).
_SHARED_TOOLS = Path(__file__).resolve().parent.parent / "_shared" / "tools"
if str(_SHARED_TOOLS) not in sys.path:
    sys.path.insert(0, str(_SHARED_TOOLS))
from state_store import read_path, write_path  # noqa: E402

logger = logging.getLogger(__name__)

STATE_PATH = Path(__file__).parent / "state" / "scheduler.json"

MON, TUE, WED, THU, FRI, SAT, SUN = range(7)   # datetime.weekday() 규약

# 도장 키 이름 — 단 하나. 모듈마다 다르게 부르던 4종을 여기로 모은다.
STAMP_KEY = "last_run"


@dataclass(frozen=True)
class When:
    """실행 조건 (순수 선언).

    축이 네 개다:
      weekdays  — 실행 요일. None이면 매일.
      hour      — 이 시각(KST) 이후에만. 앞선 tick은 그냥 지나간다.
      period    — "daily": 하루 1회 / "weekly": 주 1회(놓치면 그 주 안에 만회)
      not_before— 이 날짜(YYYY-MM-DD) 이전엔 아예 돌지 않는다. 표본이 없는
                  시작 구간을 건너뛸 때 쓴다.

    `period="weekly"`가 `weekdays` 단독과 다른 점: weekly는 지정 요일을 **놓쳐도**
    그 주 안이면 다음 tick에 만회한다(도장이 주 단위라서). 요일 단독 + daily는
    그날을 놓치면 다음 주까지 안 돈다. 데몬이 재시작·다운되는 환경에서는
    "그 주에 한 번은 반드시"가 필요한 보고류에 weekly가 맞다.
    """
    hour: int = 0
    weekdays: tuple[int, ...] | None = None
    period: str = "daily"           # "daily" | "weekly"
    not_before: str | None = None   # "YYYY-MM-DD"

    def __post_init__(self) -> None:
        if self.period not in ("daily", "weekly"):
            raise ValueError(f"period는 daily|weekly (받음: {self.period!r})")
        if not 0 <= self.hour <= 23:
            raise ValueError(f"hour는 0~23 (받음: {self.hour})")
        if self.period == "weekly" and not self.weekdays:
            raise ValueError("period='weekly'는 weekdays가 필요하다 (기준 요일)")


def stamp_of(when: When, now: datetime) -> str:
    """이번 주기를 식별하는 도장 값 (순수).

    daily  → "2026-08-02"        (그날 1회)
    weekly → "2026-W31"          (그 주 1회 — 요일을 놓쳐도 주 안이면 만회)
    """
    if when.period == "weekly":
        iso = now.isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"
    return now.strftime("%Y-%m-%d")


def should_run(when: When, now: datetime, last_stamp: str | None) -> bool:
    """지금 돌 차례인가 (순수) — 4축을 한 곳에서 판정한다."""
    if when.not_before and now.strftime("%Y-%m-%d") < when.not_before:
        return False
    if when.hour and now.hour < when.hour:
        return False
    if when.weekdays is not None:
        if when.period == "weekly":
            # 기준 요일을 지났으면 그 주 안에서 만회 가능.
            if now.weekday() < min(when.weekdays):
                return False
        elif now.weekday() not in when.weekdays:
            return False
    return last_stamp != stamp_of(when, now)


# ── 도장 상태 (파일 IO) ───────────────────────────────────────
def _read_all(path: Path = STATE_PATH) -> dict:
    return read_path(path)


def _entry_key(name: str, scope: str | None) -> str:
    """스코프별 도장 — 계정별로 따로 도는 스케줄(content_retro 패턴)을 위해."""
    return f"{name}#{scope}" if scope else name


def read_stamp(name: str, *, scope: str | None = None,
               path: Path = STATE_PATH) -> str | None:
    """마지막 실행 도장. 없으면 None (= 한 번도 안 돎)."""
    rec = _read_all(path).get(_entry_key(name, scope))
    if not isinstance(rec, dict):
        return None
    v = rec.get(STAMP_KEY)
    return v if isinstance(v, str) else None


def mark_ran(name: str, when: When, now: datetime, *,
             scope: str | None = None, path: Path = STATE_PATH) -> None:
    """이번 주기 도장을 찍는다 (원자적 교체).

    **게시·산출이 성공한 뒤에만** 부를 것 — 먼저 찍으면 실패했을 때 그 주기를
    통째로 건너뛴다. 기존 모듈들이 지켜온 규약을 그대로 따른다.
    """
    state = _read_all(path)
    state[_entry_key(name, scope)] = {
        STAMP_KEY: stamp_of(when, now),
        "updated_at": now.isoformat(),
    }
    # 종전 임시 파일 이름이 `.tmp` 고정이라 동시 쓰기에 취약했고 fsync도 없었다.
    # 도장은 캐치업 정확성("정확히 1회")의 근거라 쓰기 중 유실이 특히 위험하다.
    write_path(path, state)


def due(name: str, when: When, now: datetime, *,
        scope: str | None = None, path: Path = STATE_PATH) -> bool:
    """`read_stamp` + `should_run` 합본 — 호출측 상용구를 줄인다."""
    return should_run(when, now, read_stamp(name, scope=scope, path=path))


# ── 2단계: 스케줄 선언 + 공통 러너 ────────────────────────────
#
# 1단계가 "언제 도는가"를 통일했다면, 여기는 "무엇을 도는가"의 배선을 통일한다.
# 봇의 `_xxx_tick` / `@tasks.loop` / `on_ready` 기동 블록 / `FORCE_ONCE` 게이트
# 네 벌을 스케줄마다 복제하던 것을, 레지스트리 한 항목 + 공통 러너로 대체한다.
#
# 적용 범위: **주기당 1회** 도는 일(보고·초안·집계)에 한한다. @5m·@10m 스윕처럼
# 도장 없이 매번 도는 폴러는 성격이 다르므로 여기 넣지 않는다.

# run 계약: async (client, now, scope) -> bool
#   True  = 도장을 찍는다 (실제로 했든, 할 일이 없어 정상 종료했든)
#   False = 도장을 찍지 않는다 (다음 tick 재시도)
#   예외  = 러너가 흡수하고 도장을 찍지 않는다 (데몬은 계속)
RunFn = Callable[["object", datetime, "str | None"], Awaitable[bool]]


@dataclass(frozen=True)
class Schedule:
    """정기 실행 한 건에 관한 모든 선언적 사실."""
    name: str                       # 도장 키 겸 로그 라벨 (고유)
    when: When
    run: RunFn
    label: str = ""                 # 사람이 읽을 이름 (로그용, 없으면 name)
    force_env: str | None = None    # 강제 1회 실행 환경변수
    scopes: tuple[str, ...] = ()    # 비면 1회, 있으면 스코프마다 각각 (계정별 등)

    @property
    def display(self) -> str:
        return self.label or self.name


def validate(schedules: Sequence[Schedule]) -> None:
    """레지스트리 자체의 정합성 — 이름 중복은 도장을 덮어써 조용히 어긋난다."""
    seen: set[str] = set()
    for s in schedules:
        if s.name in seen:
            raise ValueError(f"스케줄 이름 중복: {s.name!r} (도장이 충돌한다)")
        seen.add(s.name)


def forced_names(schedules: Sequence[Schedule], env=None) -> set[str]:
    """FORCE_ONCE 환경변수가 켜진 스케줄 이름 (순수 — env 주입 가능)."""
    e = os.environ if env is None else env
    return {s.name for s in schedules
            if s.force_env and e.get(s.force_env) == "1"}


async def run_due(
    schedules: Sequence[Schedule], client, now: datetime, *,
    force: set[str] | None = None, path: Path = STATE_PATH, log=logger,
) -> list[str]:
    """차례가 된 스케줄을 모두 실행한다. 실행된 이름 리스트를 돌려준다.

    한 건의 실패가 나머지를 막지 않는다 — 예외를 건별로 흡수한다.
    도장은 **run이 True를 준 뒤에만** 찍는다 (실패한 주기를 건너뛰지 않기 위해).
    """
    force = force or set()
    ran: list[str] = []
    for s in schedules:
        for scope in (s.scopes or (None,)):
            forced = s.name in force
            if not forced and not due(s.name, s.when, now, scope=scope, path=path):
                continue
            tag = f"{s.display}{f'[{scope}]' if scope else ''}"
            try:
                ok = await s.run(client, now, scope)
            except Exception:  # noqa: BLE001 — 한 건 실패가 데몬을 멈추지 않는다
                log.exception("스케줄 실패 (다음 tick 재시도): %s", tag)
                continue
            if not ok:
                log.info("스케줄 보류 — 도장 미기록: %s", tag)
                continue
            mark_ran(s.name, s.when, now, scope=scope, path=path)
            ran.append(s.name)
            log.info("스케줄 실행 완료: %s%s", tag, " (강제)" if forced else "")
    return ran

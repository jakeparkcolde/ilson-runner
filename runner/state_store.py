"""
state_store.py (공용)
---------------------
회사 스코프 상태 저장소 — SPEC-TENANT-001 M3 (2026-08-10).

15개 모듈에 손 복사되던 `read_state`/`_write_state`의 통합판. 실측 분포(2026-08-10):

- 10개: 바이트 단위로 완전히 같은 구현
- 2개(ledger_schedule·roundtable_summary): 몸통은 같고 이름·독스트링만 다름
- 3개(content_retro·system_updates·verified_banner): 들여쓰기·fsync·인자 순서가 다름

미묘하게 다른 3개가 함정이었다 — 특히 verified_banner는 fsync를 하지 않았고
임시 파일 이름이 고정이라 동시 쓰기에 취약했다.

이 모듈이 존재하는 진짜 이유는 중복 제거가 아니라 **백엔드 교체 지점**을 하나로
만드는 데 있다. 지금 백엔드는 JSON 파일 하나뿐이고, M4에서 Supabase 백엔드가
붙는다. 그때 15개 모듈을 다시 열지 않으려고 지금 통로를 모은다.

교체 지점은 `read_path`/`write_path` 두 함수다. M4는 이 두 함수의 몸통에
회사 스코프 라우팅(어떤 key는 DB, 어떤 key는 러너 로컬)을 넣는다.

[HARD] import 부수효과 금지 (agent_common과 같은 규약):
- 이 모듈을 import해도 파일·디렉토리 생성이 일어나지 않는다.
- 디렉토리 생성은 write 시점에만.

[HARD] 코어 규약 (_shared/CLAUDE.md "팔 수 있게 태어나기" 3층 규칙):
- 우리 환경(vault_reader·agents_registry·claude_runner·우리 .env 키)을 import하지
  않는다. 저장 루트는 인자로 주입받고 경로·계정을 하드코딩하지 않는다.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)

DEFAULT_INDENT = 2

# 기존 산출 파일의 들여쓰기를 그대로 보존한다. 2로 바꾸면 파일 전체가 diff로
# 뒤집혀 "무손실 이관"(수용기준 2) 판정이 흐려진다. 미학이 아니라 증명 가능성
# 때문에 남긴다.
#
# 아래 목록은 **코드 추정이 아니라 디스크 실측**이다 (2026-08-10, orchestrator/state
# 40개 파일의 첫 들여쓰기를 측정). 코드만 읽고 "system_updates만 다르다"고 좁게
# 판단했다가 실측에서 15개가 나왔다 — 새 key를 추가할 때도 실측으로 확인할 것.
# None은 compact(개행·들여쓰기 없음)를 뜻한다 — json.dump(indent=None)와 같다.
# roundtable_closed.json은 274KB compact라, indent=2를 붙이면 파일이 통째로
# 부풀고 diff가 뒤집힌다.
INDENT_BY_KEY: Mapping[str, int | None] = {
    "roundtable_live": None,
    "roundtable_closed": None,
    "agent_learning": 1,
    "api_cost_report": 1,
    "duties": 1,
    "dynamic_schedules": 1,
    "logo_lab": 1,
    "modu_feed_reactions": 1,
    "org_layout": 1,
    "persona_profiles": 1,
    "procedures": 1,
    "projects": 1,
    "reject_lessons": 1,
    "runs": 1,
    "status_report": 1,
    "system_updates": 1,
    "youtube_insight": 1,
}


@runtime_checkable
class StateStore(Protocol):
    """상태 저장소 계약. M4에서 SupabaseStore가 같은 계약을 구현한다."""

    def read(self, key: str) -> dict: ...

    def write(self, key: str, data: dict) -> None: ...


def _atomic_write_json(path: Path, data: dict, *, indent: int | None) -> None:
    """임시 파일에 쓰고 fsync한 뒤 원자적으로 교체.

    `agent_common.atomic_write`를 재사용하지 않는 이유: 그쪽은 fsync를 하지 않는다.
    상태 15종 중 12종이 fsync하는 구현을 복사해 쓰고 있었으므로 재사용하면 다수가
    약해진다. 강한 쪽으로 통일한다 (2026-08-10 대표 확정).

    임시 파일 이름에 PID를 넣는 이유: 같은 파일을 두 프로세스가 동시에 쓸 때
    고정 이름(`.foo.json.tmp`)이면 서로의 임시 파일을 덮어쓴다. verified_banner가
    정확히 그 모양이었다.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        # 성공 시 replace로 이미 사라졌다. 실패했을 때의 잔여물만 치운다.
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class JsonFileStore:
    """JSON 파일 백엔드.

    key는 파일 이름의 stem이다 — "marketing_publish" → `{root}/marketing_publish.json`.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        indent: int | None = DEFAULT_INDENT,
        indent_by_key: Mapping[str, int | None] | None = None,
    ) -> None:
        self.root = Path(root)
        self._indent = indent
        self._indent_by_key = dict(
            INDENT_BY_KEY if indent_by_key is None else indent_by_key
        )

    def path_for(self, key: str) -> Path:
        return self.root / f"{key}.json"

    def indent_for(self, key: str) -> int | None:
        """표에 있으면 그 값(None = compact), 없으면 기본값."""
        return self._indent_by_key.get(key, self._indent)

    def read(self, key: str) -> dict:
        """없거나 깨졌으면 빈 dict. 상태 손상이 봇을 죽이지 않는다 (기존 15종 공통).

        실패를 성공으로 삼키는 것과는 다르다 — 경고 로그로 반드시 남긴다.
        """
        path = self.path_for(key)
        if not path.exists():
            return {}
        try:
            with path.open(encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("state 손상/읽기 실패 (%s): %s", path, e)
            return {}
        return data if isinstance(data, dict) else {}

    def write(self, key: str, data: dict) -> None:
        _atomic_write_json(self.path_for(key), data, indent=self.indent_for(key))


class SupabaseStore:
    """회사 스코프 DB 백엔드 (SPEC-RUNNER-001 요구 4).

    `JsonFileStore`와 같은 계약(`read`/`write`)이라 호출부는 어느 쪽인지 모른다.
    담기는 것은 **재설치를 견뎌야 하는 것**뿐이다 — 지금은 실행 도장.

    [HARD] 코어 규약을 지킨다: 접속 정보를 env에서 읽지 않고 **생성자로 주입**받는다.
    `transport`를 주면 네트워크 없이 테스트된다 (ilson_supabase와 같은 규약).

    읽기 실패는 빈 dict가 아니라 **예외**다. 파일 백엔드는 "없으면 빈 dict"가
    맞지만(처음 도는 기계), 여기서는 조회 실패를 "도장이 없다"로 바꾸면 그 순간
    그 주기가 한 번 더 돈다 — 캐치업 정확성이 걸린 자리라 모르는 것을 아는 척하지
    않는다. 행이 진짜 없을 때만 빈 dict다.
    """

    def __init__(self, *, base_url: str, anon_key: str, access_token: str,
                 company_id: str, transport=None, timeout: float = 15.0) -> None:
        if not (base_url and anon_key and access_token and company_id):
            raise ValueError(
                "base_url·anon_key·access_token·company_id가 모두 필요하다")
        self.base_url = base_url.rstrip("/")
        self._anon = anon_key
        self._token = access_token
        self._company = company_id
        self._transport = transport
        self._timeout = timeout

    def _client(self):
        import httpx

        return (httpx.Client(transport=self._transport, timeout=self._timeout)
                if self._transport is not None
                else httpx.Client(timeout=self._timeout))

    def _headers(self, prefer: str = "") -> dict:
        h = {"apikey": self._anon, "Authorization": f"Bearer {self._token}",
             "Content-Type": "application/json"}
        if prefer:
            h["Prefer"] = prefer
        return h

    def read(self, key: str) -> dict:
        with self._client() as c:
            r = c.get(f"{self.base_url}/rest/v1/runner_state",
                      params={"company_id": f"eq.{self._company}",
                              "key": f"eq.{key}", "select": "data"},
                      headers=self._headers())
        if r.status_code != 200:
            raise OSError(f"상태 조회 실패 {r.status_code}: {r.text[:200]}")
        rows = r.json()
        if not rows:
            return {}
        data = rows[0].get("data")
        return data if isinstance(data, dict) else {}

    def write(self, key: str, data: dict) -> None:
        with self._client() as c:
            r = c.post(f"{self.base_url}/rest/v1/runner_state",
                       params={"on_conflict": "company_id,key"},
                       json={"company_id": self._company, "key": key,
                             "data": data},
                       headers=self._headers(
                           "return=minimal,resolution=merge-duplicates"))
        if r.status_code >= 400:
            raise OSError(f"상태 쓰기 실패 {r.status_code}: {r.text[:200]}")


# @MX:ANCHOR: read_path/write_path가 상태 접근의 단일 통로다 (fan_in 15 예정)
# @MX:REASON: M4에서 Supabase 백엔드를 붙일 때 이 두 함수의 몸통만 바꾼다.
#             모듈이 파일을 직접 열기 시작하면 그 교체 지점이 무너진다.
# @MX:SPEC: SPEC-TENANT-001 M3

# 재설치를 견뎌야 하는 key — 여기 있는 것만 DB로 간다 (SPEC-TENANT-001 spec.md §69).
#
# "scheduler"는 실행 도장이다. 잃으면 같은 주기에 한 번 더 돈다.
# 내용 중복방지 목록(recent/used/ingested)은 **일부러 여기 없다** — 잃어도
# 비슷한 소재가 한 번 더 나오는 열화에 그치고, 그건 러너 로컬로 충분하다.
DB_KEYS = frozenset({"scheduler"})

# 켜지 않으면 None이고, 그러면 아래 두 함수는 예전과 **바이트 단위로 같은 일**을
# 한다. 러너가 자기 회사 저장소를 물려줄 때만 켜진다 — 오케스트레이터는 지금처럼
# 파일로 돈다.
_db_store: "StateStore | None" = None


def use_db_store(store: "StateStore | None") -> None:
    """DB 백엔드를 물려준다(러너 부팅 배선용). None이면 파일 전용으로 되돌린다."""
    global _db_store
    _db_store = store


def db_store() -> "StateStore | None":
    """지금 물려진 DB 백엔드 (없으면 None) — 진단·테스트용."""
    return _db_store


def read_path(path: Path | str) -> dict:
    """경로로 읽는다 — 기존 모듈의 `read_state(path)` 위임용.

    key는 파일 stem, 루트는 부모 디렉토리로 푼다. 모듈이 자기 `STATE_PATH`를
    그대로 넘길 수 있어 호출부를 하나도 건드리지 않는다.

    DB 백엔드가 물려 있고 그 key가 `DB_KEYS`면 DB에서 읽는다. 그래서 러너를
    다시 깔아도 도장이 살아남는다.
    """
    p = Path(path)
    if _db_store is not None and p.stem in DB_KEYS:
        return _db_store.read(p.stem)
    return JsonFileStore(p.parent).read(p.stem)


def write_path(path: Path | str, data: dict) -> None:
    """경로로 쓴다 — 기존 모듈의 `_write_state(path, data)` 위임용."""
    p = Path(path)
    if _db_store is not None and p.stem in DB_KEYS:
        _db_store.write(p.stem, data)
        return
    JsonFileStore(p.parent).write(p.stem, data)

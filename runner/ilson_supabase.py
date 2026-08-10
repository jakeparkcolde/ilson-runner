"""
ilson_supabase.py (공용)
------------------------
일손 Supabase 클라이언트 — 비밀번호 로그인 + 토큰 캐시 + PostgREST 호출
(SPEC-TENANT-001 M4b).

이 모듈이 아는 것은 "어떻게 인증하고 어떻게 부르는가"까지다. 결재함·절차서 같은
**업무 개념은 모른다** — 그건 호출측(approval_repo 등)의 몫이다.

[HARD] service_role을 쓰지 않는다. 러너 계정의 JWT로만 부르므로 RLS가 그대로
집행된다. service_role은 1회성 프로비저닝(tenant_bootstrap)에만 쓴다.

[HARD] import 부수효과 금지 — import만으로 네트워크·로그인이 일어나지 않는다.
로그인은 첫 `token()` 호출 시점에.

[HARD] 코어 규약 (_shared/CLAUDE.md 3층 규칙): 우리 환경(vault_reader·
agents_registry 등)을 import하지 않는다. 접속 정보는 생성자로 주입받고,
`from_env()`는 그 위에 얹은 얇은 어댑터다.

supabase-py를 쓰지 않는 이유: 레포 루트의 `supabase/` 디렉터리(CLI 스캐폴드)가
네임스페이스 패키지로 잡혀 레포 루트에서 `import supabase`를 가린다. httpx +
PostgREST 직접 호출은 verified_banner가 확립한 방식이고 새 의존성도 없다.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SEC = 30.0

# 만료 이 시간 전이면 미리 갱신한다. 요청 도중 만료돼 401을 맞는 창을 없앤다.
REFRESH_MARGIN = timedelta(seconds=120)


class IlsonSupabaseError(Exception):
    """인증·요청 실패. 조용히 삼키지 않는다 — 호출측이 판단한다."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def sign_in(*, base_url: str, anon_key: str, email: str, password: str,
            transport: Any = None) -> dict:
    """이메일·비밀번호로 1회 로그인해 세션 정보를 돌려준다.

    `IlsonSupabase`는 **고정 계정**(러너)을 위한 것이라 토큰을 캐시한다.
    이쪽은 웹 로그인처럼 **매번 다른 사람**을 인증하는 자리라 캐시하지 않는다.

    반환: {user_id, email, access_token, refresh_token}
    실패(잘못된 자격증명 포함)는 IlsonSupabaseError.
    """
    import httpx

    if not (base_url and anon_key and email and password):
        raise IlsonSupabaseError("base_url·anon_key·email·password가 모두 필요하다")
    client = (httpx.Client(transport=transport, timeout=HTTP_TIMEOUT_SEC)
              if transport is not None else httpx.Client(timeout=HTTP_TIMEOUT_SEC))
    with client as c:
        r = c.post(f"{base_url.rstrip('/')}/auth/v1/token",
                   params={"grant_type": "password"},
                   json={"email": email, "password": password},
                   headers={"apikey": anon_key,
                            "Content-Type": "application/json"})
    if r.status_code != 200:
        raise IlsonSupabaseError(f"로그인 실패 {r.status_code}: {r.text[:200]}")
    body = r.json()
    token = body.get("access_token")
    if not token:
        raise IlsonSupabaseError(f"응답에 access_token 없음: {str(body)[:200]}")
    user = body.get("user") or {}
    return {
        "user_id": str(user.get("id") or ""),
        "email": str(user.get("email") or email),
        "access_token": token,
        "refresh_token": str(body.get("refresh_token") or ""),
    }


class OfficeClaimError(IlsonSupabaseError):
    """사무소 코드 교환 실패. `reason`으로 기계가, 메시지로 사람이 읽는다."""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


# 서버는 사유를 코드로만 준다 — 사람에게 보일 문장은 이쪽이 정한다.
# 'mismatch'가 한 덩어리인 것은 의도적이다: 모양이 틀렸는지 없는 코드인지
# 구분해 알려주면 그 차이가 곧 탐색의 실마리가 된다.
_CLAIM_MESSAGES = {
    "mismatch": "사무소 코드가 맞지 않아요 — 화면에 보이는 코드를 다시 확인해 주세요",
    "locked": "여러 번 틀려서 잠시 잠겼어요 — 15분쯤 뒤에 다시 시도해 주세요",
}


def claim_office(*, base_url: str, anon_key: str, code: str,
                 transport: Any = None) -> dict:
    """사무소 코드를 러너의 자격증명으로 바꾼다 (SPEC-RUNNER-001 요구 2·3).

    설치 3단계의 마지막 칸이 여기서 끝난다. 사장님이 옮겨 적은 코드 하나로
    "나는 어느 회사의 러너이고, 무슨 계정으로 로그인하는가"가 정해진다.

    **비밀번호는 선을 타지 않는다.** 서버가 돌려주는 것은 이메일·회사·러너 id뿐이고,
    비밀번호는 이 함수가 손에 든 코드에서 만든다(`office_code.derive_password`).
    오가지 않는 비밀은 중간에서 훔칠 수도, 로그에 찍힐 수도 없다.

    로그인 전이라 anon 키로 부른다 — 이 함수가 러너에게 열린 유일한 문이다.
    무차별 대입 방어는 코드의 엔트로피(78비트)와 서버의 빈도 제한이 맡는다.

    반환: {runner_id, company_id, label, email, password}
    실패: OfficeClaimError (코드 문제) / IlsonSupabaseError (연결·응답 문제)
    """
    import httpx

    import office_code as ocmod

    if not (base_url and anon_key):
        raise IlsonSupabaseError("base_url·anon_key가 모두 필요하다")

    # 정규화를 먼저 한다. 모양이 아닌 것은 굳이 서버에 물어보지 않는다 —
    # 사장님의 오타로 빈도 제한을 깎아먹을 이유가 없다.
    normalized = ocmod.normalize(code)

    client = (httpx.Client(transport=transport, timeout=HTTP_TIMEOUT_SEC)
              if transport is not None else httpx.Client(timeout=HTTP_TIMEOUT_SEC))
    with client as c:
        r = c.post(f"{base_url.rstrip('/')}/rest/v1/rpc/claim_office",
                   json={"code": normalized},
                   headers={"apikey": anon_key,
                            "Authorization": f"Bearer {anon_key}",
                            "Content-Type": "application/json"})
    if r.status_code != 200:
        raise IlsonSupabaseError(f"교환 호출 실패 {r.status_code}: {r.text[:200]}")

    body = r.json() if r.content else {}
    if not isinstance(body, dict):
        raise IlsonSupabaseError(f"교환 응답 모양이 아님: {str(body)[:200]}")

    if not body.get("ok"):
        reason = str(body.get("reason") or "mismatch")
        raise OfficeClaimError(
            _CLAIM_MESSAGES.get(reason, "사무소 코드를 확인하지 못했어요"),
            reason=reason)

    email = str(body.get("email") or "")
    if not email:
        # 러너 계정이 지워졌거나 연결이 끊긴 상태. 조용히 넘어가면 다음 단계인
        # 로그인이 이유 없이 실패한다 — 여기서 이유를 붙여 세운다.
        raise IlsonSupabaseError(
            "교환은 됐지만 러너 계정 이메일이 비어 있다 — 사무소를 다시 열어야 한다")

    return {
        "runner_id": str(body.get("runner_id") or ""),
        "company_id": str(body.get("company_id") or ""),
        "label": str(body.get("label") or ""),
        "email": email,
        "password": ocmod.derive_password(normalized),
    }


class IlsonSupabase:
    """러너 계정으로 도는 Supabase 클라이언트 (RLS 적용 경로).

    `now`와 `transport`를 주입할 수 있어 네트워크 없이 테스트된다.
    """

    def __init__(
        self,
        *,
        base_url: str,
        anon_key: str,
        email: str,
        password: str,
        now=_utcnow,
        transport: Any = None,
    ) -> None:
        if not base_url or not anon_key or not email or not password:
            raise IlsonSupabaseError("base_url·anon_key·email·password가 모두 필요하다")
        self.base_url = base_url.rstrip("/")
        self._anon = anon_key
        self._email = email
        self._password = password
        self._now = now
        self._transport = transport
        self._access: str | None = None
        self._refresh: str | None = None
        self._expires_at: datetime | None = None
        # 오케스트레이터는 여러 태스크가 같은 클라이언트를 부른다. 락이 없으면
        # 만료 순간 여러 로그인이 동시에 나가 서로의 토큰을 덮는다.
        self._lock = threading.Lock()

    # ── 어댑터 ────────────────────────────────────────────────
    @classmethod
    def from_env(cls, **kw) -> IlsonSupabase:
        """`.env`의 ILSON_* 값으로 조립한다 (운영자 측 경로).

        접두어가 `ILSON_`인 이유: 같은 기계에 다른 서비스의 `SUPABASE_*`가 있으면
        섞여서 남의 DB에 쓴다. 실제로 그 위험이 있어 갈라 뒀다.

        **계정을 기본값으로 박지 않는다** (`sellable-module.md`: 경로·계정을
        하드코딩하지 않는다). 미설정이면 빈 값이고, 생성자가 즉시 예외로 세운다 —
        남의 기계에서 우리 계정으로 로그인을 시도하는 일이 없어야 한다.

        러너는 이 경로를 쓰지 않는다. 사무소 코드에서 파생한 신원으로 직접
        조립한다 (`runner/agent.py` connect).
        """
        return cls(
            base_url=(os.getenv("ILSON_SUPABASE_URL") or "").strip(),
            anon_key=(os.getenv("ILSON_SUPABASE_ANON_KEY") or "").strip(),
            email=(os.getenv("ILSON_RUNNER_EMAIL") or "").strip(),
            password=(os.getenv("ILSON_RUNNER_PASSWORD") or "").strip(),
            **kw,
        )

    # ── 인증 ──────────────────────────────────────────────────
    def _client(self):
        import httpx

        return (httpx.Client(transport=self._transport, timeout=HTTP_TIMEOUT_SEC)
                if self._transport is not None
                else httpx.Client(timeout=HTTP_TIMEOUT_SEC))

    def _store_session(self, body: dict) -> None:
        access = body.get("access_token")
        if not access:
            raise IlsonSupabaseError(f"응답에 access_token 없음: {str(body)[:200]}")
        self._access = access
        self._refresh = body.get("refresh_token")
        # expires_in이 없으면 보수적으로 짧게 잡는다 — 길게 잡아 만료를 놓치는
        # 것보다 한 번 더 갱신하는 편이 안전하다.
        self._expires_at = self._now() + timedelta(
            seconds=int(body.get("expires_in") or 600))

    def _grant(self, kind: str, payload: dict) -> None:
        with self._client() as c:
            r = c.post(f"{self.base_url}/auth/v1/token",
                       params={"grant_type": kind}, json=payload,
                       headers={"apikey": self._anon,
                                "Content-Type": "application/json"})
        if r.status_code != 200:
            raise IlsonSupabaseError(
                f"{kind} 실패 {r.status_code}: {r.text[:200]}")
        self._store_session(r.json())

    def login(self) -> None:
        """비밀번호 로그인 (강제). 보통은 `token()`이 알아서 부른다."""
        self._grant("password", {"email": self._email, "password": self._password})

    def token(self) -> str:
        """유효한 access token. 없거나 만료 임박이면 갱신·재로그인한다."""
        with self._lock:
            fresh = (self._access and self._expires_at
                     and self._now() + REFRESH_MARGIN < self._expires_at)
            if fresh:
                return self._access  # type: ignore[return-value]
            if self._refresh:
                try:
                    self._grant("refresh_token", {"refresh_token": self._refresh})
                    return self._access  # type: ignore[return-value]
                except IlsonSupabaseError:
                    # 갱신 토큰이 죽었으면 비밀번호로 다시 붙는다 — 여기서
                    # 포기하면 러너가 조용히 멈춘다.
                    logger.warning("토큰 갱신 실패 — 비밀번호 재로그인")
            self.login()
            return self._access  # type: ignore[return-value]

    # ── PostgREST ────────────────────────────────────────────
    def request(self, method: str, path: str, *, prefer: str = "", **kw):
        """PostgREST 호출. 4xx/5xx는 예외로 올린다 (실패를 성공으로 삼키지 않는다).

        path는 테이블 이름부터 준다 — 예: `"approval"`.
        """
        headers = {"apikey": self._anon,
                   "Authorization": f"Bearer {self.token()}",
                   "Content-Type": "application/json"}
        if prefer:
            headers["Prefer"] = prefer
        with self._client() as c:
            r = c.request(method, f"{self.base_url}/rest/v1/{path.lstrip('/')}",
                          headers=headers, **kw)
        if r.status_code >= 400:
            raise IlsonSupabaseError(
                f"{method} {path} 실패 {r.status_code}: {r.text[:300]}")
        return r

    def select(self, table: str, **params) -> list[dict]:
        r = self.request("GET", table, params=params)
        body = r.json()
        return body if isinstance(body, list) else []

    def insert(self, table: str, rows: dict | list[dict], *,
               upsert_on: str = "") -> list[dict]:
        """행 삽입. `upsert_on`에 unique 제약 컬럼을 주면 중복은 갱신한다."""
        prefer = "return=representation"
        params = {}
        if upsert_on:
            prefer += ",resolution=merge-duplicates"
            params["on_conflict"] = upsert_on
        r = self.request("POST", table, json=rows, prefer=prefer, params=params)
        body = r.json() if r.content else []
        return body if isinstance(body, list) else [body]

    def update(self, table: str, patch: dict, **filters) -> list[dict]:
        r = self.request("PATCH", table, json=patch, params=filters,
                         prefer="return=representation")
        body = r.json() if r.content else []
        return body if isinstance(body, list) else [body]

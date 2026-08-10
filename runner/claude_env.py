"""
claude_env.py
-------------
`claude -p` subprocess에 장기 인증 토큰을 주입하는 공용 헬퍼.

배경 (2026-07 장애, _shared/CLAUDE.md A-4의 근본 원인):
- claude.ai OAuth 세션 토큰(~/.claude/.credentials.json)은 수명 8시간.
- 대화형 세션은 시작 시 자동 갱신하지만, **헤드리스(`claude -p`)는 만료 시
  갱신하지 않고 rc=1 "Not logged in"으로 즉사**한다.
- 결과: 낮에 대화형 사용 → 저녁 8시간 경과 → 밤 자동 실행(KC 23:00 등) 전멸.

해결:
- `claude setup-token`으로 발급한 **장기 토큰**을 `_shared/tools/.env`의
  `CLAUDE_CODE_OAUTH_TOKEN`에 1곳 보관.
- 모든 claude -p subprocess는 이 헬퍼로 env를 받아 실행 → 세션 토큰 만료와 무관.
- 토큰 미설정 시 os.environ 그대로 반환 (기존 동작과 동일 — 안전한 no-op).

표준 라이브러리만 사용 (감시자·runner 공용 — Watchdog 독립 원칙 2-8).
"""

from __future__ import annotations

import os
from pathlib import Path

TOKEN_KEY = "CLAUDE_CODE_OAUTH_TOKEN"
SHARED_ENV_PATH = Path(__file__).resolve().parent / ".env"


def read_long_lived_token(env_path: Path = SHARED_ENV_PATH) -> str | None:
    """_shared/tools/.env에서 CLAUDE_CODE_OAUTH_TOKEN 값을 파싱한다.

    dotenv 없이 KEY=VALUE 한 줄만 처리 (claude_auth_check._read_webhook_url과 동일 규약).
    없거나 빈 값이면 None.
    """
    if not env_path.exists():
        return None
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(f"{TOKEN_KEY}="):
                val = line.split("=", 1)[1].strip()
                if (val.startswith('"') and val.endswith('"')) or \
                   (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                return val or None
    except OSError:
        return None
    return None


def claude_subprocess_env(env_path: Path = SHARED_ENV_PATH) -> dict[str, str]:
    """claude -p subprocess.run(env=...)용 환경 dict.

    os.environ 복사본에 장기 토큰을 주입한다.
    - 프로세스 env에 이미 TOKEN_KEY가 있으면 존중 (setdefault).
    - shared .env에도 없으면 그대로 반환 → 기존 credentials.json 경로로 동작.
    """
    env = dict(os.environ)
    if TOKEN_KEY not in env:
        token = read_long_lived_token(env_path)
        if token:
            env[TOKEN_KEY] = token
    return env


def long_lived_token_configured(env_path: Path = SHARED_ENV_PATH) -> bool:
    """장기 토큰이 설정돼 있는가 (auth-check 리포트용)."""
    return bool(os.environ.get(TOKEN_KEY) or read_long_lived_token(env_path))


# ─────────────────────────────────────────
# 실패 분류 (2026-07-09 추가)
# 같은 rc=1이라도 원인별로 조치가 다르다:
#   auth      → 토큰 재발급 필요 (재시도 무의미)
#   limit     → 사용량 한도, 시간이 지나면 자동 회복 (재시도 무의미, 패닉 불필요)
#   transient → API 일시 장애/네트워크 (재시도 가치 있음)
# 실제 사례: 2026-07-07 23:00 KC 실패(stdout 55자, 5.5s)를 인증 만료로 오진 →
# "setup-token 재발급" 잘못된 경보. 시그니처가 다르면 다른 병이다.
# ─────────────────────────────────────────
_AUTH_PATTERNS = ("not logged in", "please run /login", "authentication",
                  "invalid api key", "invalid bearer", "401")
_LIMIT_PATTERNS = ("usage limit", "rate limit", "limit reached", "429",
                   "5-hour", "session limit", "weekly limit", "out of extra usage")
_TRANSIENT_PATTERNS = ("overloaded", "internal server error", "500", "529", "503",
                       "network", "econnreset", "fetch failed", "connection refused",
                       "timeout", "api error")


def classify_claude_failure(stdout: str, stderr: str = "") -> str:
    """claude -p 실패(rc≠0) 출력에서 원인 카테고리를 추정한다.

    Returns:
        "auth" | "limit" | "transient" | "unknown"
    주의: claude CLI는 에러를 주로 **stdout**에 출력한다 (stderr 아님).
    """
    text = f"{stdout}\n{stderr}".lower()
    if any(p in text for p in _AUTH_PATTERNS):
        return "auth"
    if any(p in text for p in _LIMIT_PATTERNS):
        return "limit"
    if any(p in text for p in _TRANSIENT_PATTERNS):
        return "transient"
    return "unknown"

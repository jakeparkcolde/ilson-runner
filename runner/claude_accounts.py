"""
claude_accounts.py
------------------
`claude -p` 호출을 **여러 Claude 계정에 걸쳐 자동 전환**한다.

배경:
- 사람이 쓰는 대화 세션과 자동 실행이 **같은 주간 한도**를 나눠 쓰면, 낮에 대화를
  많이 한 날 밤 자동 실행이 통째로 한도에 막힌다 (`You've hit your weekly limit`).
  실제로 겪은 뒤 계정을 나눴다.
- 계정이 하나뿐인 환경(고객 러너의 기본)에서도 그대로 돈다 — 회전할 대상이
  없으면 그 하나로 도는 폴백 경로가 있다.

**전환 방식 — 토큰 교체만**. `CLAUDE_CODE_OAUTH_TOKEN`을 바꿔 주면 그 계정으로
호출된다. HOME이나 credentials는 건드리지 않는다.

실측 근거 (2026-07-28, 현재 HOME + 계정1 credentials 그대로 둔 채):
- 계정2 토큰만 주입 → 정상 응답, 에러 없음
- `--model opus` 명시 → `claude-opus-5` 응답 (계정별 품질 차이 없음)

한때 계정별 HOME 격리를 검토했으나 **불필요**했다. 오히려 전역 설정(`model`
기본값)이 갈려 같은 작업이 계정에 따라 다른 모델로 도는 부작용이 생겼다.
게다가 우리 호출은 전부 모델을 명시하므로(비용 로그 확인: default 0건) 설정을
나눌 이유 자체가 없다. 단순한 쪽이 맞다.

표준 라이브러리만 사용 (감시자·runner 공용 — Watchdog 독립 원칙 2-8).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from claude_env import SHARED_ENV_PATH, read_long_lived_token

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
STATE_PATH = Path(__file__).resolve().parent.parent / "state" / "claude_accounts.json"

# 계정 슬롯. 1번은 기존 키를 그대로 써서 하위호환을 지킨다 — 이 파일을 도입해도
# .env를 안 고치면 지금과 똑같이 계정 1개로 동작한다.
PRIMARY_TOKEN_KEY = "CLAUDE_CODE_OAUTH_TOKEN"
SECONDARY_TOKEN_KEY = "CLAUDE_CODE_OAUTH_TOKEN_2"

# 한도 리셋 시각을 못 읽었을 때 얼마 뒤에 다시 시도할지. 실제 주간 한도는 며칠 뒤
# 풀리지만, 짧게 잡아도 손해는 "한 번 더 찔러본다"뿐이다 — 길게 잡으면 이미 풀린
# 계정을 몇 시간씩 놀린다.
DEFAULT_COOLDOWN_HOURS = 1

# "resets Jul 29 at 7pm (Asia/Seoul)" / "resets at 3am" 형태를 읽는다.
_RESET_RE = re.compile(
    r"resets?\s+(?:(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+)?at\s+"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>am|pm)?",
    re.IGNORECASE,
)
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


@dataclass(frozen=True)
class Account:
    """계정 하나 = 이름 + 토큰. 그게 전부다."""

    name: str
    token: str


# ── 계정 목록 ───────────────────────────────────────────────
def _read_key(key: str, env_path: Path) -> str | None:
    """.env에서 KEY=VALUE 한 줄을 읽는다 (claude_env와 같은 규약)."""
    if key == PRIMARY_TOKEN_KEY:
        return read_long_lived_token(env_path)
    if not env_path.exists():
        return None
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or not line.startswith(f"{key}="):
                continue
            val = line.split("=", 1)[1].strip()
            if (val.startswith('"') and val.endswith('"')) or \
               (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            return val or None
    except OSError:
        return None
    return None


def load_accounts(env_path: Path | None = None) -> list[Account]:
    """설정된 계정을 우선순위 순으로 반환 (순수하지 않음 — .env·환경변수 읽음).

    **우선순위: 2번(자동 실행 전용) → 1번(사람과 겸용)**.
    1번은 사람이 대화에 쓰는 계정과 주간 한도를 나눈다. 자동 실행이 1번부터
    쓰면 대화가 많은 날 서로 한도를 뺏는다 — 실제로 그렇게 주간 한도가 소진돼
    밤 실행이 막혔다. 그래서 2번을 먼저 쓰고, 2번이 한도일 때만 1번으로 폴백한다.

    계정이 하나뿐이면 그 하나만 돌려준다 — 고객 러너의 기본 상태다.

    2번 계정이 없으면 1개짜리 목록이 나오고, 그러면 전환은 아무 일도 하지 않는다.

    기본 경로는 **호출 시점에** 해결한다 — 기본 인자로 두면 모듈 로드 시점에
    고정돼서 테스트가 경로를 바꿔도 따라오지 않는다 (실제로 밟은 함정).
    """
    env_path = Path(env_path or SHARED_ENV_PATH)
    accounts: list[Account] = []
    secondary = _read_key(SECONDARY_TOKEN_KEY, env_path)
    if secondary:
        accounts.append(Account(name="acct2", token=secondary))
    primary = os.environ.get(PRIMARY_TOKEN_KEY) or _read_key(PRIMARY_TOKEN_KEY, env_path)
    if primary:
        accounts.append(Account(name="acct1", token=primary))
    return accounts


# ── 한도 상태 ───────────────────────────────────────────────
def read_state(path: Path | None = None) -> dict:
    path = Path(path or STATE_PATH)
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("계정 상태 읽기 실패 (%s): %s — 전체 가용으로 간주", path, e)
        return {}


def _write_state(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def parse_reset_at(text: str, *, now: datetime) -> datetime | None:
    """한도 메시지에서 리셋 시각을 읽는다 (순수).

    예: "You've hit your weekly limit · resets Jul 29 at 7pm (Asia/Seoul)"
    읽지 못하면 None — 호출한 쪽이 기본 쿨다운을 쓴다.
    """
    m = _RESET_RE.search(text or "")
    if not m:
        return None
    hour = int(m.group("hour"))
    ampm = (m.group("ampm") or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour > 23:
        return None
    minute = int(m.group("min") or 0)

    mon, day = m.group("mon"), m.group("day")
    if mon and day:
        month = _MONTHS.get(mon.lower())
        if month is None:
            return None
        year = now.year
        try:
            at = now.replace(year=year, month=month, day=int(day),
                             hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:      # 2/30 같은 날짜
            return None
        # 연말에 "Jan 3"를 만나면 내년이다.
        if at < now - timedelta(days=180):
            at = at.replace(year=year + 1)
        return at

    # 날짜가 없으면 오늘 그 시각, 이미 지났으면 내일.
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


def mark_limited(
    name: str, *, now: datetime, reset_at: datetime | None = None,
    path: Path | None = None,
) -> datetime:
    """계정이 한도에 걸렸다고 기록한다. 반환값은 다시 쓸 수 있는 시각."""
    until = reset_at or (now + timedelta(hours=DEFAULT_COOLDOWN_HOURS))
    path = Path(path or STATE_PATH)
    state = read_state(path)
    accounts = state.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
    # 기존 기록에 병합한다 — 통째로 덮어쓰면 무효(invalid) 플래그가 지워져,
    # 죽은 토큰이 한도 기록 하나로 되살아난다 (테스트가 잡아낸 실제 버그).
    rec = accounts.get(name) if isinstance(accounts.get(name), dict) else {}
    rec.update({"limited_until": until.isoformat(), "marked_at": now.isoformat()})
    accounts[name] = rec
    state["accounts"] = accounts
    state["updated_at"] = now.isoformat()
    _write_state(path, state)
    logger.warning("계정 %s 한도 — %s까지 건너뛴다", name, until.strftime("%m-%d %H:%M"))
    return until


def clear_limit(name: str, *, path: Path | None = None) -> None:
    """계정이 다시 성공했을 때 **한도** 기록만 지운다.

    무효(invalid) 기록은 여기서 지우지 않는다 — 무효 토큰의 "성공"은 조용한
    폴백일 수 있어서, 성공을 무효 해제의 근거로 삼으면 안 된다. 무효 해제는
    verify_token 통과나 새 토큰 등록으로만 (clear_invalid).
    """
    path = Path(path or STATE_PATH)
    state = read_state(path)
    accounts = state.get("accounts")
    if not isinstance(accounts, dict) or name not in accounts:
        return
    rec = accounts.get(name)
    if isinstance(rec, dict) and rec.get("invalid"):
        rec.pop("limited_until", None)
        rec.pop("marked_at", None)
        accounts[name] = rec
    else:
        accounts.pop(name, None)
    state["accounts"] = accounts
    _write_state(path, state)


def is_available(name: str, *, now: datetime, path: Path | None = None) -> bool:
    """지금 이 계정을 써도 되는가.

    한도는 시각이 지나면 자동으로 풀리지만, 무효(invalid)는 시간이 해결해 주지
    않는다 — 토큰 재발급 전까지 계속 제외한다.
    """
    rec = (read_state(path).get("accounts") or {}).get(name)
    if not isinstance(rec, dict):
        return True
    if rec.get("invalid"):
        return False
    try:
        until = datetime.fromisoformat(str(rec.get("limited_until")))
    except (TypeError, ValueError):
        return True                     # 못 읽으면 막지 않는다
    return now >= until


def usable_accounts(
    accounts: list[Account], *, now: datetime, path: Path | None = None
) -> list[Account]:
    """쓸 수 있는 계정을 우선순위 순으로.

    전부 한도면 **한도 계정들은 다시** 돌려준다 — 그래야 호출한 쪽이 "한 번
    찔러보고 진짜 실패"할 수 있다. 한도 기록은 파싱이 틀렸을 수 있어서, 스스로
    못 빠져나오는 상태를 만들지 않기 위해서다.

    단 **무효(invalid) 판정 계정은 마지막 시도에서도 제외**한다 — 무효 토큰은
    찔러봐도 조용한 폴백 때문에 "성공"이 나와 확인이 안 되고, 그 성공은 남의
    계정(1번) 한도를 태운 것이다. 무효는 verify_token 재검증으로만 풀린다.
    """
    state = read_state(path).get("accounts") or {}

    def _invalid(name: str) -> bool:
        rec = state.get(name)
        return isinstance(rec, dict) and bool(rec.get("invalid"))

    free = [a for a in accounts if is_available(a.name, now=now, path=path)]
    return free or [a for a in accounts if not _invalid(a.name)]


# ── 실행 환경 ───────────────────────────────────────────────
def env_for(
    account: Account, *, base: dict[str, str] | None = None
) -> dict[str, str]:
    """이 계정으로 `claude -p`를 돌릴 환경 dict — 토큰만 갈아 끼운다.

    ⚠️ **조용한 폴백 주의** (실측 2026-07-28): 이 env로 호출할 때 토큰이 무효면
    claude CLI는 에러를 내는 게 아니라 `~/.claude/.credentials.json`(대화형 세션
    계정)으로 **조용히 폴백해 성공**한다. 즉 호출 성공이 "이 토큰이 유효하다"의
    증거가 되지 못한다. 토큰 유효성은 반드시 `verify_token()`으로 확인할 것.
    """
    env = dict(base if base is not None else os.environ)
    env[PRIMARY_TOKEN_KEY] = account.token
    return env


# ── 토큰 순수 검증 (폴백 차단) ──────────────────────────────
def verify_token(
    token: str, *, timeout_sec: int = 90, run=None
) -> tuple[str, str]:
    """토큰의 **순수 효력**을 확인한다. 반환: (판정, 메시지).

    판정: "valid" | "limit" | "invalid" | "error"

    **왜 빈 임시 HOME인가**: 평소 환경에서는 무효 토큰이 credentials.json으로
    조용히 폴백해 성공한다 — 검증이 성립하지 않는다. credentials가 없는 빈 HOME
    에서는 폴백할 곳이 없어 토큰이 유일한 인증원이 되고, 무효면 401이 그대로
    드러난다 (실측: 무효 토큰 → 평소 HOME 성공 / 빈 HOME 401).

    이것은 **점검 전용** 경로다. 운영 호출(env_for)은 토큰 교체만 하는 단순
    구조를 유지하고, 격리는 검증할 때만 임시로 쓴다.

    호출 1회를 소모하므로(성공 시 해당 계정 한도에서), 가장 싼 모델로 보낸다.
    """
    import shutil
    import subprocess
    import tempfile

    from claude_env import classify_claude_failure  # noqa: PLC0415 — 순환 없음, 지연 로드

    if not token:
        return "invalid", "빈 토큰"

    tmp_home = tempfile.mkdtemp(prefix="claude-verify-")
    env = dict(os.environ)
    env["HOME"] = tmp_home                 # credentials 없는 곳 → 폴백 불가
    env.pop("ANTHROPIC_API_KEY", None)     # API 키 폴백도 차단 — 토큰만 남긴다
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env[PRIMARY_TOKEN_KEY] = token
    runner = run or subprocess.run
    try:
        proc = runner(
            ["claude", "-p", "1", "--model", "claude-haiku-4-5",
             "--output-format", "json"],
            capture_output=True, text=True, timeout=timeout_sec,
            env=env, stdin=subprocess.DEVNULL, check=False)
    except FileNotFoundError:
        return "error", "claude CLI 없음 (PATH 확인)"
    except subprocess.TimeoutExpired:
        return "error", f"타임아웃 ({timeout_sec}s)"
    finally:
        shutil.rmtree(tmp_home, ignore_errors=True)

    stdout = (proc.stdout or "").strip()
    try:
        msg = str(json.loads(stdout).get("result") or "").strip()
    except (ValueError, TypeError):
        msg = stdout or (proc.stderr or "").strip()

    if proc.returncode == 0:
        return "valid", msg[:100]
    kind = classify_claude_failure(msg, proc.stderr or "")
    if kind == "limit":
        return "limit", msg[:150]
    if kind == "auth" or "401" in msg:
        return "invalid", msg[:150]
    return "error", msg[:150]


# ── 무효 토큰 기록 ──────────────────────────────────────────
def mark_invalid(name: str, *, now: datetime, path: Path | None = None) -> None:
    """토큰이 무효로 **검증된** 계정을 기록한다 (verify_token 결과로만 호출).

    무효 계정을 계속 쓰면 조용한 폴백 때문에 1번 계정 한도를 몰래 태우면서
    기록엔 이 계정이 처리한 것으로 남는다 — 그래서 명시적으로 빼 둔다.
    한도와 달리 시간이 지나도 안 풀린다. 해제는 clear_invalid()로만
    (새 토큰 등록 또는 재검증 통과 시).
    """
    path = Path(path or STATE_PATH)
    state = read_state(path)
    accounts = state.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
    rec = accounts.get(name) if isinstance(accounts.get(name), dict) else {}
    rec["invalid"] = True
    rec["invalid_marked_at"] = now.isoformat()
    accounts[name] = rec
    state["accounts"] = accounts
    state["updated_at"] = now.isoformat()
    _write_state(path, state)
    logger.error("계정 %s 토큰 무효 판정 — 재발급 전까지 제외 "
                 "(python3 _shared/tools/add_claude_account.py)", name)


def clear_invalid(name: str, *, path: Path | None = None) -> None:
    """무효 기록을 해제한다 (새 토큰 등록 또는 verify_token 통과 시)."""
    path = Path(path or STATE_PATH)
    state = read_state(path)
    accounts = state.get("accounts")
    if not isinstance(accounts, dict):
        return
    rec = accounts.get(name)
    if not isinstance(rec, dict) or "invalid" not in rec:
        return
    rec.pop("invalid", None)
    rec.pop("invalid_marked_at", None)
    if not rec:
        accounts.pop(name, None)
    else:
        accounts[name] = rec
    state["accounts"] = accounts
    _write_state(path, state)

"""
token_vault.py (공용)
---------------------
고객 SNS 토큰의 **러너 로컬 금고** (SPEC-PUBLISH-001 요구 4·7).

요구 7이 P-CRED 2문장을 "클라우드 금고가 아니라 **러너 로컬 금고**"로 확정
해석했다. 토큰은 고객 기기를 떠나지 않는다 — 우리 서버는 남의 SNS 토큰을
보관하지도, 그걸로 대행 발행하지도 않는다.

── 왜 암호화하지 않는가 (2026-08-11 확정) ───────────────────
클라우드 금고에서 암호화가 의미 있던 이유는 **집중**이었다. DB 하나에 여러 회사
토큰이 모이고 마스터 키는 DB 밖에 있어서, DB가 새도 토큰은 안 읽혔다. 둘이
분리돼 있어서 값어치가 있었다.

러너 로컬에는 그 분리가 없다. 러너 하나 = 회사 하나 = 자기 토큰만이고, 암호문과
열쇠가 같은 디스크에 놓인다. 옆에 열쇠를 둔 자물쇠는 잠금이 아니라 **잠긴 것처럼
보이는 것**이다. 대신 복잡도가 늘어난 만큼 키 사고가 날 자리가 생긴다 —
2026-08-09에 토큰 암호화 키 불일치로 6계정 중 5개가 재연결 불능이 됐다.

그래서 이 시스템이 이미 모든 비밀을 두는 방식을 그대로 쓴다: **평문 + 0600**.
`~/.claude/.credentials.json`도, `_shared/tools/.env`도, 러너의 `office.json`도
전부 이 방식이다. 방어선은 파일 권한이고, 그 사실을 숨기지 않는다.

키가 없으므로 "마스터 키 교체가 고객 재연결을 요구하지 않아야 한다"(요구 4)는
자동으로 만족된다 — 교체할 키가 없다.

OS 키체인은 진짜 분리가 되지만 헤드리스 VPS에서 자동 시작 프로세스가 잠긴
키체인을 못 연다. 맥과 VPS의 동작이 갈리고, 그건 스펙 §8이 금지한 "두 경로"다.

── 이 모듈이 하지 않는 것 ───────────────────────────────────
발행하지 않는다. 토큰을 **읽고 쓰기만** 한다 — 발행은 `meta_publish`가, 언제
발행할지는 결재함이 정한다. 금고가 발행 함수를 import하지 않는 것이
"금고는 창구가 아니다"의 구조적 표현이다.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 만료 이 기간 안에 들면 갱신할 때가 된 것으로 본다 (tide.pub과 같은 7일).
REFRESH_WINDOW = timedelta(days=7)

PLATFORMS = ("instagram", "threads", "facebook")

# 상태 — 없는 것과 만료된 것과 못 읽은 것을 뭉개지 않는다.
MISSING = "missing"      # 연결한 적이 없다
OK = "ok"
STALE = "stale"          # 곧 만료 — 갱신할 때
EXPIRED = "expired"      # 이미 만료 — 재연결 필요
UNREADABLE = "unreadable"  # 파일이 깨졌다 — 조용히 "없음"으로 바꾸지 않는다

_LABEL = {
    MISSING: "아직 연결하지 않았어요",
    OK: "연결돼 있어요",
    STALE: "곧 만료돼요 — 갱신이 필요해요",
    EXPIRED: "만료됐어요 — 다시 연결해 주세요",
    UNREADABLE: "저장된 연결 정보를 읽을 수 없어요",
}


class VaultError(RuntimeError):
    """금고를 쓸 수 없다. 조용히 빈 금고로 바꾸지 않는다."""


def default_path() -> Path:
    """금고 파일 위치. 러너 홈 아래 — `office.json`과 같은 자리다."""
    home = os.getenv("ILSON_RUNNER_HOME") or str(Path.home() / ".ilson")
    return Path(home) / "tokens.json"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Any) -> datetime | None:
    """저장된 만료 시각을 UTC로. 못 읽으면 None (모르는 것을 아는 척하지 않는다)."""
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


def read_all(path: Path | None = None) -> dict:
    """금고 전체. 파일이 없으면 빈 금고, **깨졌으면 예외.**

    부재와 손상을 가르는 이유: 없는 것은 정상 상태(아직 연결 안 함)이고, 깨진
    것은 사고다. 둘을 같이 "빈 금고"로 돌려주면 손상이 조용히 "연결 안 됨"으로
    보여서, 사장님이 이미 한 연결을 다시 하게 된다.
    """
    p = Path(path or default_path())
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise VaultError(f"금고를 읽을 수 없다 ({p}): {e}") from e
    if not isinstance(data, dict):
        raise VaultError(f"금고 모양이 아니다 ({p})")
    return data


def save(platform: str, record: dict, *, path: Path | None = None) -> None:
    """한 플랫폼의 연결 정보를 저장한다 (0600).

    권한 설정에 실패하면 **저장을 되돌린다.** 남의 토큰을 아무나 읽을 수 있는
    파일로 남기느니 저장이 안 된 편이 낫다 — 실패는 시끄러워야 한다.
    """
    if platform not in PLATFORMS:
        raise VaultError(f"모르는 플랫폼: {platform!r} (아는 것: {PLATFORMS})")
    if not isinstance(record, dict) or not record.get("access_token"):
        raise VaultError(f"{platform}: access_token이 없다")

    p = Path(path or default_path())
    data = read_all(p)
    data[platform] = dict(record)

    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.tmp.{os.getpid()}"
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.chmod(0o600)          # 옮기기 **전에** 잠근다 — 잠깐이라도 열려 있지 않게
        os.replace(tmp, p)
    except OSError as e:
        raise VaultError(f"금고에 쓸 수 없다 ({p}): {e}") from e
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def status(platform: str, *, path: Path | None = None,
           now: datetime | None = None) -> dict:
    """이 플랫폼 연결이 어떤 상태인가. 화면과 러너가 같은 판정을 쓴다.

    반환: {state, label, expires_at}
    `heartbeat.judge`와 같은 규율 — 없음·곧만료·만료를 뭉개지 않는다.
    """
    now = now or _utcnow()
    try:
        rec = read_all(path).get(platform)
    except VaultError:
        return {"state": UNREADABLE, "label": _LABEL[UNREADABLE],
                "expires_at": None}
    if not isinstance(rec, dict) or not rec.get("access_token"):
        return {"state": MISSING, "label": _LABEL[MISSING], "expires_at": None}

    exp = _as_utc(rec.get("expires_at"))
    if exp is None:
        # 만료 시각을 모른다 — 장기 토큰이거나 저장이 불완전하다. 살아있다고
        # 보되 만료를 아는 척하지 않는다.
        return {"state": OK, "label": _LABEL[OK], "expires_at": None}
    if exp <= now:
        state = EXPIRED
    elif exp - now <= REFRESH_WINDOW:
        state = STALE
    else:
        state = OK
    return {"state": state, "label": _LABEL[state], "expires_at": exp.isoformat()}


def token(platform: str, *, path: Path | None = None,
          now: datetime | None = None) -> str:
    """발행에 쓸 토큰. 없거나 만료면 **예외** — 빈 문자열을 돌려주지 않는다.

    빈 문자열을 돌려주면 호출부가 그걸 들고 발행을 시도해 플랫폼이 거부하고,
    로그에는 "발행 실패"만 남는다. 진짜 원인(연결 안 됨/만료)이 묻힌다.
    """
    st = status(platform, path=path, now=now)
    if st["state"] in (MISSING, EXPIRED, UNREADABLE):
        raise VaultError(f"{platform}: {st['label']}")
    rec = read_all(path)[platform]
    return str(rec["access_token"])


def account_id(platform: str, *, path: Path | None = None) -> str:
    """그 플랫폼에서의 우리 계정 id (발행 대상). 없으면 예외."""
    rec = read_all(path).get(platform) or {}
    got = str(rec.get("user_id") or "")
    if not got:
        raise VaultError(f"{platform}: 계정 id가 없다 — 다시 연결해 주세요")
    return got


def forget(platform: str, *, path: Path | None = None) -> bool:
    """연결을 지운다 (해지·재연결 전). 없던 것이면 False."""
    p = Path(path or default_path())
    data = read_all(p)
    if platform not in data:
        return False
    del data[platform]
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    p.chmod(0o600)
    return True

"""
office_code.py
--------------
사무소 코드 — 러너를 회사에 묶는 열쇠 (SPEC-RUNNER-001 요구사항 2·3).

설치 3단계의 마지막 칸이다: `curl 한 줄` → Claude 로그인 → **사무소 코드 입력**.
사장님이 화면에서 받은 코드를 러너에 옮겨 적으면, 그 러너가 어느 회사 것인지 정해진다.

**원문은 저장하지 않는다.** DB(`public.runner.office_code_hash`)에는 해시만 남는다.
분실하면 재발급이지 복구가 아니다 — 세션 id를 해시로만 보관하는 `web_session.py`와
같은 규율이고, 그 이유도 같다. 우리 DB가 새더라도 남의 사무소를 열 수는 없어야 한다.

**사람이 옮겨 적는 코드다.** 그래서 두 가지를 지킨다.
  1) 헷갈리는 글자를 뺀다 — 0/O, 1/I/L, U(V와 혼동). 손으로 옮기다 틀리는 자리다.
  2) 입력을 관대하게 받는다 — 소문자로 쳤든 하이픈을 뺐든 같은 코드로 본다.
     관대함은 입력에만 적용하고, 판정은 정확하게 한다.

**무차별 대입을 견뎌야 한다.** 교환 경로(러너가 코드를 제시해 회사를 알아내는 RPC)는
로그인 없이 열려야 하므로, 코드 자체의 엔트로피가 방어선이다. 30글자 알파벳 16자리
= 30^16 ≈ 4.3e23 (약 78비트). 초당 100만 번을 대입해도 우주 나이보다 오래 걸린다.

**코드는 러너 계정의 비밀번호이기도 하다** (`derive_password`, 2026-08-10 확정).
교환 RPC는 비밀을 실어 보내지 않는다 — 이메일·회사·러너 id만 돌려주고, 러너는 이미
손에 든 코드에서 비밀번호를 스스로 만든다. 비밀이 선을 타지 않으면 새지도 않는다.
저장 해시와 파생 비밀번호는 접두어로 갈라둔다(도메인 분리): 한쪽을 알아도 다른 쪽을
계산할 수 없고, 둘 다 코드를 되돌려주지 않는다. DB가 통째로 새도 남의 사무소는 안 열린다.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets

# 0/O, 1/I/L, U 를 뺀 30글자 — 손으로 옮겨 적다 틀리는 자리를 없앤다.
ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
LENGTH = 16          # 알파벳 30글자 × 16자리 ≈ 78비트
GROUP = 4            # 4글자씩 끊어 보여준다
PREFIX = "ILSON"

# 파생 비밀번호의 도메인 구분자. 저장 해시(`hash_code`)는 접두어 없이 해시하므로
# 두 값은 같은 코드에서 나와도 서로 무관하다 — 한쪽이 새도 다른 쪽이 나오지 않는다.
# 버전을 박아둔 이유: 파생 규칙을 바꿔야 할 날이 오면 v2로 올리고 두 규칙을 한동안
# 같이 받아야 한다. 접두어가 없으면 "언제 바뀌었는지"를 표시할 자리가 없다.
PW_DOMAIN = "ilson-runner-pw-v1:"

_STRIP = re.compile(r"[^0-9A-Za-z]")


class OfficeCodeError(ValueError):
    """코드 모양이 아니다 — 조용히 통과시키지 않는다."""


def generate() -> str:
    """새 사무소 코드 (사람이 볼 형태). 예: ILSON-4K7M-92XQ-HR3T-8NPW

    `secrets`를 쓴다 — `random`은 예측 가능해서 열쇠에 쓰면 안 된다.
    """
    body = "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))
    groups = [body[i:i + GROUP] for i in range(0, LENGTH, GROUP)]
    return "-".join([PREFIX, *groups])


def normalize(raw: str) -> str:
    """사람이 친 것을 정규형으로. 소문자·하이픈·공백·접두어를 흡수한다.

    받아주는 것: `ilson-4k7m-92xq-hr3t-8npw`, `4K7M92XQHR3T8NPW`, 앞뒤 공백.
    거부하는 것: 길이가 안 맞거나, 알파벳에 없는 글자가 섞인 것.
    관대함은 여기까지다 — 비슷한 글자를 알아서 고쳐주지 않는다(0을 O로 바꾸는 식의
    보정은 다른 회사 코드를 맞춰버릴 수 있다).
    """
    if not isinstance(raw, str):
        raise OfficeCodeError("사무소 코드가 비어 있어요")
    s = _STRIP.sub("", raw).upper()
    if s.startswith(PREFIX):
        s = s[len(PREFIX):]
    if len(s) != LENGTH:
        raise OfficeCodeError(
            f"사무소 코드는 {LENGTH}글자예요 (지금 {len(s)}글자) — 다시 확인해 주세요")
    bad = sorted(set(s) - set(ALPHABET))
    if bad:
        raise OfficeCodeError(
            f"사무소 코드에 없는 글자가 있어요: {' '.join(bad)} — 0·O, 1·I·L, U 는 쓰지 않아요")
    return s


def format_code(normalized: str) -> str:
    """정규형을 다시 사람이 보는 형태로 (화면·안내문에 쓴다)."""
    groups = [normalized[i:i + GROUP] for i in range(0, len(normalized), GROUP)]
    return "-".join([PREFIX, *groups])


def hash_code(raw: str) -> str:
    """DB에 남길 값. 정규화한 뒤 해시하므로 입력 모양이 달라도 같은 해시가 된다.

    sha256 한 번으로 충분하다 — 코드가 78비트 난수라 사전 공격 대상이 아니다.
    사람이 고른 비밀번호였다면 느린 해시가 필요했을 것이다.
    """
    return hashlib.sha256(normalize(raw).encode("utf-8")).hexdigest()


# @MX:DEBT: 코드에서 비밀번호를 파생한다 — 코드가 곧 영구 열쇠다 (1회용 티켓이 아니다)
# @MX:CEILING: 우리 계정 + 손으로 여는 소수의 고객. 코드가 화면·종이에서 새지 않는 동안
# @MX:UPGRADE: 외부 고객이 여럿이 되거나 코드 유출 사고 1건 → 교환 때 비밀번호를
#              회전시키는 1회용 티켓으로 올린다 (엣지 함수 + service_role admin API)
# @MX:SPEC: SPEC-RUNNER-001 요구 2·3
def derive_password(raw: str) -> str:
    """코드에서 러너 계정의 비밀번호를 만든다. 같은 코드면 언제 어디서든 같은 값.

    이 함수가 있어서 교환 RPC가 비밀을 실어 나르지 않아도 된다 — RPC는 이메일만
    알려주고, 러너는 손에 든 코드로 비밀번호를 여기서 만든다.

    `hash_code`와 **접두어가 다르다**. 그래서 DB에 있는 저장 해시를 통째로 가져가도
    이 비밀번호는 나오지 않는다(둘 다 코드를 알아야 계산된다). 이 두 줄이 갈라져
    있는 것이 "DB가 새도 남의 사무소는 안 열린다"의 실체다.

    64자 16진수를 돌려준다 — bcrypt가 받는 72바이트 안에 들어간다.
    """
    return hashlib.sha256(
        (PW_DOMAIN + normalize(raw)).encode("utf-8")).hexdigest()


def verify(raw: str, stored_hash: str) -> bool:
    """코드가 저장된 해시와 맞는가. 모양이 틀리면 그냥 False (예외로 흘리지 않는다).

    `compare_digest`로 상수 시간 비교한다 — 앞자리부터 맞춰가며 시간을 재는
    공격을 막는다.
    """
    try:
        got = hash_code(raw)
    except OfficeCodeError:
        return False
    return hmac.compare_digest(got, str(stored_hash or ""))

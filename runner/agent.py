#!/usr/bin/env python3
"""일손 러너 — 고객 기기에서 도는 프로그램 (SPEC-RUNNER-001 요구 1).

이 파일이 "러너가 무엇을 하는가"의 답이다. 4단계를 한 바퀴 돈다:

    큐 폴링(job 표) → 회사 맥락 조립 → claude -p 실행 → 결재함에 초안 업로드

우리 오케스트레이터가 하던 같은 일(`orchestrator_bot._dynamic_schedule_runner`)에서
**우리 환경만 덜어낸 것**이다. 덜어낸 것 셋:
  · 큐가 로컬 JSON이 아니라 회사 스코프 DB (`job` 표) — 고객 러너는 우리 파일을 못 본다
  · 산출물이 Discord 채널이 아니라 결재함(`approval`, status=pending)
  · 우리 알림 경로 없음 (Discord 웹훅·healthchecks — 수용기준 2)

**두 번째 바퀴 — 발행** (PUBLISH-001 요구 7·8, 2026-08-11 추가):

    승인된 결재 건 → 판정(publish_gate) → 찜(execution) → 발행 → 결과 기록

집행 주체가 러너인 이유는 요구 7이다 — 우리 인프라는 남의 SNS 토큰을 보관하지도
대행 발행하지도 않는다. 초판 머리말에는 "러너는 발행하지 않는다"고 적혀 있었다.
경량 확정으로 발행기를 안 실었을 때의 사실이고, 지금은 아니다.

**러너가 나를 수 있는 것은 사장님이 도장 찍은 건뿐이다** (P-STAMP). 그걸
지키는 것이 네 겹이다: 상태·시작선·예약 시각(publish_gate) + 집행 로그 UNIQUE(DB).
러너는 결재 상태를 바꿀 수 없으므로(트리거), "이미 나갔다"를 아는 자리는
`execution` 표뿐이다.

── 신원 ────────────────────────────────────────────────────
러너가 디스크에 두는 비밀은 **사무소 코드 하나**다. 로그인 비밀번호는 매번 그
코드에서 파생한다(`office_code.derive_password`) — 저장하지 않으므로 잃을 것도 없다.

    ~/.ilson/office.json   {"code": "ILSON-....", "runner_id": "...", ...}

── 실행 ────────────────────────────────────────────────────
    python agent.py --claim ILSON-XXXX-XXXX-XXXX-XXXX   # 최초 1회 (설치 3단계의 마지막)
    python agent.py --once                              # 한 바퀴 (디버그·캐치업)
    python agent.py                                     # 주기 루프 (상시 가동)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_runner            # noqa: E402
import company_context          # noqa: E402
import heartbeat as hb          # noqa: E402
import ilson_supabase as isb    # noqa: E402
import meta_publish as mpub     # noqa: E402
import office_code as oc        # noqa: E402
import publish_gate as pgate    # noqa: E402
import scheduler as sch         # noqa: E402
import state_store              # noqa: E402
import token_vault as tvault    # noqa: E402

logger = logging.getLogger("ilson-runner")

# 업무의 `hour`는 **KST 기준**이다 (dynamic_schedules.DUE_HOURS와 같은 규약).
# 러너는 고객 기기 어디서든 돌 수 있으므로 기계의 지역 시각을 쓰면 안 되고,
# UTC를 쓰면 9시간 어긋난다. 회사별 시간대는 아직 없다 — 생기면 여기가 바뀐다.
KST = ZoneInfo("Asia/Seoul")

HOME_DIR = Path(os.getenv("ILSON_RUNNER_HOME") or (Path.home() / ".ilson"))
IDENTITY_PATH = HOME_DIR / "office.json"
STAMP_PATH = HOME_DIR / "scheduler.json"     # 실제 저장은 DB (state_store 라우팅)

TICK_SEC = int(os.getenv("ILSON_RUNNER_TICK_SEC") or 300)
MODEL = os.getenv("ILSON_RUNNER_MODEL") or "claude-sonnet-5"
RUN_TIMEOUT_SEC = int(os.getenv("ILSON_RUNNER_TIMEOUT_SEC") or 180)


class RunnerError(RuntimeError):
    """러너가 계속할 수 없는 상태 — 조용히 도는 척하지 않는다."""


# ── 신원 ──────────────────────────────────────────────────────
def _endpoint() -> tuple[str, str]:
    base = (os.getenv("ILSON_SUPABASE_URL") or "").strip().rstrip("/")
    anon = (os.getenv("ILSON_SUPABASE_ANON_KEY") or "").strip()
    if not (base and anon):
        raise RunnerError("ILSON_SUPABASE_URL / ILSON_SUPABASE_ANON_KEY 미설정")
    return base, anon


def claim(code: str, *, path: Path = IDENTITY_PATH) -> dict:
    """사무소 코드를 신원으로 바꾼다 (설치 3단계의 마지막 칸).

    코드 원문을 여기 한 곳에만 둔다. 비밀번호는 저장하지 않는다 — 매 부팅마다
    코드에서 다시 만든다.
    """
    base, anon = _endpoint()
    got = isb.claim_office(base_url=base, anon_key=anon, code=code)
    ident = {
        "code": oc.format_code(oc.normalize(code)),
        "runner_id": got["runner_id"],
        "company_id": got["company_id"],
        "label": got["label"],
        "email": got["email"],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ident, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    try:
        path.chmod(0o600)      # 코드가 곧 열쇠다 — 남이 읽게 두지 않는다
    except OSError:
        logger.warning("신원 파일 권한 설정 실패 — 파일 권한을 직접 확인할 것")
    return ident


def load_identity(path: Path = IDENTITY_PATH) -> dict:
    if not path.exists():
        raise RunnerError(
            f"사무소 코드가 없다 — 먼저 `agent.py --claim <코드>`를 실행할 것 ({path})")
    try:
        ident = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise RunnerError(f"신원 파일을 읽을 수 없다 ({path}): {e}") from e
    if not ident.get("code") or not ident.get("email"):
        raise RunnerError(f"신원 파일이 불완전하다 ({path}) — 다시 --claim 할 것")
    return ident


def connect(ident: dict) -> isb.IlsonSupabase:
    """러너 계정으로 붙는다. 비밀번호는 저장된 코드에서 파생한다."""
    base, anon = _endpoint()
    return isb.IlsonSupabase(base_url=base, anon_key=anon, email=ident["email"],
                             password=oc.derive_password(ident["code"]))


# ── 4단계 ─────────────────────────────────────────────────────
def poll_jobs(client) -> list[dict]:
    """① 큐 폴링 — 이 회사의 살아있는 정기 업무 (RLS가 자기 회사만 준다)."""
    return client.select("job", select="*", enabled="eq.true",
                         order="hour.asc,id.asc")


def build_prompt(job: dict, bundle: str) -> str:
    """③의 재료 — 순수 함수라 네트워크 없이 검증된다.

    오케스트레이터가 쓰던 프롬프트와 같은 규칙을 유지한다. 특히 "맥락에 있는
    사실만"과 "수치를 지어내지 않는다"는 빼지 않는다 — 지어낸 수치가 결재함에
    올라가면 사장님이 그걸 근거로 판단한다.
    """
    owner = str(job.get("owner") or "").strip()
    return (
        f"{bundle}\n\n"
        f"너는 {owner or '담당자'}다. 사장님이 등록한 정기 업무를 수행하고 "
        "결과를 한국어로 보고하라.\n\n"
        f"[지시]\n{job.get('instruction', '')}\n\n"
        "규칙: 맥락에 실제로 있는 사실만 쓴다. 수치를 지어내지 않는다. "
        "모르면 '확인 필요'라고 적는다. 600자 이내. 서두·맺음말 없이 본문만."
    )


def draft_row(job: dict, body: str, *, company_id: str, now: datetime) -> dict:
    """④의 재료 — 결재함에 올릴 초안 1건 (순수).

    `status`는 반드시 'pending'이다. 러너가 만든 것은 초안이지 승인이 아니다 —
    DB의 P-STAMP 트리거도 러너에게는 이 상태만 허용한다.
    """
    return {
        "company_id": company_id,
        "source_key": f"job:{job['id']}:{now.strftime('%Y-%m-%dT%H:%M')}",
        "kind": str(job.get("kind") or "report"),
        "status": "pending",
        "payload": {"job_id": job["id"], "label": job.get("label", job["id"]),
                    "owner": job.get("owner", ""), "body": body},
    }


def load_context(client) -> str:
    """② 회사 맥락 — **이 회사의 서류만** (RLS가 경계를 지킨다).

    예전에는 `context_bundle`이 우리 볼트를 읽었다. 고객 기계에서도 그 기계의
    VAULT_PATH를 읽었으므로, 시험 회사 업무에 우리 서류 23개가 실렸다
    (2026-08-11 실측). 이제 회사 스코프 DB만 읽는다.
    """
    docs = company_context.fetch(client)
    logger.info("회사 맥락: %s", company_context.summary(docs))
    return company_context.build(docs)


def run_job(client, job: dict, *, company_id: str, now: datetime,
            run_claude=None, make_bundle=None) -> str:
    """업무 1건: 맥락 → claude -p → 결재함. 반환은 사람용 한 줄.

    `run_claude`·`make_bundle`은 테스트 주입구다 (LLM 없이 배선을 검증한다).
    """
    _bundle = make_bundle or (lambda: load_context(client))
    _claude = run_claude or claude_runner.run_claude

    try:
        bundle = _bundle()
    except Exception:  # noqa: BLE001 — 맥락이 없어도 일은 한다 (오케스트레이터와 동일)
        logger.exception("맥락 조립 실패 — 맥락 없이 진행: %s", job["id"])
        bundle = ""

    res = _claude(build_prompt(job, bundle), model=MODEL,
                  timeout_sec=RUN_TIMEOUT_SEC, cost_label=f"job-{job['id']}")
    body = (getattr(res, "text", "") or "").strip()
    if not body:
        raise RunnerError("빈 응답")

    client.insert("approval", draft_row(job, body, company_id=company_id, now=now),
                  upsert_on="company_id,source_key")
    return f"{job.get('label', job['id'])} — 초안 {len(body)}자를 결재함에 올림"


def note_run(client, job_id: str, *, now: datetime, error: str = "") -> None:
    """실행 결과를 업무에 적는다 — 러너에게 열린 두 칸이 이것이다."""
    client.update("job", {"last_run": now.isoformat(), "last_error": error[:300]},
                  id=f"eq.{job_id}")


def beat(client, runner_id: str, *, now: datetime) -> None:
    """살아있다는 신호 — 현황판의 사무실 불."""
    if not runner_id:
        return
    client.update("runner", hb.beat_payload(now=now), id=f"eq.{runner_id}")


# ── 한 바퀴 ───────────────────────────────────────────────────
def tick(client, ident: dict, *, now: datetime | None = None,
         stamp_path: Path = STAMP_PATH, **inject) -> list[str]:
    """박동 → 큐 폴링 → 차례인 것만 실행. 반환은 사람용 로그 줄.

    한 건이 실패해도 다음 건을 계속한다 — 업무 하나의 실패가 사무실 전체를
    멈추면 사장님은 왜 아무것도 안 도는지 알 수 없다.
    """
    now = now or datetime.now(KST)
    lines: list[str] = []

    try:
        beat(client, ident.get("runner_id", ""), now=now)
    except Exception:  # noqa: BLE001 — 박동 실패가 업무를 막지는 않는다
        logger.exception("박동 실패 — 업무는 계속한다")

    for job in poll_jobs(client):
        when = sch.When(hour=int(job.get("hour", 9)),
                        weekdays=tuple(job["weekdays"]) if job.get("weekdays") else None,
                        period=str(job.get("period") or "daily"))
        name = f"job-{job['id']}"
        if not sch.due(name, when, now, path=stamp_path):
            continue
        try:
            lines.append(run_job(client, job, company_id=ident["company_id"],
                                 now=now, **inject))
        except Exception as e:  # noqa: BLE001 — 건별로 흡수한다
            logger.exception("업무 실행 실패: %s", job["id"])
            lines.append(f"{job['id']} — 실패: {str(e)[:120]}")
            try:
                note_run(client, job["id"], now=now, error=str(e))
            except Exception:  # noqa: BLE001
                logger.exception("실패 기록마저 실패: %s", job["id"])
            continue
        # 도장은 **성공한 뒤에만** 찍는다. 먼저 찍으면 실패한 주기를 통째로 건너뛴다.
        sch.mark_ran(name, when, now, path=stamp_path)
        try:
            note_run(client, job["id"], now=now)
        except Exception:  # noqa: BLE001
            logger.exception("실행 기록 실패 (업무는 완료됨): %s", job["id"])
    return lines


def wire_db_stamp(client, company_id: str) -> None:
    """실행 도장을 DB로 돌린다 — 러너를 다시 깔아도 같은 주기를 두 번 돌지 않는다."""
    base, anon = _endpoint()
    state_store.use_db_store(state_store.SupabaseStore(
        base_url=base, anon_key=anon, access_token=client.token(),
        company_id=company_id))


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="일손 러너")
    ap.add_argument("--claim", metavar="코드", help="사무소 코드로 신원 등록 (최초 1회)")
    ap.add_argument("--once", action="store_true", help="한 바퀴만 돌고 종료")
    a = ap.parse_args()

    if a.claim:
        ident = claim(a.claim)
        print(f"사무소를 열었습니다 — {ident['label']} ({ident['company_id']})")
        print(f"  신원: {IDENTITY_PATH}")
        return 0

    ident = load_identity()
    client = connect(ident)
    wire_db_stamp(client, ident["company_id"])
    print(f"일손 러너 시작 — {ident.get('label', '사무소')} ({ident['email']})")

    while True:
        # 두 바퀴를 따로 돈다 — 초안 만들기가 실패해도 발행은 돌아야 하고,
        # 그 반대도 마찬가지다. 하나로 묶으면 앞의 실패가 뒤를 통째로 멈춘다.
        for name, wheel in (("업무", tick), ("발행", publish_tick)):
            try:
                for line in wheel(client, ident):
                    print(f"  {line}")
            except Exception:  # noqa: BLE001 — 한 바퀴 실패가 러너를 죽이지 않는다
                logger.exception("%s 바퀴 실패 — 다음 주기에 다시 시도한다", name)
        if a.once:
            return 0
        time.sleep(TICK_SEC)


# 진입점은 **파일 맨 끝**에 있어야 한다 (아래로 옮겼다).
# 2026-08-11 실측 사고: 발행 함수들을 파일 끝에 덧붙였더니 이 블록보다 뒤에
# 정의됐고, 직접 실행하면 main()이 아직 없는 이름을 불러 NameError로 죽었다.
# **테스트는 전부 통과했다** — import 경로에서는 파일 전체가 실행되고 __name__이
# "__main__"이 아니라 이 블록을 건너뛰기 때문이다.
# 이제 test_agent.py의 TestItActuallyRuns가 (a) 조립된 dist를 진짜 프로세스로
# 띄우고 (b) 진입점 뒤에 def/class가 없는지 본다. 재현 실험에서 잡은 것은 (b)다
# — `--help`는 argparse가 main() 전에 빠져나가 이 결함을 통과시킨다.


# ── 발행 (되돌릴 수 없는 동작) ────────────────────────────────
# 결재함에서 사장님이 도장 찍은 건을 실제로 내보낸다. 지금까지의 단계와 성격이
# 다르다 — 틀리면 테스트가 빨개지는 게 아니라 남의 타임라인에 글이 실린다.
#
# 그래서 네 겹을 지난 것만 나간다: 상태(승인) · 시작선 · 예약 시각 (publish_gate)
# + 집행 로그 UNIQUE (DB). 앞의 셋은 순수 판정이고 마지막은 제약이다.

def publish_since(client) -> str:
    """이 회사의 러너 집행 시작선. 없으면 빈 문자열 = 아무것도 안 내보낸다."""
    rows = client.select("company", select="id,publish_since")
    return str((rows[0].get("publish_since") or "")) if rows else ""


def poll_approved(client) -> list[dict]:
    """승인된 결재 건 (RLS가 자기 회사만 준다). 판정은 publish_gate가 한다."""
    return client.select(
        "approval", select="id,status,platform,decided_at,created_at,"
                           "scheduled_at,payload",
        status=f"eq.{pgate.APPROVED}", order="created_at.asc")


def claim_execution(client, approval_id: str, *, company_id: str, platform: str,
                    runner_id: str = "") -> bool:
    """"내가 이걸 맡는다"를 먼저 적는다. 이미 누가 맡았으면 False.

    이름이 `claim`이 아닌 이유: 위쪽 `claim()`은 사무소 코드 교환이다. 같은
    이름을 쓰면 파이썬이 뒤엣것만 남겨 교환이 통째로 망가진다(실제로 그렇게
    썼다가 잡았다).

    **발행보다 먼저** 적는 이유: 발행하고 나서 기록하면 그 사이에 러너가 죽었을 때
    기록이 없어 다음 바퀴에 또 올린다. 순서를 뒤집으면 같은 사고에서 그 건은
    멈춰 있다(사람이 확인) — 글이 두 번 나가는 것보다 한 번 안 나가는 게 낫다.

    경쟁은 DB가 막는다 (execution.approval_id UNIQUE). 우리가 세는 게 아니다.
    """
    row = {"company_id": company_id, "approval_id": approval_id,
           "platform": platform}
    if runner_id:
        row["runner_id"] = runner_id
    try:
        client.insert("execution", row)
        return True
    except isb.IlsonSupabaseError as e:
        if "duplicate key" in str(e) or "23505" in str(e):
            return False       # 이미 맡은 건 — 정상적인 건너뜀
        raise


def finish(client, approval_id: str, *, post_id: str = "", error: str = "",
           now: datetime) -> None:
    """집행 결과를 기록한다. 러너에게 열린 칸은 이 넷뿐이다."""
    client.update("execution",
                  {"status": "sent" if post_id else "failed",
                   "post_id": post_id, "error": error[:300],
                   "finished_at": now.isoformat()},
                  approval_id=f"eq.{approval_id}")


def send(plan: dict, *, vault_path=None, transport=None, sleep=None) -> str:
    """판정을 통과한 건을 실제로 내보낸다. 반환은 게시물 id.

    토큰은 러너 로컬 금고에서 온다 — 이 함수는 토큰이 어디 있는지 모른다.
    """
    platform = plan["platform"]
    token = tvault.token(platform, path=vault_path)
    user_id = tvault.account_id(platform, path=vault_path)
    media = plan.get("media") or []

    if platform == "threads":
        return mpub.publish_threads(
            token=token, user_id=user_id, text=plan["text"],
            image_url=str(media[0]) if media else "",
            transport=transport, sleep=sleep)
    if platform == "instagram":
        if len(media) >= mpub.CAROUSEL_MIN:
            return mpub.publish_instagram_carousel(
                token=token, user_id=user_id, slides=media,
                caption=plan["text"], transport=transport, sleep=sleep)
        slide = mpub.normalize_slide(media[0])
        return mpub.publish_instagram(
            kind=slide["kind"], token=token, user_id=user_id, url=slide["url"],
            caption=plan["text"], transport=transport, sleep=sleep)
    raise RunnerError(f"모르는 플랫폼: {platform}")


def publish_tick(client, ident: dict, *, now: datetime | None = None,
                 vault_path=None, transport=None, sleep=None,
                 send_fn=None) -> list[str]:
    """승인된 건을 내보낸다. 반환은 사람용 로그 줄.

    한 건이 실패해도 다음 건을 계속한다 — 하나 때문에 나머지가 멈추면 사장님은
    왜 아무것도 안 나가는지 알 수 없다.
    """
    now = now or datetime.now(KST)
    _send = send_fn or send
    lines: list[str] = []

    since = publish_since(client)
    if not since:
        # 시작선이 없으면 아무것도 안 나간다. 조용히 넘어가지 않고 이유를 남긴다 —
        # "왜 발행이 안 되지"의 답이 로그에 있어야 한다.
        return ["발행 안 함 — 집행 시작선(publish_since)이 설정되지 않았습니다"]

    for ap in poll_approved(client):
        plan = pgate.decide(ap, now=now, publish_since=since)
        if not plan["go"]:
            continue           # 안 나가는 것이 정상인 건들 — 줄줄이 적지 않는다
        if not claim_execution(client, ap["id"], company_id=ident["company_id"],
                               platform=plan["platform"],
                               runner_id=ident.get("runner_id", "")):
            continue           # 이미 나갔다
        try:
            post_id = _send(plan, vault_path=vault_path, transport=transport,
                            sleep=sleep)
        except Exception as e:  # noqa: BLE001 — 건별로 흡수한다
            logger.exception("발행 실패: %s", ap["id"])
            finish(client, ap["id"], error=str(e), now=now)
            lines.append(f"{plan['platform']} 발행 실패: {str(e)[:120]}")
            continue
        finish(client, ap["id"], post_id=post_id, now=now)
        lines.append(f"{plan['platform']}에 올림 — {post_id}")
    return lines


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RunnerError as e:
        print(f"멈춤: {e}", file=sys.stderr)
        raise SystemExit(2) from e

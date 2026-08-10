"""
claude_runner.py (공용)
-----------------------
`claude -p` (Claude Code 헤드리스 모드) 공용 subprocess 래퍼.

SPEC-LIB-001 U-2 (2026-07-09 선반영 · 2026-07-10 마이그레이션 완료):
- 소비자: crm(reengage) · KC(bot) · research(bot) · orchestrator(router).
- **새 에이전트·새 워크플로우는 반드시 이 모듈을 사용한다** — 사본 금지.
- 구 사본 4개(KC·research·orchestrator·order-desk[dead]) 제거됨. 소비자별
  차이는 호출부 파라미터로 표현: research=Sonnet+WebSearch+600s,
  orchestrator 분류=Haiku+60s+retries=0 (대화형 경로라 재시도 부적합).

내장 기능:
- 장기 토큰 주입 (claude_env, A-4 대책) — 세션 토큰 8h 만료와 무관하게 동작
- 일시 오류(transient/unknown) 1회 재시도, 인증/한도는 즉시 반환
- stdin=DEVNULL (launchd 환경 stdin 대기 3초 지연 제거)
- allowed_tools 파라미터 (WebSearch 등)

사용 예:
    from claude_runner import run_claude
    r = run_claude("...", model="claude-sonnet-5", timeout_sec=120)
    if r.ok: print(r.text)
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import claude_accounts
from claude_accounts import KST
from claude_env import claude_subprocess_env, classify_claude_failure

logger = logging.getLogger(__name__)

# 토큰 비용 추적 (2026-07-25): 모든 claude -p 호출의 usage를 JSONL로 축적.
# 기록 실패는 호출을 절대 막지 않는다 (fail-open).
_COSTS_PATH = Path(__file__).resolve().parent.parent / "state" / "costs.jsonl"
_KST = timezone(timedelta(hours=9))


def parse_headless_json(stdout: str) -> tuple[str, dict | None]:
    """--output-format json stdout → (응답 텍스트, usage 메타). 비JSON이면 원문 폴백 (순수)."""
    try:
        obj = json.loads(stdout)
    except (ValueError, TypeError):
        return (stdout or "").strip(), None
    if not isinstance(obj, dict) or "result" not in obj:
        return (stdout or "").strip(), None
    usage = obj.get("usage") or {}
    meta = {
        "total_cost_usd": obj.get("total_cost_usd"),
        "num_turns": obj.get("num_turns"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
    }
    return str(obj.get("result") or "").strip(), meta


def build_cost_record(
    *, model: str | None, duration: float, ok: bool,
    meta: dict | None, label: str | None, agent: str,
    account: str = "",
) -> dict:
    """비용 JSONL 레코드 조립 (순수).

    `account`는 어느 Claude 계정이 이 호출을 처리했는지 — 계정 전환이 생기면
    "누가 한도를 태웠나"를 나중에 되짚을 수 있어야 한다.
    """
    return {
        "ts": datetime.now(_KST).isoformat(timespec="seconds"),
        "agent": agent, "label": label or "", "account": account,
        "model": model or "default",
        "duration_sec": round(duration, 1), "ok": ok,
        **(meta or {}),
    }


def _log_cost(record: dict) -> None:
    """비용 레코드 append — 실패 격리 (호출은 정상 진행)."""
    try:
        _COSTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _COSTS_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        logger.exception("비용 로그 기록 실패 (호출은 정상)")


@dataclass
class ClaudeResult:
    """claude -p 실행 결과."""
    text: str            # 응답 본문 (성공 시; 실패 시 에러 메시지)
    stderr: str          # stderr (디버깅용)
    returncode: int      # 0 = 성공
    duration_sec: float  # 마지막 시도의 실행 시간
    usage: dict | None = None  # 토큰 usage 메타 (--output-format json 파싱분, 없으면 None)

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run_claude(
    prompt: str,
    *,
    model: str | None = None,
    timeout_sec: int = 300,
    cwd: Path | str | None = None,
    allowed_tools: tuple[str, ...] = (),
    retries: int = 1,
    retry_wait_sec: int = 60,
    cost_label: str | None = None,
) -> ClaudeResult:
    """claude -p 를 호출하고 응답을 반환한다.

    일시 오류(API 장애/네트워크)면 retry_wait_sec 대기 후 retries회까지 재시도.
    인증 만료·사용량 한도는 재시도해도 소용없으므로 즉시 반환.

    Args:
        prompt: Claude에게 보낼 프롬프트.
        model: 모델 별칭 (예: 'claude-haiku-4-5', 'claude-sonnet-5'). None=CLI 기본값.
        timeout_sec: 타임아웃 (초).
        cwd: 작업 디렉토리.
        allowed_tools: `--allowedTools`로 허용할 도구들 (예: ("WebSearch",)).
        retries: 일시 오류 시 추가 시도 횟수.
        retry_wait_sec: 재시도 전 대기 (초).

    Raises:
        subprocess.TimeoutExpired, FileNotFoundError
    """
    cmd: list[str] = ["claude", "-p", prompt, "--output-format", "json"]
    if model:
        cmd.extend(["--model", model])
    if allowed_tools:
        cmd.extend(["--allowedTools", ",".join(allowed_tools)])

    logger.info(
        "claude -p 호출: model=%s, tools=%s, timeout=%ds, prompt_len=%d",
        model or "default", ",".join(allowed_tools) or "-", timeout_sec, len(prompt),
    )

    # 계정 목록을 우선순위대로 받는다. 1개면(=2번 토큰 미설정) 아래 전환 로직이
    # 그냥 지나가므로 기존 동작과 동일하다.
    now = datetime.now(KST)
    accounts = claude_accounts.usable_accounts(
        claude_accounts.load_accounts(), now=now)
    acct_idx = 0

    attempt = 0
    while True:
        acct = accounts[acct_idx] if acct_idx < len(accounts) else None
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                cwd=str(cwd) if cwd else None,
                check=False,
                env=(claude_accounts.env_for(acct) if acct is not None
                     else claude_subprocess_env()),
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            logger.error("claude CLI를 찾을 수 없음. PATH 확인 필요.")
            raise

        duration = time.monotonic() - started
        text, meta = parse_headless_json(proc.stdout)
        logger.info(
            "claude -p 완료: returncode=%d, duration=%.1fs, stdout_len=%d, tokens=%s/%s",
            proc.returncode, duration, len(proc.stdout),
            (meta or {}).get("input_tokens", "-"), (meta or {}).get("output_tokens", "-"),
        )
        _log_cost(build_cost_record(
            model=model, duration=duration, ok=proc.returncode == 0,
            meta=meta, label=cost_label, agent=Path.cwd().name,
            account=acct.name if acct is not None else "",
        ))

        result = ClaudeResult(
            text=text,
            stderr=proc.stderr.strip(),
            returncode=proc.returncode,
            duration_sec=duration,
            usage=meta,
        )

        if result.ok:
            # 성공한 계정의 한도 기록은 지운다 — 리셋 시각을 잘못 읽었어도
            # 실제로 되는 순간 스스로 풀린다.
            if acct is not None:
                claude_accounts.clear_limit(acct.name)
            return result

        kind = classify_claude_failure(result.text, result.stderr)

        # 한도·인증은 같은 계정으로 기다려봐야 소용없다. 다른 계정이 남아 있으면
        # 대기 없이 즉시 넘긴다 (한도는 몇 시간~며칠짜리라 재시도 대기가 무의미).
        if kind in ("auth", "limit") and acct is not None:
            if kind == "limit":
                claude_accounts.mark_limited(
                    acct.name, now=datetime.now(KST),
                    reset_at=claude_accounts.parse_reset_at(
                        f"{result.text}\n{result.stderr}", now=datetime.now(KST)))
            else:
                # 인증 실패는 계정 자체의 문제 — 폴백은 하되 조용히 넘어가지 않는다.
                logger.error("계정 %s 인증 실패 — 토큰 재발급 필요할 수 있음", acct.name)
            if acct_idx + 1 < len(accounts):
                acct_idx += 1
                logger.warning("claude -p 실패 (분류: %s) — 계정 %s로 전환",
                               kind, accounts[acct_idx].name)
                continue
            logger.warning("claude -p 실패 (분류: %s) — 남은 계정 없음", kind)
            return result

        if attempt >= retries:
            return result

        if kind in ("auth", "limit"):
            logger.warning("claude -p 실패 (분류: %s) — 재시도 생략", kind)
            return result

        attempt += 1
        logger.warning(
            "claude -p 실패 (rc=%d, 분류: %s) — %ds 후 재시도 (%d/%d)",
            result.returncode, kind, retry_wait_sec, attempt, retries,
        )
        time.sleep(retry_wait_sec)

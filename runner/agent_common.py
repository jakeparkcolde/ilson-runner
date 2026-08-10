"""
agent_common.py (공용)
----------------------
봇 공통 유틸 — SPEC-LIB-001 U-4 (2026-07-10).

기존 6개 봇에 손 복사되던 로깅 셋업·로그 로테이션·환경 검증·원자적 쓰기·KST 상수의
통합판. 에이전트별 차이(로그 접두사, 필수 env 키 목록, 보관 일수)는 파라미터로 받는다.

[HARD] import 부수효과 금지 (crm이 확립한 패턴):
- 이 모듈을 import해도 파일·디렉토리 생성, env 로드, 로깅 설정이 일어나지 않는다.
- 모든 초기화는 봇 main()에서 함수 호출로: _load_env() → setup_logging() →
  validate_env() → rotate_logs().

경계: orchestrator의 로깅 셋업은 이 모듈을 쓰지 않는다 — 상주 데몬이라 자정
롤오버 핸들러(log_handler.DateStampedFileHandler, ORCH-001 D-1)가 필요.
rotate_logs·missing_env는 orchestrator도 공용.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# 한국 표준시 (DST 없음 — UTC+9 고정 오프셋과 등가, ZoneInfo 표준 표기로 통일)
KST = ZoneInfo("Asia/Seoul")

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DEFAULT_RETENTION_DAYS = 30

# launchd Standard*Path 스트림 로그 상한 (HYG-001 G항 — 무한 append 방지)
LAUNCHD_LOG_CAP_BYTES = 1_000_000      # 이 크기 초과 시 트렁케이션
LAUNCHD_LOG_KEEP_TAIL_BYTES = 100_000  # 최근분은 디버깅용으로 보존


def setup_logging(log_dir: Path, *, prefix: str = "") -> Path:
    """로그 디렉토리 보장 + 일자별 파일 핸들러 설치. 로그 파일 경로 반환.

    파일명: {prefix}YYYY-MM-DD.log (KST 기준). 스케줄형(단발) 봇 전용 —
    상주 데몬은 날짜 경계 롤오버가 필요하므로 부적합 (모듈 docstring 참조).
    """
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / f"{prefix}{datetime.now(KST).strftime('%Y-%m-%d')}.log"

    logging.basicConfig(
        level=logging.INFO,
        format=LOG_FORMAT,
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return log_file


def rotate_logs(
    log_dir: Path,
    *,
    prefix: str = "",
    retention_days: int = DEFAULT_RETENTION_DAYS,
    logger: logging.Logger | None = None,
) -> None:
    """{prefix}YYYY-MM-DD.log 중 retention_days 이전 파일 삭제.

    파일명의 날짜 기준 (mtime 아님). 패턴이 안 맞는 파일은 건드리지 않으므로
    launchd-stdout.log·heartbeat-*.log 등은 안전. 실패해도 봇 작동에 영향 없음.
    """
    if not log_dir.exists():
        return

    cutoff = (datetime.now(KST) - timedelta(days=retention_days)).date()
    deleted = 0
    failed = 0

    for log_path in log_dir.glob(f"{prefix}*.log"):
        date_part = log_path.stem[len(prefix):] if prefix else log_path.stem
        try:
            log_date = datetime.strptime(date_part, "%Y-%m-%d").date()
        except ValueError:
            continue  # 패턴 안 맞는 파일은 건드리지 않음 (안전장치)

        if log_date < cutoff:
            try:
                log_path.unlink()
                deleted += 1
            except OSError as e:
                if logger:
                    logger.warning(f"로그 삭제 실패: {log_path.name} ({e})")
                failed += 1

    if (deleted or failed) and logger:
        logger.info(
            f"로그 로테이션: {deleted}개 삭제, {failed}개 실패 "
            f"(보관 {retention_days}일)"
        )

    # HYG-001 G항: launchd 스트림 로그 상한 — rotate_logs 호출 경로에 편승해
    # 전 에이전트 공통 적용 (개별 봇 수정 불필요)
    truncate_launchd_logs(log_dir, logger=logger)


def truncate_launchd_logs(
    log_dir: Path,
    *,
    cap_bytes: int = LAUNCHD_LOG_CAP_BYTES,
    keep_tail_bytes: int = LAUNCHD_LOG_KEEP_TAIL_BYTES,
    logger: logging.Logger | None = None,
) -> int:
    """launchd Standard*Path 파일(`*-stdout.log`/`*-stderr.log`)의 무한 append 방지.

    cap 초과 파일만 마지막 keep_tail_bytes를 **in-place** 보존한다 (HYG-001 G항).
    launchd가 O_APPEND fd를 물고 있으므로 rename/replace 금지 — seek+truncate만.
    일자별 앱 로그({prefix}YYYY-MM-DD.log)는 rotate_logs 담당이라 여기서 제외.
    실패는 봇 작동을 막지 않는다. 반환: 트렁케이션한 파일 수.
    """
    if not log_dir.exists():
        return 0
    truncated = 0
    for p in list(log_dir.glob("*-stdout.log")) + list(log_dir.glob("*-stderr.log")):
        try:
            size = p.stat().st_size
            if size <= cap_bytes:
                continue
            with open(p, "r+b") as f:
                f.seek(size - keep_tail_bytes)
                tail = f.read()
                f.seek(0)
                f.write(tail)
                f.truncate(len(tail))
            truncated += 1
            if logger:
                logger.info(
                    f"launchd 로그 트렁케이션: {p.name} {size}B → {len(tail)}B"
                )
        except OSError as e:
            if logger:
                logger.warning(f"launchd 로그 트렁케이션 실패: {p.name} ({e})")
    return truncated


def missing_env(required: dict[str, Any]) -> list[str]:
    """필수 env 검사 (순수 함수 — 종료하지 않음). falsy 값의 키 이름 목록 반환.

    사용: missing_env({"DISCORD_BOT_TOKEN": token, "DISCORD_CHANNEL_X": ch_id})
    """
    return [key for key, value in required.items() if not value]


def exit_on_missing_env(required: dict[str, Any], *, logger: logging.Logger) -> None:
    """필수 환경변수 검증. 누락 시 로그 남기고 rc=2로 즉시 종료."""
    missing = missing_env(required)
    if missing:
        logger.error(f"필수 환경변수 누락: {', '.join(missing)}")
        sys.exit(2)


def atomic_write(path: Path, text: str) -> None:
    """임시 파일에 쓰고 원자적으로 교체. 같은 디렉토리 안에서 처리해야 atomic 보장.

    vault immutable 원칙(공통 룰 2-1)의 구현 기반 — writer 모듈들이 사용.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    # 같은 파티션 안에서 rename해야 atomic이라 부모 디렉토리에 임시파일 생성
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{path.name}.tmp.",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_path, path)  # atomic
    except Exception:
        # 실패 시 임시 파일 청소
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def prev_month(now: datetime) -> tuple[int, int]:
    """now의 전월 (year, month). 1월이면 전년 12월."""
    if now.month > 1:
        return now.year, now.month - 1
    return now.year - 1, 12

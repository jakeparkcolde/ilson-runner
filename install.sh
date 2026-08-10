#!/bin/sh
# 일손 러너 설치 — 사무실에 기계 한 대 들이기 (SPEC-RUNNER-001 요구 2)
#
# 설치 3단계 중 첫 칸이 이 스크립트다:
#     curl 한 줄  →  Claude 로그인(고객 구독)  →  사무소 코드 입력
#
# `sh`로 쓴다(bash 아님) — 최소 설치 리눅스 VPS에 bash가 없을 수 있다.
# macOS와 Linux 둘 다에서 같은 파일이 돈다.
#
# 사용:
#     curl -fsSL <배포 URL>/install.sh | sh
#     ILSON_RUNNER_SRC=/경로/ilson-runner.tar.gz sh install.sh     # 로컬 묶음으로
#     ILSON_OFFICE_CODE=ILSON-.... sh install.sh                    # 코드를 미리 주고
#
# 되돌리기: rm -rf ~/.ilson  (그리고 아래가 안내하는 상시 가동 등록 해제)

set -eu

ILSON_HOME="${ILSON_RUNNER_HOME:-$HOME/.ilson}"
APP_DIR="$ILSON_HOME/app"
VENV_DIR="$ILSON_HOME/venv"

# 배포처 (런칭 스펙 §2: GitHub + curl). 저장소를 옮기면 이 한 줄만 바꾼다.
#
# `:-`가 아니라 `-`인 것은 의도다. `:-`는 빈 문자열도 미설정으로 보고 기본값을
# 넣어서, `ILSON_RUNNER_URL=` 로 **명시적으로 비우는** 방법이 없어진다.
# 저장소를 옮기는 중이거나 오프라인에서 로컬 묶음으로만 설치할 때 필요한 경로다.
ILSON_RUNNER_URL="${ILSON_RUNNER_URL-https://raw.githubusercontent.com/jakeparkcolde/ilson-runner/main}"

say() { printf '%s\n' "$*"; }
die() { printf '멈춤: %s\n' "$*" >&2; exit 1; }

say "일손 러너 설치를 시작합니다."
say ""

# ── ① 파이썬 ────────────────────────────────────────────────
# 3.9면 충분하다(2026-08-11 실측: 3.9.6에서 러너 테스트 169건 통과). macOS 기본
# 파이썬이 3.9라 별도 설치 없이 돈다 — 고객에게 파이썬부터 깔라고 하지 않는다.
PY=""
for c in python3 python3.13 python3.12 python3.11 python3.10 python3.9; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' 2>/dev/null; then
        PY="$c"; break
    fi
done
[ -n "$PY" ] || die "파이썬 3.9 이상이 필요합니다. (macOS는 기본 설치, 우분투는 apt install python3)"
say "① 파이썬: $("$PY" --version 2>&1)"

# ── ② 러너 파일 ─────────────────────────────────────────────
mkdir -p "$APP_DIR"
SRC="${ILSON_RUNNER_SRC:-}"
if [ -z "$SRC" ]; then
    [ -n "$ILSON_RUNNER_URL" ] || die "배포 주소가 아직 정해지지 않았습니다.
  공개 저장소가 생기면 install.sh 의 ILSON_RUNNER_URL 한 줄을 채웁니다.
  그전에는 묶음 파일을 직접 지정하세요:
      ILSON_RUNNER_SRC=/경로/ilson-runner.tar.gz sh install.sh"
    SRC="$ILSON_HOME/ilson-runner.tar.gz"
    say "② 러너 내려받는 중…"
    curl -fsSL "$ILSON_RUNNER_URL/ilson-runner.tar.gz" -o "$SRC" \
        || die "내려받기 실패 — 인터넷 연결과 주소를 확인하세요."
fi
[ -e "$SRC" ] || die "러너 묶음을 찾을 수 없습니다: $SRC"

if [ -d "$SRC" ]; then
    cp "$SRC"/*.py "$APP_DIR"/       # 개발 중: 조립된 dist 디렉터리를 그대로
else
    tar -xzf "$SRC" -C "$APP_DIR" || die "묶음을 풀 수 없습니다: $SRC"
fi
[ -f "$APP_DIR/agent.py" ] || die "묶음에 agent.py가 없습니다 — 묶음이 손상됐습니다."
say "② 러너 파일: $APP_DIR"

# ── ③ 의존성 ────────────────────────────────────────────────
# 두 개뿐이다(httpx, python-dotenv). 격리해 깔아 기계의 다른 파이썬 환경을
# 건드리지 않는다 — 남의 컴퓨터에 들어가는 프로그램의 기본 예의다.
if [ ! -x "$VENV_DIR/bin/python" ]; then
    "$PY" -m venv "$VENV_DIR" || die "가상환경을 만들 수 없습니다 (우분투: apt install python3-venv)"
fi
"$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
"$VENV_DIR/bin/python" -m pip install --quiet httpx python-dotenv \
    || die "의존성 설치 실패 — 인터넷 연결을 확인하세요."
say "③ 의존성: httpx, python-dotenv"

# ── ④ Claude 로그인 (설치 3단계의 두 번째 칸) ───────────────
# 고객 **자신의** 구독으로 돈다. 우리 토큰을 넣지 않는다 (P-COST/P-CRED).
if command -v claude >/dev/null 2>&1; then
    say "④ Claude: 설치됨"
else
    say "④ Claude: 아직 없습니다."
    say "     설치: npm install -g @anthropic-ai/claude-code"
    say "     설치 뒤 `claude` 를 한 번 실행해 본인 계정으로 로그인하세요."
    say "     (일손은 사장님 구독으로 일합니다 — 저희 계정을 쓰지 않습니다.)"
fi

# ── ⑤ 사무소 코드 (설치 3단계의 마지막 칸) ─────────────────
CODE="${ILSON_OFFICE_CODE:-}"
if [ -z "$CODE" ] && [ -f "$ILSON_HOME/office.json" ]; then
    say "⑤ 사무소: 이미 등록돼 있습니다 (다시 등록하려면 $ILSON_HOME/office.json 삭제)"
elif [ -z "$CODE" ]; then
    if [ -t 0 ]; then
        printf '⑤ 사무소 코드를 입력하세요 (ILSON-XXXX-XXXX-XXXX-XXXX): '
        read -r CODE
    else
        # `curl | sh` 로 실행하면 표준입력이 파이프라 사람에게 물을 수 없다.
        say "⑤ 사무소 코드가 필요합니다. 아래를 실행하세요:"
        say "     ILSON_OFFICE_CODE=<코드> $VENV_DIR/bin/python $APP_DIR/agent.py --claim <코드>"
        CODE=""
    fi
fi
if [ -n "$CODE" ]; then
    ILSON_RUNNER_HOME="$ILSON_HOME" "$VENV_DIR/bin/python" "$APP_DIR/agent.py" --claim "$CODE" \
        || die "사무소 코드가 맞지 않습니다 — 화면에 보이는 코드를 다시 확인하세요."
fi

# ── ⑥ 상시 가동 안내 ────────────────────────────────────────
say ""
say "설치가 끝났습니다."
say ""
say "  한 번 돌려보기:  ILSON_RUNNER_HOME=$ILSON_HOME $VENV_DIR/bin/python $APP_DIR/agent.py --once"
say "  계속 돌리기   :  ILSON_RUNNER_HOME=$ILSON_HOME $VENV_DIR/bin/python $APP_DIR/agent.py"
say ""
say "  기계가 꺼져 있는 동안의 일은 다시 켤 때 한 번에 만회합니다(캐치업)."
say "  24시간 켜 두려면 상시 가동 등록을 권합니다 — 안내: $ILSON_HOME/README.txt"

cat > "$ILSON_HOME/README.txt" <<EOF
일손 러너 — 상시 가동 등록

[macOS] ~/Library/LaunchAgents/com.ilson.runner.plist 를 만들고 아래를 넣습니다.
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.ilson.runner</string>
  <key>ProgramArguments</key>
  <array><string>$VENV_DIR/bin/python</string><string>$APP_DIR/agent.py</string></array>
  <key>EnvironmentVariables</key><dict><key>ILSON_RUNNER_HOME</key><string>$ILSON_HOME</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$ILSON_HOME/runner.log</string>
  <key>StandardErrorPath</key><string>$ILSON_HOME/runner.err</string>
</dict></plist>

  등록:   launchctl load ~/Library/LaunchAgents/com.ilson.runner.plist
  해제:   launchctl unload ~/Library/LaunchAgents/com.ilson.runner.plist

[Linux] ~/.config/systemd/user/ilson-runner.service 를 만들고 아래를 넣습니다.
[Unit]
Description=Ilson Runner
[Service]
Environment=ILSON_RUNNER_HOME=$ILSON_HOME
ExecStart=$VENV_DIR/bin/python $APP_DIR/agent.py
Restart=always
RestartSec=30
[Install]
WantedBy=default.target

  등록:   systemctl --user enable --now ilson-runner
  해제:   systemctl --user disable --now ilson-runner
  로그아웃해도 돌게: sudo loginctl enable-linger \$USER

되돌리기: 위 등록을 해제하고 rm -rf $ILSON_HOME
EOF

#!/usr/bin/env bash
# Merlin (daily change report) on macOS: install / test / status / uninstall.
#
#   bash scripts/merlin_macos.sh install     # set up and schedule 20:05 (send at 20:30) + 21:30 catch-up daily
#   bash scripts/merlin_macos.sh test        # preview now (no Telegram, nothing saved)
#   bash scripts/merlin_macos.sh send        # run now and send to Telegram
#   bash scripts/merlin_macos.sh status      # is it scheduled? last log lines
#   bash scripts/merlin_macos.sh uninstall   # remove the schedule (keeps data and .env)
#
# The AI runs through the Claude Code CLI signed in with your Claude subscription,
# so no Anthropic API key is needed.

set -euo pipefail

LABEL="com.merlin.change-report"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv-merlin"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$ROOT/logs"
ENV_FILE="$ROOT/.env"

say() { printf '%s\n' "$*"; }
fail() { say "오류: $*" >&2; exit 1; }

find_python() {
  local candidate
  for candidate in python3.12 python3.11 python3.13 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1 \
      && "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

find_claude() {
  local candidate
  if command -v claude >/dev/null 2>&1; then
    command -v claude
    return 0
  fi
  for candidate in "$HOME/.local/bin/claude" "$HOME/.claude/local/claude" /opt/homebrew/bin/claude /usr/local/bin/claude; do
    if [ -x "$candidate" ]; then
      say "$candidate"
      return 0
    fi
  done
  return 1
}

ensure_env_file() {
  if [ -f "$ENV_FILE" ]; then
    return 0
  fi
  cat > "$ENV_FILE" <<'TEMPLATE'
# 멀린 설정 파일. 등호(=) 뒤에 값을 붙여 넣고 저장하세요. 이 파일은 깃허브에 올라가지 않습니다.
DART_API_KEY=
ECOS_API_KEY=
EIA_API_KEY=
DATA_GO_KR_KEY=
KOSIS_API_KEY=
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=

# 노션 보관(선택). 비워 두면 노션 저장만 건너뜁니다. 페이지 주소는 링크 전체를 붙여 넣어도 됩니다.
NOTION_TOKEN=
NOTION_PARENT_PAGE_ID=

# --- 아래는 선택 사항입니다. 비워 두어도 멀린은 동작합니다. ---
# Claude 구독이 한도·로그인 문제로 막혔을 때만 쓰는 예비 경로(API 크레딧).
# 허비서가 쓰는 키를 함께 쓰려면 아래 두 줄 그대로 두세요(허비서 파일은 읽기만 합니다).
CHANGE_REPORT_API_KEY_FILE=~/.hermes/.env
CHANGE_REPORT_API_KEY_NAME=ANTHROPIC_HERMES_KEY
# 멀린이 한 달에 API로 쓸 수 있는 추정 금액 상한(달러). 0이면 API를 쓰지 않습니다.
CHANGE_REPORT_API_MONTHLY_CAP_USD=10
# 모델을 바꾸려면 아래 줄 앞의 #을 지우고 값을 고치세요.
# CHANGE_REPORT_ANALYSIS_MODEL=claude-opus-5-5
# CHANGE_REPORT_BIG_EVENT_MODEL=claude-fable-5-2
# JOKER_MODEL=
# 보조 모델(공시 숫자 후보 추출·그림자 판정). 기본은 꺼짐. 켜려면 기억·도구가 없는 모델 주소를 직접 넣으세요.
# 허비서 공용 통로(127.0.0.1:8642)는 허비서의 개인 기억에 섞이므로 쓰지 않습니다.
# HERMES_ENABLED=true
# HERMES_BASE_URL=
# HERMES_MODEL=
# HERMES_API_KEY_FILE=~/.hermes/.env
# HERMES_API_KEY_NAME=
TEMPLATE
  chmod 600 "$ENV_FILE"
  say "설정 파일을 만들었습니다: $ENV_FILE"
}

setup_python() {
  local python
  python="$(find_python)" || fail "Python 3.10 이상이 필요합니다. https://www.python.org/downloads/ 에서 설치한 뒤 다시 실행하세요."
  if [ ! -x "$VENV/bin/python" ]; then
    "$python" -m venv "$VENV"
  fi
  "$VENV/bin/python" -m pip install --quiet --upgrade pip
  "$VENV/bin/python" -m pip install --quiet -r "$ROOT/requirements-change-report.txt"
  # Browser for the PDF note. If the download fails, an installed Chrome is used instead.
  "$VENV/bin/python" -m playwright install chromium >/dev/null 2>&1 || true
}

write_plist() {
  local claude_bin="$1"
  mkdir -p "$(dirname "$PLIST")" "$LOG_DIR"
  cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VENV/bin/python</string>
    <string>$ROOT/scripts/kr_change_report.py</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$(dirname "$claude_bin"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>CHANGE_REPORT_CLAUDE_BIN</key><string>$claude_bin</string>
    <key>CHANGE_REPORT_LLM_BACKEND</key><string>claude_cli</string>
  </dict>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Hour</key><integer>20</integer><key>Minute</key><integer>5</integer></dict>
    <dict><key>Hour</key><integer>21</integer><key>Minute</key><integer>30</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$LOG_DIR/merlin.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/merlin.log</string>
</dict>
</plist>
PLIST_EOF
}

cmd_install() {
  [ "$(uname -s)" = "Darwin" ] || fail "이 스크립트는 맥(macOS)용입니다."
  local claude_bin
  claude_bin="$(find_claude)" || fail "Claude Code를 찾지 못했습니다. https://claude.com/claude-code 에서 설치하고 'claude' 를 한 번 실행해 로그인한 뒤 다시 시도하세요."
  say "1/4 파이썬 환경을 준비합니다 (처음에는 몇 분 걸립니다)"
  setup_python
  say "2/4 설정 파일을 확인합니다"
  ensure_env_file
  say "3/4 매일 20:05 실행을 등록합니다 (넥스트레이드 20:00 마감 뒤 분석, 20:30에 한 번 발송, 21:30은 못 보냈을 때만 다시 시도)"
  write_plist "$claude_bin"
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  say "4/4 완료"
  say ""
  say "다음 할 일"
  say "  1) $ENV_FILE 파일을 열어 키 4개를 채우세요:  open -e \"$ENV_FILE\""
  say "  2) 미리보기:  bash scripts/merlin_macos.sh test"
  say "  3) 실제 발송 시험:  bash scripts/merlin_macos.sh send"
}

cmd_run() {
  [ -x "$VENV/bin/python" ] || fail "먼저 설치하세요: bash scripts/merlin_macos.sh install"
  local claude_bin
  claude_bin="$(find_claude)" || fail "Claude Code를 찾지 못했습니다."
  cd "$ROOT"
  CHANGE_REPORT_CLAUDE_BIN="$claude_bin" CHANGE_REPORT_LLM_BACKEND="${CHANGE_REPORT_LLM_BACKEND:-claude_cli}" \
    "$VENV/bin/python" scripts/kr_change_report.py "$@"
}

cmd_status() {
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    say "예약 실행: 등록됨 (매일 20:05 시작, 20:30 발송, 21:30 재시도)"
  else
    say "예약 실행: 등록 안 됨"
  fi
  if [ -f "$LOG_DIR/merlin.log" ]; then
    say "--- 최근 기록 ---"
    tail -n 15 "$LOG_DIR/merlin.log"
  fi
}

cmd_uninstall() {
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  rm -f "$PLIST"
  say "예약 실행을 지웠습니다. 판정 기록(data/change_report)과 .env 파일은 그대로 있습니다."
}

case "${1:-}" in
  install) cmd_install ;;
  test) cmd_run --dry-run --force ;;
  send) cmd_run --force ;;
  status) cmd_status ;;
  uninstall) cmd_uninstall ;;
  *) say "사용법: bash scripts/merlin_macos.sh install | test | send | status | uninstall"; exit 2 ;;
esac

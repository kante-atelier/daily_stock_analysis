#!/usr/bin/env bash
# 멀린 백테스트(시험 항해) on macOS: schedule / run / status / uninstall.
#
#   bash scripts/merlin_backtest_macos.sh install [VAULT_GENERATED_DIR]  # every Tue-Sat 06:10: after the US close (06:00 KST in winter) and clear of the 03:30 롱룸 PDF indexing
#   bash scripts/merlin_backtest_macos.sh run                            # one voyage now
#   bash scripts/merlin_backtest_macos.sh status                         # scheduled? last voyage and log lines
#   bash scripts/merlin_backtest_macos.sh uninstall                      # remove the schedule (keeps data)
#
# A voyage refreshes prices, re-tests every technique (whole history, half-years, market states),
# reruns the US chip and era studies, records today's firings and rewrites the 멀린 테크놀로지 pages.
# No AI is called and nothing is sent. Needs the .venv-merlin made by scripts/merlin_macos.sh install.

set -euo pipefail

LABEL="com.merlin.backtest"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv-merlin"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$ROOT/logs"
DEFAULT_VAULT="$HOME/Vibe Coding/Dev/GIS/vault/해적단/wiki/_generated"

say() { printf '%s\n' "$*"; }
fail() { say "오류: $*" >&2; exit 1; }

xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

write_plist() {
  local vault="$1" out_args=""
  if [ -n "$vault" ]; then
    out_args="    <string>--out</string>
    <string>$(xml_escape "$vault")</string>"
  fi
  mkdir -p "$(dirname "$PLIST")" "$LOG_DIR"
  {
    cat <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml_escape "$VENV/bin/python")</string>
    <string>$(xml_escape "$ROOT/scripts/merlin_signal_lab.py")</string>
    <string>voyage</string>
$out_args
  </array>
  <key>WorkingDirectory</key><string>$(xml_escape "$ROOT")</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>StartCalendarInterval</key>
  <array>
PLIST_EOF
    for day in 2 3 4 5 6; do
      printf '    <dict><key>Weekday</key><integer>%s</integer><key>Hour</key><integer>6</integer><key>Minute</key><integer>10</integer></dict>\n' "$day"
    done
    cat <<PLIST_EOF
  </array>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$(xml_escape "$LOG_DIR/backtest.log")</string>
  <key>StandardErrorPath</key><string>$(xml_escape "$LOG_DIR/backtest.log")</string>
</dict>
</plist>
PLIST_EOF
  } > "$PLIST"
}

cmd_install() {
  [ "$(uname -s)" = "Darwin" ] || fail "이 스크립트는 맥(macOS)용입니다."
  [ -x "$VENV/bin/python" ] || fail "먼저 멀린을 설치하세요: bash scripts/merlin_macos.sh install"
  local vault="${1:-}"
  if [ -z "$vault" ] && [ -d "$DEFAULT_VAULT" ]; then
    vault="$DEFAULT_VAULT"
  fi
  write_plist "$vault"
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  say "시험 항해 예약 완료: 화~토 새벽 06:10 (미국 장 마감 뒤, 롱룸 03:30 색인과 겹치지 않게. 장이 열린 다음 날 새벽, 맥이 잠들어 있었으면 깨어날 때 실행)"
  if [ -n "$vault" ]; then
    say "볼트 쪽 갱신 위치: $vault/멀린 테크놀로지"
  else
    say "볼트 폴더를 찾지 못해 쪽은 data 폴더 안에만 씁니다."
  fi
}

cmd_run() {
  [ -x "$VENV/bin/python" ] || fail "먼저 멀린을 설치하세요: bash scripts/merlin_macos.sh install"
  local vault="${1:-}"
  if [ -z "$vault" ] && [ -d "$DEFAULT_VAULT" ]; then
    vault="$DEFAULT_VAULT"
  fi
  cd "$ROOT"
  if [ -n "$vault" ]; then
    "$VENV/bin/python" scripts/merlin_signal_lab.py voyage --out "$vault"
  else
    "$VENV/bin/python" scripts/merlin_signal_lab.py voyage
  fi
}

cmd_status() {
  if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
    say "시험 항해 예약: 등록됨 (화~토 06:10)"
  else
    say "시험 항해 예약: 등록 안 됨"
  fi
  local last="$ROOT/data/change_report/signal_lab/voyage.json"
  if [ -f "$last" ]; then
    say "--- 마지막 항해 ---"
    cat "$last"
  fi
  if [ -f "$LOG_DIR/backtest.log" ]; then
    say "--- 최근 기록 ---"
    tail -n 15 "$LOG_DIR/backtest.log"
  fi
}

cmd_uninstall() {
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  rm -f "$PLIST"
  say "시험 항해 예약을 지웠습니다. 시험 자료(data/change_report/signal_lab)는 그대로 있습니다."
}

case "${1:-}" in
  install) cmd_install "${2:-}" ;;
  run) cmd_run "${2:-}" ;;
  status) cmd_status ;;
  uninstall) cmd_uninstall ;;
  *) say "사용법: bash scripts/merlin_backtest_macos.sh install [볼트_generated_폴더] | run | status | uninstall"; exit 2 ;;
esac

#!/bin/bash
# 本機排程用：只更新 FinLab 資料（不跑選股、不發 Telegram/LINE/Email），
# 結束後以 macOS 系統通知回報結果。由 launchd 每日呼叫。

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR" || exit 1

mkdir -p logs
LOG="logs/scheduled_update.log"

PY="$PROJECT_DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

notify() {
    # $1 標題, $2 內容；字串經 argv 傳入，避免引號注入 AppleScript
    /usr/bin/osascript - "$1" "$2" <<'APPLESCRIPT'
on run argv
    display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"
end run
APPLESCRIPT
}

echo "========== $(date '+%Y-%m-%d %H:%M:%S') 開始 ==========" >> "$LOG"

RESULT="$("$PY" - <<'PYEOF' 2>>"$LOG"
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import daily_update
updated, errors = daily_update.update_data()
print(f"__RESULT__ {updated} {errors}")
PYEOF
)"
STATUS=$?
echo "result='$RESULT' exit=$STATUS" >> "$LOG"

read -r _ UPDATED ERRORS <<< "$(printf '%s\n' "$RESULT" | grep '^__RESULT__' | tail -1)"
NOW="$(date '+%m/%d %H:%M')"

if [ $STATUS -ne 0 ] || [ -z "$UPDATED" ] || [ "$ERRORS" = "-1" ]; then
    notify "台股資料更新失敗" "$NOW 更新程序出錯，請查看 logs/scheduled_update.log 與 update.log"
    exit 1
elif [ "$ERRORS" != "0" ]; then
    notify "台股資料更新部分失敗" "$NOW 成功 $UPDATED 項、失敗 $ERRORS 項，請查看 update.log"
    exit 1
else
    LATEST="$("$PY" -c "import pandas as pd; print(pd.read_pickle('price#收盤價.pickle').index[-1].date())" 2>>"$LOG")"
    launchctl kickstart -k gui/$(id -u)/com.stockapi.server 2>>"$LOG" || true
    notify "台股資料更新完成" "$NOW 成功更新 $UPDATED 項，資料最新日期 ${LATEST:-未知}"
fi

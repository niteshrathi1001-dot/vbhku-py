#!/usr/bin/env bash

# VBHK Utility Linux Background Worker Launcher

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
LOG_DIR="$CONFIG_HOME/vbhk-utility"

mkdir -p "$LOG_DIR"

exec > >(tee -a "$LOG_DIR/launcher.log") 2>&1

echo "----------------- VBHK UTILITY -------------------"
echo "Hotkeys are active and ready to use"
echo "GLOBAL HOTKEYS"
echo "--------------"
echo "Status: Enabled"

echo "Volume Up          Ctrl + Alt + Shift + Up"
echo "Volume Down        Ctrl + Alt + Shift + Down"
echo "Brightness Up      Ctrl + Alt + Shift + Page Up"
echo "Brightness Down    Ctrl + Alt + Shift + Page Down"
echo "Mute / Unmute      Ctrl + Alt + Shift + M"
echo ""
echo "Control vbhk utility using cli.py"
echo "For help run python3 cli.py -h or python cli.py -h"
echo ""
echo "Project: $PROJECT_DIR"

cd "$PROJECT_DIR" || exit 1

PYTHON_BIN="$(command -v python3)"

if [[ -z "$PYTHON_BIN" ]]; then
    echo "ERROR: Python 3 not found."
    exit 1
fi

echo ""
echo "[BACKGROUND WORKER INSTALLED]"

# Start the background worker.
"$PYTHON_BIN" "$PROJECT_DIR/cli.py" background start
START_RESULT=$?

# Check and display the worker status.
"$PYTHON_BIN" "$PROJECT_DIR/cli.py" background status
exit "$START_RESULT"

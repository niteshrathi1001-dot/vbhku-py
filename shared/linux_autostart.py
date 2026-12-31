"""XFCE/XDG autostart management for VBHK Utility."""

from __future__ import annotations

import os
from pathlib import Path


AUTOSTART_FILENAME = "vbhk-utility.desktop"


def _quote_desktop_exec_arg(value: str) -> str:
    """Quote one argument for a Desktop Entry Exec= command."""

    if "\n" in value or "\r" in value:
        raise ValueError("Desktop command arguments cannot contain newlines.")

    # Desktop Entry Exec uses its own quoting rules, not shell quoting.
    value = value.replace("\\", "\\\\")
    value = value.replace('"', '\\"')
    value = value.replace("`", "\\`")
    value = value.replace("$", "\\$")
    value = value.replace("%", "%%")

    return f'"{value}"'


def get_autostart_file() -> Path:
    """Return the current user's XDG autostart entry path."""

    config_home = Path(
        os.environ.get("XDG_CONFIG_HOME")
        or (Path.home() / ".config")
    ).expanduser()

    if not config_home.is_absolute():
        config_home = (Path.home() / config_home).resolve()

    return config_home / "autostart" / AUTOSTART_FILENAME


def ensure_launcher(project_root: Path) -> Path:
    """Return an existing launcher or create it if missing."""

    launcher = Path(project_root).resolve() / "run_vbhku.sh"

    if launcher.exists():

        if not launcher.is_file():
            raise RuntimeError(
                f"Launcher path exists but is not a file: {launcher}"
            )

        # Preserve existing content; only ensure executable permission.
        if not os.access(launcher, os.X_OK):
            launcher.chmod(
                launcher.stat().st_mode | 0o111
            )

        return launcher

    launcher_content = """#!/usr/bin/env bash

# VBHK Utility Linux Background Worker Launcher

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
LOG_DIR="$CONFIG_HOME/vbhk-utility"

mkdir -p "$LOG_DIR"

exec >> "$LOG_DIR/launcher.log" 2>&1

echo "------------------------------------------"
echo "VBHK Utility launcher: $(date)"
echo "Project: $PROJECT_DIR"

cd "$PROJECT_DIR" || exit 1

PYTHON_BIN="$(command -v python3)"

if [[ -z "$PYTHON_BIN" ]]; then
    echo "ERROR: Python 3 not found."
    exit 1
fi

exec "$PYTHON_BIN" "$PROJECT_DIR/cli.py" background start
"""

    try:
        # Exclusive creation prevents overwriting an existing launcher.
        with launcher.open("x", encoding="utf-8") as file:
            file.write(launcher_content)

        launcher.chmod(0o755)

    except FileExistsError:
        # Another process created it first. Reuse that file.
        if not launcher.is_file():
            raise RuntimeError("Launcher is not a regular file.")

    return launcher


def set_linux_autostart(
    enabled: bool,
    *,
    project_root: Path,
) -> Path:

    desktop_file = get_autostart_file()

    if not enabled:
        desktop_file.unlink(missing_ok=True)
        return desktop_file

    # Reuse the launcher if it already exists.
    run_script = ensure_launcher(project_root)

    exec_command = _quote_desktop_exec_arg(str(run_script))

    desktop_content = (
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=VBHK Utility Background Worker\n"
        "Comment=Start VBHK Utility at login\n"
        f"Exec={exec_command}\n"
        "Terminal=false\n"
        "StartupNotify=false\n"
    )

    desktop_file.parent.mkdir(parents=True, exist_ok=True)

    temporary_file = desktop_file.with_name(
        f".{AUTOSTART_FILENAME}.{os.getpid()}.tmp"
    )

    try:
        temporary_file.write_text(
            desktop_content,
            encoding="utf-8",
        )

        temporary_file.chmod(0o644)
        os.replace(temporary_file, desktop_file)

    except OSError:
        temporary_file.unlink(missing_ok=True)
        raise

    return desktop_file

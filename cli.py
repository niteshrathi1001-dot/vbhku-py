"""Linux CLI Control Center for vbhk_utility.

Run from the project root during development:
    python3 cli.py --help
    python3 cli.py status
    python3 cli.py volume up
    python3 cli.py brightness down
    python3 cli.py settings
    python3 cli.py settings set volume_step 2

This CLI is Linux-only. Platform-specific hardware operations are provided by
shared.controls, which selects the implementation for the current OS.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from shared.linux_autostart import set_linux_autostart

# Make imports work even when the CLI is launched outside the project root.
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if not sys.platform.startswith("linux"):
    raise SystemExit("vbhku is the Linux CLI Control Center and only runs on Linux.")

try:
    from shared.controls import (
        execute_action,
        get_brightness,
        get_volume,
    )
    from shared.settings import (
        APP_DATA_DIR,
        CONFIG_FILE,
        DEFAULT_SETTINGS,
        LOG_FILE,
        load_settings,
        save_settings,
    )
except ImportError as exc:
    raise SystemExit(
        "Could not load vbhk_utility modules. Check that shared/controls.py, "
        "shared/settings.py, and backends/linux/ are present.\n"
        f"Import details: {exc}"
    ) from exc


SETTING_RULES: dict[str, tuple[int, int]] = {
    "volume_min": (0, 100),
    "volume_max": (0, 100),
    "volume_step": (1, 100),
    # 25% is the confirmed lower safe limit for the current Acer V193HQL.
    "brightness_min": (25, 100),
    "brightness_max": (25, 100),
    "brightness_step": (1, 100),
    "osd_duration_ms": (100, 30000),
    "hotkey_repeat_delay_ms": (100, 2000),
    "hotkey_repeat_interval_ms": (60, 1000),
}

HOTKEY_SETTINGS = {
    "hotkey_volume_up",
    "hotkey_volume_down",
    "hotkey_brightness_up",
    "hotkey_brightness_down",
    "hotkey_mute",
}

ACTIONS: dict[tuple[str, str], str] = {
    ("volume", "up"): "volume_up",
    ("volume", "down"): "volume_down",
    ("volume", "mute"): "mute",
    ("brightness", "up"): "brightness_up",
    ("brightness", "down"): "brightness_down",
}


def _print_settings(settings: dict[str, Any]) -> None:
    print(f"Settings file: {CONFIG_FILE}")
    print("\nVolume")
    print(f"  Minimum: {settings.get('volume_min', 0)}%")
    print(f"  Maximum: {settings.get('volume_max', 100)}%")
    print(f"  Step:    {settings.get('volume_step', 1)}%")
    print("\nBrightness")
    print(f"  Minimum: {settings.get('brightness_min', 25)}%")
    print(f"  Maximum: {settings.get('brightness_max', 100)}%")
    print(f"  Step:    {settings.get('brightness_step', 1)}%")
    print("\nGeneral")
    print(f"  Background enabled: {settings.get('background_enabled', True)}")
    print(f"  Start with Linux:   {settings.get('start_with_linux', False)}")
    print(f"  OSD enabled:        {settings.get('osd_enabled', True)}")
    print(f"  OSD duration:       {settings.get('osd_duration_ms', 1450)} ms")
    print(f"  Hotkeys enabled:    {settings.get('hotkeys_enabled', True)}")
    print(f"  Repeat delay:       {settings.get('hotkey_repeat_delay_ms', 400)} ms")
    print(f"  Repeat interval:    {settings.get('hotkey_repeat_interval_ms', 140)} ms")
    print("\nGlobal hotkeys")
    for setting_name in sorted(HOTKEY_SETTINGS):
        label = setting_name.replace("hotkey_", "").replace("_", " ").title()
        print(f"  {label:20} {settings.get(setting_name, '')}")


def _show_status() -> int:
    failures: list[str] = []

    print("VBHK Utility — Linux Control Center")
    print("-----------------------------------")

    try:
        print(f"Volume:     {get_volume()}%")
    except Exception as exc:
        failures.append(f"Volume: {exc}")
        print("Volume:     unavailable")

    try:
        print(f"Brightness: {get_brightness()}%")
    except Exception as exc:
        failures.append(f"Brightness: {exc}")
        print("Brightness: unavailable")

    print(f"Settings:   {CONFIG_FILE}")

    if failures:
        print("\nProblems detected:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    return 0


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"true", "yes", "on", "1", "enabled"}:
        return True
    if normalized in {"false", "no", "off", "0", "disabled"}:
        return False
    raise ValueError("Use true/false, yes/no, on/off, or 1/0.")


def _reload_running_worker() -> None:
    """Ask an already-running Linux worker to reload the saved settings."""
    socket_path = APP_DATA_DIR / "background.sock"
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    try:
        # A reload now applies volume and DDC/CI brightness limits before
        # replying, so allow enough time for monitor communication.
        client.settimeout(15.0)
        client.connect(str(socket_path))
        client.sendall(b'{"command":"reload_settings"}\n')

        response_data = bytearray()
        while b"\n" not in response_data and len(response_data) < 4096:
            chunk = client.recv(1024)
            if not chunk:
                break
            response_data.extend(chunk)

        response_line = bytes(response_data).split(b"\n", 1)[0]
        if not response_line:
            print(
                "Warning: the background worker did not respond to the settings reload.",
                file=sys.stderr,
            )
            return

        response = json.loads(response_line.decode("utf-8"))
        if response.get("ok") and response.get("state") == "reloaded":
            if response.get("enforced", True):
                print("Background worker settings reloaded and limits applied.")
            else:
                print(
                    "Background worker settings reloaded, but an enforcement operation failed:",
                    file=sys.stderr,
                )
                for detail in response.get("enforcement_errors", []):
                    print(f"  - {detail}", file=sys.stderr)
        elif response.get("ok") and response.get("state") == "stopping":
            print("Background worker is stopping because background_enabled is false.")
        else:
            print(
                f"Warning: background worker did not confirm reload: {response}",
                file=sys.stderr,
            )

    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        # Saving settings must still succeed when the worker is not running.
        if isinstance(exc, FileNotFoundError) or isinstance(
            exc, ConnectionRefusedError
        ):
            print(
                "Background worker is not running; it will load these settings when started."
            )
        else:
            print(
                f"Warning: could not notify the background worker to reload settings: {exc}",
                file=sys.stderr,
            )
    finally:
        client.close()


WORKER_SOCKET = APP_DATA_DIR / "background.sock"
WORKER_SCRIPT = PROJECT_ROOT / "background" / "vbhku_bgwrkr_linux.py"


def _worker_request(command: str, timeout: float = 1.5) -> dict[str, Any] | None:
    """Send one newline-delimited JSON command to the local worker."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(timeout)
        client.connect(str(WORKER_SOCKET))
        payload = json.dumps({"command": command}).encode("utf-8") + b"\n"
        client.sendall(payload)

        response_data = bytearray()
        while b"\n" not in response_data and len(response_data) < 4096:
            chunk = client.recv(1024)
            if not chunk:
                break
            response_data.extend(chunk)

        response_line = bytes(response_data).split(b"\n", 1)[0]
        if not response_line:
            return None
        response = json.loads(response_line.decode("utf-8"))
        return response if isinstance(response, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    finally:
        client.close()


def _worker_is_running() -> bool:
    response = _worker_request("ping")
    return bool(response and response.get("ok") and response.get("state") == "running")


def _wait_for_worker_stop(timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _worker_is_running():
            return True
        time.sleep(0.1)
    return not _worker_is_running()


def _background_status() -> int:
    if _worker_is_running():
        print("Background worker: running")
        print(f"IPC socket:         {WORKER_SOCKET}")
        return 0

    print("Background worker: not running")
    return 1


def _background_start() -> int:
    if _worker_is_running():
        print("Background worker is already running.")
        return 0

    settings = load_settings()
    if not bool(settings.get("background_enabled", True)):
        print(
            "Background worker is disabled. Enable it with:\n"
            "  python3 cli.py settings set background_enabled true",
            file=sys.stderr,
        )
        return 1

    if not WORKER_SCRIPT.is_file():
        print(f"Background worker script not found: {WORKER_SCRIPT}", file=sys.stderr)
        return 1

    try:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        # Keep startup errors and unexpected tracebacks in the application log.
        with LOG_FILE.open("a", encoding="utf-8") as worker_log:
            process = subprocess.Popen(
                [sys.executable, str(WORKER_SCRIPT)],
                cwd=str(PROJECT_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=worker_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
    except OSError as exc:
        print(f"Could not start background worker: {exc}", file=sys.stderr)
        return 1

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if _worker_is_running():
            print(f"Background worker started (PID {process.pid}).")
            return 0
        return_code = process.poll()
        if return_code is not None:
            print(
                f"Background worker exited during startup (exit code {return_code}). "
                f"Check the log: {LOG_FILE}",
                file=sys.stderr,
            )
            return 1
        time.sleep(0.1)

    print(
        "Background worker did not become ready within 5 seconds. "
        f"Check the log: {LOG_FILE}",
        file=sys.stderr,
    )
    return 1


def _background_stop() -> int:
    response = _worker_request("shutdown")
    if response is None:
        print("Background worker is not running.")
        return 0

    if not response.get("ok") or response.get("state") != "stopping":
        print(f"Worker did not confirm shutdown: {response}", file=sys.stderr)
        return 1

    if _wait_for_worker_stop():
        print("Background worker stopped.")
        return 0

    print(
        "Shutdown was requested, but the worker is still responding.", file=sys.stderr
    )
    return 1


def _background_restart() -> int:
    if _worker_is_running():
        result = _background_stop()
        if result != 0:
            return result
    return _background_start()


def _background_command(action: str) -> int:
    if action == "start":
        return _background_start()
    if action == "stop":
        return _background_stop()
    if action == "restart":
        return _background_restart()
    return _background_status()


def _normalise_hotkey(raw_value: str) -> str:
    """Validate a global hotkey shortcut."""

    value = raw_value.strip().lower().replace(" ", "")

    parts = [
        part.strip().replace("<", "").replace(">", "") for part in value.split("+")
    ]

    aliases = {
        "control": "ctrl",
        "win": "super",
        "meta": "super",
        "pageup": "page_up",
        "pagedown": "page_down",
    }

    parts = [aliases.get(part, part) for part in parts]

    modifiers = {"ctrl", "alt", "shift", "super"}

    special_keys = {
        "up",
        "down",
        "left",
        "right",
        "page_up",
        "page_down",
        "home",
        "end",
        "insert",
        "delete",
        "space",
        "tab",
        "enter",
        "esc",
    }

    if len(parts) < 2 or len(set(parts)) != len(parts):
        raise ValueError("Use a shortcut such as ctrl+alt+shift+up.")

    modifier_parts = [part for part in parts if part in modifiers]

    normal_parts = [part for part in parts if part not in modifiers]

    if not modifier_parts or len(normal_parts) != 1:
        raise ValueError("A hotkey must contain modifiers and exactly one key.")

    key = normal_parts[0]

    valid_key = (
        key in special_keys
        or bool(re.fullmatch(r"[a-z0-9]", key))
        or bool(re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", key))
    )

    if not valid_key:
        raise ValueError(f"Unsupported hotkey key: {key}")

    return "+".join(parts)


def _set_setting(name: str, raw_value: str) -> int:
    name = name.strip().replace("-", "_")
    defaults = DEFAULT_SETTINGS

    if name not in defaults:
        supported = ", ".join(sorted(defaults))
        print(
            f"Unknown setting: {name}\nSupported settings: {supported}", file=sys.stderr
        )
        return 2

    try:
        # Infer boolean settings from their default value. This automatically
        # supports platform-specific flags such as start_with_linux without
        # maintaining a second list that can become out of sync.
        if isinstance(defaults[name], bool):
            value: Any = _parse_bool(raw_value)

        elif name in HOTKEY_SETTINGS:
            value = _normalise_hotkey(raw_value)

        elif name in SETTING_RULES:
            value = int(raw_value)
            minimum, maximum = SETTING_RULES[name]
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}.")
        else:
            raise ValueError(
                f"Setting '{name}' cannot be changed through this command yet."
            )

        settings = load_settings()
        previous_value = settings.get(name, defaults[name])
        settings[name] = value

        if name == "volume_min" and value > int(settings.get("volume_max", 100)):
            raise ValueError("volume_min cannot be greater than volume_max.")
        if name == "volume_max" and value < int(settings.get("volume_min", 0)):
            raise ValueError("volume_max cannot be lower than volume_min.")
        if name == "brightness_min" and value > int(
            settings.get("brightness_max", 100)
        ):
            raise ValueError("brightness_min cannot be greater than brightness_max.")
        if name == "brightness_max" and value < int(settings.get("brightness_min", 25)):
            raise ValueError("brightness_max cannot be lower than brightness_min.")

    except (TypeError, ValueError) as exc:
        print(f"Invalid setting value: {exc}", file=sys.stderr)
        return 2

    if not save_settings(settings):
        print("Could not save settings.", file=sys.stderr)
        return 1

    # Startup preference is handled separately from live worker settings.
    if name == "start_with_linux":

        try:
            autostart_file = set_linux_autostart(
                bool(value),
                project_root=PROJECT_ROOT,
            )

        except (OSError, ValueError) as exc:

            # Restore the previous setting if autostart registration fails.
            settings[name] = previous_value

            if not save_settings(settings):
                print(
                    "Warning: could not restore the previous setting.",
                    file=sys.stderr,
                )

            print(
                f"Could not update XFCE autostart: {exc}",
                file=sys.stderr,
            )

            return 1

        print(f"Updated {name} = {value}")

        if value:
            print(f"XFCE autostart enabled: {autostart_file}")
        else:
            print("XFCE autostart disabled. Entry removed.")

        return 0


    print(f"Updated {name} = {value}")

    _reload_running_worker()

    return 0


def _reset_settings() -> int:
    settings = DEFAULT_SETTINGS.copy()
    if not save_settings(settings):
        print("Could not reset settings.", file=sys.stderr)
        return 1

    print(f"Settings restored to defaults: {CONFIG_FILE}")
    _reload_running_worker()

    try:
        set_linux_autostart(
            False,
            project_root=PROJECT_ROOT,
        )

    except OSError as exc:
        print(
            f"Warning: could not remove XFCE autostart entry: {exc}",
            file=sys.stderr,
        )
        return 1

    return 0


def _doctor() -> int:
    required = ("pactl", "ddcutil")
    optional = ("notify-send", "brightnessctl")
    missing_required: list[str] = []

    print("VBHK Utility — Linux environment check")
    print("--------------------------------------")
    for command in required:
        found = shutil.which(command)
        state = f"found: {found}" if found else "MISSING"
        print(f"{command:14} {state}")
        if not found:
            missing_required.append(command)

    for command in optional:
        found = shutil.which(command)
        state = f"found: {found}" if found else "not installed (optional)"
        print(f"{command:14} {state}")

    try:
        import pynput  # noqa: F401

        print(f"{'pynput':14} available (global keyboard shortcuts)")
    except ImportError:
        print(f"{'pynput':14} MISSING (install python3-pynput for hotkeys)")

    try:
        info = subprocess.run(
            ["pactl", "info"], capture_output=True, text=True, check=True, timeout=8
        ).stdout
        server = next(
            (
                line.split(":", 1)[1].strip()
                for line in info.splitlines()
                if line.startswith("Server Name:")
            ),
            "unknown",
        )
        print(f"{'Audio server':14} {server}")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"{'Audio server':14} unavailable: {exc}")
        missing_required.append("working pactl audio server")

    try:
        print(
            f"{'Display session':14} {__import__('os').environ.get('XDG_SESSION_TYPE', 'unknown')}"
        )
        print(
            f"{'Desktop':14} {__import__('os').environ.get('XDG_CURRENT_DESKTOP', 'unknown')}"
        )
    except Exception:
        pass

    if missing_required:
        print(
            "\nRequired components are missing or unavailable: "
            + ", ".join(missing_required)
        )
        return 1

    print("\nRequired command-line dependencies are available.")
    return 0

def _format_hotkey(shortcut: str) -> str:
    """Format a stored shortcut for CLI help display."""

    labels = {
        "ctrl": "Ctrl",
        "alt": "Alt",
        "shift": "Shift",
        "super": "Super",
        "page_up": "Page Up",
        "page_down": "Page Down",
        "up": "Up",
        "down": "Down",
        "left": "Left",
        "right": "Right",
        "space": "Space",
        "enter": "Enter",
        "esc": "Esc",
        "tab": "Tab",
    }

    return " + ".join(
        labels.get(part, part.upper() if len(part) == 1 else part.title())
        for part in shortcut.split("+")
    )


def _build_help_epilog() -> str:
    """Build CLI help text using the current hotkey settings."""

    settings = load_settings()

    hotkeys = [
        ("Volume Up", "hotkey_volume_up", "ctrl+alt+shift+up"),
        ("Volume Down", "hotkey_volume_down", "ctrl+alt+shift+down"),
        ("Brightness Up", "hotkey_brightness_up", "ctrl+alt+shift+page_up"),
        ("Brightness Down", "hotkey_brightness_down", "ctrl+alt+shift+page_down"),
        ("Mute / Unmute", "hotkey_mute", "ctrl+alt+shift+m"),
    ]

    lines = [
        "Examples:",
        "  python3 cli.py volume up",
        "  python3 cli.py brightness down",
        "  python3 cli.py background status",
        "  python3 cli.py settings",
        "",
        "GLOBAL HOTKEYS",
        "--------------",
        f"  Status: {'Enabled' if settings.get('hotkeys_enabled', True) else 'Disabled'}",
        "",
    ]

    for label, setting, default in hotkeys:
        shortcut = settings.get(setting, default)
        formatted = _format_hotkey(str(shortcut))
        lines.append(f"  {label:<18} {formatted}")

    lines.extend([
        "",
        "HOLD-TO-REPEAT",
        "--------------",
        f"  Initial delay:  {settings.get('hotkey_repeat_delay_ms', 400)} ms",
        f"  Repeat interval: {settings.get('hotkey_repeat_interval_ms', 140)} ms",
        "",
        "Hold a volume or brightness shortcut to repeat the action.",
        "Mute is a single-press toggle.",
    ])

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="Linux CLI Control Center for volume and monitor brightness.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_build_help_epilog(),
    )
    subparsers = parser.add_subparsers(dest="command")

    volume_parser = subparsers.add_parser("volume", help="Control master audio volume")
    volume_parser.add_argument(
        "action",
        nargs="?",
        choices=("up", "down", "mute", "status"),
        default="status",
        help="Action to perform (default: status)",
    )

    brightness_parser = subparsers.add_parser(
        "brightness", help="Control external-monitor brightness"
    )
    brightness_parser.add_argument(
        "action",
        nargs="?",
        choices=("up", "down", "status"),
        default="status",
        help="Action to perform (default: status)",
    )

    subparsers.add_parser("status", help="Show current volume and brightness")

    background_parser = subparsers.add_parser(
        "background", help="Manage the Linux background worker"
    )
    background_parser.add_argument(
        "action",
        nargs="?",
        choices=("start", "status", "stop", "restart"),
        default="status",
        help="Worker action (default: status)",
    )
    subparsers.add_parser("doctor", help="Check Linux dependencies and desktop session")

    settings_parser = subparsers.add_parser("settings", help="View or modify settings")
    settings_subparsers = settings_parser.add_subparsers(dest="settings_action")
    settings_subparsers.add_parser("show", help="Show current settings")
    set_parser = settings_subparsers.add_parser("set", help="Change one setting")
    set_parser.add_argument("name", help="Setting name, e.g. volume_step")
    set_parser.add_argument("value", help="New value")
    settings_subparsers.add_parser("reset", help="Restore default Linux settings")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    if args.command == "doctor":
        return _doctor()

    if args.command == "status":
        return _show_status()

    if args.command == "background":
        return _background_command(args.action)

    if args.command == "settings":
        if args.settings_action == "set":
            return _set_setting(args.name, args.value)
        if args.settings_action == "reset":
            return _reset_settings()
        _print_settings(load_settings())
        return 0

    if args.command in {"volume", "brightness"}:
        if args.action == "status":
            try:
                if args.command == "volume":
                    print(f"Volume: {get_volume()}%")
                else:
                    print(f"Brightness: {get_brightness()}%")
                return 0
            except Exception as exc:
                print(f"Could not read {args.command}: {exc}", file=sys.stderr)
                return 1

        action = ACTIONS[(args.command, args.action)]
        try:
            print(execute_action(action, load_settings()))
            return 0
        except Exception as exc:
            print(
                f"{args.command.capitalize()} operation failed: {exc}", file=sys.stderr
            )
            return 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

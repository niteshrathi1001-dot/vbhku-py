"""Linux background worker for vbhk_utility.

Run from the project root on Linux:
    python3 background/linux_worker.py

This first Linux worker stage provides:
- independent background range enforcement;
- shared settings reload;
- single-instance protection;
- local Unix-socket IPC for ping, reload_settings and shutdown;
- graceful SIGINT/SIGTERM handling.

Global hotkeys and OSD notifications will be integrated in later stages.
"""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# Ensure imports work when this file is launched directly from the project root.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if not sys.platform.startswith("linux"):
    raise SystemExit("The Linux background worker can only run on Linux.")

from background.linux_hotkeys import HotkeyController, NotificationOSD
from shared.controls import (
    enforce_brightness_range,
    enforce_volume_range,
    execute_action,
    get_brightness,
    get_volume,
)
from shared.settings import APP_DATA_DIR, LOG_FILE, load_settings

APP_NAME = "VBHK Utility Linux Background"
VOLUME_INTERVAL_SECONDS = 0.25
BRIGHTNESS_INTERVAL_SECONDS = 2.0
ERROR_LOG_INTERVAL_SECONDS = 30.0
SOCKET_FILE = APP_DATA_DIR / "background.sock"


class LinuxBackgroundWorker:
    """Run range enforcement and accept local control-center commands."""

    def __init__(self) -> None:
        self.settings = load_settings()
        self.stop_event = threading.Event()
        self.server: socket.socket | None = None
        self._last_error_log = {"volume": 0.0, "brightness": 0.0}
        self._next_volume_check = 0.0
        self._next_brightness_check = 0.0
        self.hotkeys: HotkeyController | None = None
        self._hotkey_config_signature = None
        self.osd = NotificationOSD(self.log)

    @staticmethod
    def log(message: str) -> None:
        try:
            APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            with LOG_FILE.open("a", encoding="utf-8") as log_file:
                log_file.write(f"[{timestamp}] [Linux Background] {message}\n")
        except OSError:
            pass

    def _log_error_if_due(self, category: str, exc: Exception) -> None:
        now = time.monotonic()
        previous = self._last_error_log[category]
        if now - previous >= ERROR_LOG_INTERVAL_SECONDS:
            self._last_error_log[category] = now
            self.log(f"Global {category} range enforcement failed: {exc}")

    def _prepare_socket(self) -> None:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)

        # If another worker owns the socket, do not disturb it.
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.5)
            probe.connect(str(SOCKET_FILE))
            probe.sendall(b'{"command":"ping"}\n')
            response = probe.recv(1024)
            if b'"state":"running"' in response:
                raise RuntimeError("Another Linux background worker is already running.")
        except RuntimeError:
            raise
        except OSError:
            # No live server is listening; remove a stale socket below.
            pass
        finally:
            probe.close()

        try:
            SOCKET_FILE.unlink(missing_ok=True)
        except OSError as exc:
            raise RuntimeError(f"Cannot remove stale worker socket: {exc}") from exc

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(SOCKET_FILE))
            os.chmod(SOCKET_FILE, 0o600)
            server.listen(5)
            server.settimeout(0.05)
        except Exception:
            server.close()
            SOCKET_FILE.unlink(missing_ok=True)
            raise

        self.server = server
        self.log(f"Local worker IPC listening at {SOCKET_FILE}.")

    def _handle_client(self, client: socket.socket) -> None:
        try:
            client.settimeout(1.0)
            chunks = bytearray()
            while b"\n" not in chunks and len(chunks) < 65536:
                part = client.recv(4096)
                if not part:
                    break
                chunks.extend(part)

            raw_line = bytes(chunks).split(b"\n", 1)[0]
            request = json.loads(raw_line.decode("utf-8")) if raw_line else {}
            command = request.get("command") if isinstance(request, dict) else None

            if command == "ping":
                response = {"ok": True, "state": "running"}
            elif command == "reload_settings":
                self.settings = load_settings()
                self._next_volume_check = 0.0
                self._next_brightness_check = 0.0
                self.log("Settings reloaded from shared settings.json.")

                if not bool(self.settings.get("background_enabled", True)):
                    self._stop_hotkeys()
                    response = {
                        "ok": True,
                        "state": "stopping"
                    }
                    self._send_response(client, response)
                    self.stop_event.set()
                    return
                self._configure_hotkeys()

                # Keep your existing enforcement and response code here.
            elif command == "shutdown":
                response = {"ok": True, "state": "stopping"}
                self._send_response(client, response)
                self.stop_event.set()
                return
            else:
                response = {"ok": False, "error": "unknown_command"}

            self._send_response(client, response)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.log(f"Worker IPC request failed: {exc}")
            try:
                self._send_response(client, {"ok": False, "error": str(exc)})
            except OSError:
                pass
        finally:
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _send_response(client: socket.socket, response: dict[str, Any]) -> None:
        client.sendall((json.dumps(response) + "\n").encode("utf-8"))

    def _process_ipc(self) -> None:
        if self.server is None:
            return
        try:
            client, _address = self.server.accept()
        except socket.timeout:
            return
        except OSError as exc:
            if not self.stop_event.is_set():
                self.log(f"Worker IPC accept failed: {exc}")
            return
        self._handle_client(client)

    def _configure_hotkeys(self) -> None:
        """Start, stop or refresh global shortcuts."""

        setting_names = (
            "hotkeys_enabled",
            "hotkey_volume_up",
            "hotkey_volume_down",
            "hotkey_brightness_up",
            "hotkey_brightness_down",
            "hotkey_mute",
            "hotkey_repeat_delay_ms",
            "hotkey_repeat_interval_ms",
        )

        signature = tuple(
            self.settings.get(name)
            for name in setting_names
        )

        if signature == self._hotkey_config_signature:
            return

        self._stop_hotkeys()

        self._hotkey_config_signature = signature

        if not bool(self.settings.get("hotkeys_enabled", True)):

            self.log("Global hotkeys are disabled in settings.")
            return

        try:

            controller = HotkeyController(self.settings)

            controller.start()

            self.hotkeys = controller

            descriptions = ", ".join(
                f"{action}={'+'.join(sorted(chord))}"
                for action, chord in controller.bindings.items()
            )

            self.log(
                f"Global hotkeys started: {descriptions}."
            )

        except Exception as exc:

            self.hotkeys = None

            self.log(
                f"Global hotkeys could not be started: {exc}"
            )


    def _stop_hotkeys(self) -> None:
        """Stop the current global keyboard listener."""

        controller = self.hotkeys

        self.hotkeys = None

        if controller is not None:

            controller.stop()

            self.log("Global hotkey listener stopped.")


    @staticmethod
    def _volume_icon(percent: int) -> str:

        if percent <= 0:
            return "audio-volume-muted"

        if percent < 34:
            return "audio-volume-low"

        if percent < 67:
            return "audio-volume-medium"

        return "audio-volume-high"


    def _perform_hotkey_action(self, action: str) -> None:
        """Execute an action and display its OSD."""

        try:

            result = execute_action(action, self.settings)

            match = re.search(r"(\d{1,3})%", result)

            # Mute is a toggle, so show its state rather than its volume level.
            if (
                action == "mute"
                and "muted" in result.lower()
                and "unmuted" not in result.lower()
            ):

                self.osd.show(
                    "volume",
                    "Volume",
                    "Muted",
                    "audio-volume-muted",
                    self.settings,
                )

                return

            if action.startswith("volume_") or action == "mute":

                percent = (
                    int(match.group(1))
                    if match
                    else get_volume()
                )

                self.osd.show(
                    "volume",
                    "Volume",
                    f"{percent}%",
                    self._volume_icon(percent),
                    self.settings,
                )

            else:

                percent = (
                    int(match.group(1))
                    if match
                    else get_brightness()
                )

                self.osd.show(
                    "brightness",
                    "Brightness",
                    f"{percent}%",
                    "display-brightness",
                    self.settings,
                )

        except Exception as exc:

            self.log(
                f"Global hotkey action '{action}' failed: {exc}"
            )


    def _process_hotkeys(self) -> None:
        """Process pending keyboard actions."""

        if self.hotkeys is None:
            return

        try:

            for action in self.hotkeys.poll_actions():

                self._perform_hotkey_action(action)

        except Exception as exc:

            self.log(
                f"Global hotkey event processing failed: {exc}"
            )

            self._stop_hotkeys()

    def _enforce_ranges(self) -> list[str]:
        """Apply due volume/brightness limits and return any errors."""
        now = time.monotonic()
        errors: list[str] = []

        if now >= self._next_volume_check:
            self._next_volume_check = now + VOLUME_INTERVAL_SECONDS
            try:
                corrected = enforce_volume_range(self.settings)
                if corrected is not None:
                    self.log(
                        "Master volume was outside the configured range; "
                        f"corrected to {corrected}%."
                    )
            except Exception as exc:
                self._log_error_if_due("volume", exc)
                errors.append(f"volume enforcement failed: {exc}")

        if now >= self._next_brightness_check:
            self._next_brightness_check = now + BRIGHTNESS_INTERVAL_SECONDS
            try:
                corrections = enforce_brightness_range(self.settings)
                for detail in corrections:
                    self.log(f"Monitor brightness range enforcement: {detail}")
            except Exception as exc:
                self._log_error_if_due("brightness", exc)
                errors.append(f"brightness enforcement failed: {exc}")

        return errors

    def run(self) -> int:
        if not bool(self.settings.get("background_enabled", True)):
            self.log("Worker not started because background_enabled is false.")
            return 0

        self._prepare_socket()

        self.log(
            "Linux background worker started: master volume every "
            f"{VOLUME_INTERVAL_SECONDS:.2f}s; monitor brightness every "
            f"{BRIGHTNESS_INTERVAL_SECONDS:.1f}s."
        )

        self._configure_hotkeys()

        try:
            while not self.stop_event.is_set():

                if not bool(self.settings.get("background_enabled", True)):
                    self.log("background_enabled is false; stopping worker.")
                    break

                # Process incoming IPC requests.
                self._process_ipc()

                if self.stop_event.is_set():
                    break

                # Process global keyboard shortcuts.
                self._process_hotkeys()

                # Enforce volume and brightness limits.
                self._enforce_ranges()

                # Prevent unnecessary CPU usage.
                self.stop_event.wait(0.02)

        finally:
            self.close()

        return 0

    def close(self) -> None:
        self.stop_event.set()
        self._stop_hotkeys()
        if self.server is not None:
            try:
                self.server.close()
            except OSError:
                pass
            self.server = None
        try:
            SOCKET_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        self.log("Linux background worker stopped; IPC socket released.")


def main() -> int:
    worker = LinuxBackgroundWorker()

    def request_stop(_signum: int, _frame: Any) -> None:
        worker.stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        return worker.run()
    except RuntimeError as exc:
        worker.log(str(exc))
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        worker.log(f"Fatal worker error: {exc}")
        print(f"Fatal worker error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

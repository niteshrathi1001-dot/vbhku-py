"""
Standalone background engine for Windows Volume & Brightness control.

The process reads shared/settings.json (through shared.settings), registers
Win32 global hotkeys, applies Core Audio/DDC-CCI actions and displays a Qt OSD.
It exposes a local IPC endpoint for the Control Center:
    {"command":"reload_settings"}
    {"command":"shutdown"}
    {"command":"ping"}
"""

from __future__ import annotations
import ctypes
import json
import os
import queue
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from datetime import datetime

# When run as `py background/vbhku_bgwrkr.py`, the project root is not automatically
# on sys.path. Add it so `shared` can be imported. PyInstaller bundles `shared`
# as Python modules when this entry point is built from the project root.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if os.name != "nt":
    raise SystemExit("Vbkhu Background runs on Windows only.")

from PySide6.QtCore import Qt, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)
from shared.settings import APP_DATA_DIR, LOG_FILE, load_settings
from shared import controls
from shared.controls import execute_action

# ---------------------------------------------------------------------------
# Logging and shared runtime state
# ---------------------------------------------------------------------------

APP_NAME = "vbhku_bgwrkr"
BACKGROUND_SERVER_NAME = "vbhku_bg_v1.7.0"


def log_message(message: str) -> None:
    try:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        with LOG_FILE.open("a", encoding="utf-8") as log_file:
            log_file.write(f"[{timestamp}] [Background] {message}\n")
    except OSError:
        pass


CURRENT_SETTINGS = load_settings()
UI_EVENTS: queue.Queue[tuple[str, object]] = queue.Queue()
HOTKEY_THREAD_ID = 0
HOTKEY_READY = threading.Event()


# ---------------------------------------------------------------------------
# Win32 global hotkeys
# ---------------------------------------------------------------------------

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

REPEAT_MODIFIERS = MOD_CONTROL | MOD_ALT
ONESHOT_MODIFIERS = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT

VK_UP = 0x26
VK_DOWN = 0x28
VK_M = 0x4D
VK_Q = 0x51

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

HOTKEYS = {
    1: (REPEAT_MODIFIERS, VK_UP, "volume_up"),
    2: (REPEAT_MODIFIERS, VK_DOWN, "volume_down"),
    3: (ONESHOT_MODIFIERS, VK_M, "mute"),
    4: (ONESHOT_MODIFIERS, VK_Q, "quit"),
    5: (REPEAT_MODIFIERS | MOD_SHIFT, VK_UP, "brightness_up"),
    6: (REPEAT_MODIFIERS | MOD_SHIFT, VK_DOWN, "brightness_down"),
}

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
        ("lPrivate", wintypes.DWORD),
    ]


user32.RegisterHotKey.argtypes = [
    wintypes.HWND,
    ctypes.c_int,
    wintypes.UINT,
    wintypes.UINT,
]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = [
    ctypes.POINTER(MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
user32.PeekMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [
    ctypes.POINTER(MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
user32.GetMessageW.restype = ctypes.c_int
user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.PostThreadMessageW.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


def request_hotkey_thread_exit() -> None:
    thread_id = HOTKEY_THREAD_ID
    if thread_id:
        if not user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0):
            log_message(
                f"Could not signal hotkey thread to stop: {ctypes.get_last_error()}"
            )


def hotkey_message_loop() -> None:
    """Register global hotkeys and execute controls on WM_HOTKEY messages."""
    global HOTKEY_THREAD_ID

    registered: list[int] = []
    HOTKEY_THREAD_ID = int(kernel32.GetCurrentThreadId())
    message = MSG()

    # Create this thread's message queue before the Qt thread can post to it.
    user32.PeekMessageW(ctypes.byref(message), None, 0, 0, PM_NOREMOVE)

    try:
        for hotkey_id, (modifiers, virtual_key, _action) in HOTKEYS.items():
            if user32.RegisterHotKey(None, hotkey_id, modifiers, virtual_key):
                registered.append(hotkey_id)
            else:
                error_code = ctypes.get_last_error()
                log_message(
                    f"Hotkey {hotkey_id} registration failed; Windows error {error_code}."
                )

        log_message(
            f"Hotkey registration complete: {len(registered)}/{len(HOTKEYS)} registered."
        )
        HOTKEY_READY.set()

        while True:
            result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if result == 0:
                break
            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            if message.message != WM_HOTKEY:
                continue

            hotkey_id = int(message.wParam)
            action = HOTKEYS.get(hotkey_id, (0, 0, None))[2]
            if action is None:
                continue

            if action == "quit":
                UI_EVENTS.put(("shutdown", None))
                break

            try:
                # Reload on every hotkey action. This means Control Center
                # changes are picked up even if an IPC reload arrives late.
                settings = load_settings()
                if not bool(settings.get("background_enabled", True)):
                    UI_EVENTS.put(("shutdown", None))
                    break

                result_text = execute_action(action, settings)
                UI_EVENTS.put(("osd", (action, result_text)))
            except Exception as exc:
                log_message(f"Hotkey action '{action}' failed: {exc}")
                for detail in controls.DDC_DIAGNOSTICS:
                    log_message(detail)
                UI_EVENTS.put(("error", action))

    except Exception as exc:
        log_message(f"Global hotkey message loop failed: {exc}")
        UI_EVENTS.put(("error", "listener"))
    finally:
        HOTKEY_READY.set()
        for hotkey_id in registered:
            user32.UnregisterHotKey(None, hotkey_id)
        registered.clear()
        HOTKEY_THREAD_ID = 0
        log_message("Global hotkey listener stopped; registered hotkeys released.")


# ---------------------------------------------------------------------------
# Qt OSD (no main control-center window in this process)
# ---------------------------------------------------------------------------


class OnScreenDisplay(QWidget):
    WIDTH = 360
    HEIGHT = 112
    DEFAULT_DURATION_MS = 1450

    def __init__(self) -> None:
        flags = (
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        super().__init__(None, flags)
        self.setWindowTitle("Volume and Brightness OSD")
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowOpacity(0.97)

        card = QFrame(self)
        card.setObjectName("osdCard")
        card.setGeometry(0, 0, self.WIDTH, self.HEIGHT)
        layout = QHBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(14)

        self.icon_label = QLabel("🔊")
        self.icon_label.setObjectName("osdIcon")
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setFixedSize(52, 52)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        text_column = QVBoxLayout()
        text_column.setSpacing(3)
        title_row = QHBoxLayout()
        self.title_label = QLabel("VOLUME")
        self.title_label.setObjectName("osdTitle")
        self.value_label = QLabel("50%")
        self.value_label.setObjectName("osdValue")
        title_row.addWidget(self.title_label)
        title_row.addStretch(1)
        title_row.addWidget(self.value_label)
        text_column.addLayout(title_row)

        self.hint_label = QLabel("Master output level")
        self.hint_label.setObjectName("osdHint")
        text_column.addWidget(self.hint_label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        self.progress.setObjectName("osdProgress")
        text_column.addWidget(self.progress)

        self.error_label = QLabel("")
        self.error_label.setObjectName("osdError")
        text_column.addWidget(self.error_label)
        layout.addLayout(text_column, 1)

        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self.hide)

        self.setStyleSheet("""
            QWidget { font-family: 'Segoe UI'; }
            QFrame#osdCard {
                background-color: #171e2c;
                border: 1px solid #34445f;
                border-radius: 17px;
            }
            QLabel#osdIcon {
                color: #f8fafc;
                background: #253149;
                border: 1px solid #34445f;
                border-radius: 26px;
                font-size: 23px;
            }
            QLabel#osdTitle {
                color: #aab6cc;
                font-size: 9pt;
                font-weight: 700;
                background: transparent;
            }
            QLabel#osdValue {
                color: #f8fafc;
                font-size: 18pt;
                font-weight: 700;
                background: transparent;
            }
            QLabel#osdHint {
                color: #8290a8;
                font-size: 8pt;
                background: transparent;
            }
            QProgressBar#osdProgress {
                background: #303b4f;
                border: none;
                border-radius: 4px;
            }
            QProgressBar#osdProgress::chunk {
                background: #5795ff;
                border-radius: 4px;
            }
            QLabel#osdError {
                color: #fca5a5;
                font-size: 7pt;
                font-weight: 700;
                background: transparent;
            }
        """)

    @staticmethod
    def percent_from_message(message: str) -> int:
        if "%" not in message:
            return 0
        try:
            return max(0, min(100, int(message.rsplit(":", 1)[-1].strip().rstrip("%"))))
        except ValueError:
            return 0

    def show_osd(
        self,
        title: str,
        value: str,
        percent: int,
        icon: str,
        accent: str,
        hint: str,
        duration_ms: int,
        error: bool = False,
    ) -> None:
        percent = max(0, min(100, int(percent)))
        self.title_label.setText(title.upper())
        self.value_label.setText(value)
        self.icon_label.setText(icon)
        self.hint_label.setText(hint)
        self.progress.setValue(percent)
        self.error_label.setText("CONTROL UNAVAILABLE" if error else "")
        self.progress.setStyleSheet(f"""
            QProgressBar#osdProgress {{
                background: #303b4f; border: none; border-radius: 4px;
            }}
            QProgressBar#osdProgress::chunk {{
                background: {accent}; border-radius: 4px;
            }}
        """)

        screen = QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            x = area.x() + (area.width() - self.WIDTH) // 2
            y = area.y() + area.height() - self.HEIGHT - 36
            self.move(max(area.x(), x), max(area.y(), y))

        self.show()
        self.raise_()
        self.hide_timer.start(max(300, min(10000, int(duration_ms))))

    def show_action(self, action: str, message: str, settings: dict) -> None:
        if not bool(settings.get("osd_enabled", True)):
            return

        duration_ms = settings.get("osd_duration_ms", self.DEFAULT_DURATION_MS)
        try:
            duration_ms = int(duration_ms)
        except (TypeError, ValueError):
            duration_ms = self.DEFAULT_DURATION_MS

        if action.startswith("volume_"):
            percent = self.percent_from_message(message)
            icon = "🔉" if percent <= 35 else "🔊"
            self.show_osd(
                "Volume",
                f"{percent}%",
                percent,
                icon,
                "#5795ff",
                "Master output level",
                duration_ms,
            )
            return

        if action == "mute":
            if message == "Volume muted":
                self.show_osd(
                    "Volume",
                    "Muted",
                    0,
                    "🔇",
                    "#5795ff",
                    "Master output muted",
                    duration_ms,
                )
            else:
                percent = self.percent_from_message(message)
                self.show_osd(
                    "Volume",
                    f"{percent}%",
                    percent,
                    "🔊",
                    "#5795ff",
                    "Master output unmuted",
                    duration_ms,
                )
            return

        if action.startswith("brightness_"):
            percent = self.percent_from_message(message)
            self.show_osd(
                "Brightness",
                f"{percent}%",
                percent,
                "☀",
                "#f5b942",
                "External monitor · DDC/CI",
                duration_ms,
            )

    def show_error(self, action: str, settings: dict) -> None:
        if not bool(settings.get("osd_enabled", True)):
            return
        duration_ms = settings.get("osd_duration_ms", self.DEFAULT_DURATION_MS)
        try:
            duration_ms = int(duration_ms)
        except (TypeError, ValueError):
            duration_ms = self.DEFAULT_DURATION_MS
        is_brightness = action.startswith("brightness_")
        title = "BRIGHTNESS UNAVAILABLE" if is_brightness else "VOLUME UNAVAILABLE"
        self.show_osd(
            title,
            "!",
            0,
            "!",
            "#ef6464",
            "See diagnostic log for details",
            duration_ms,
            error=True,
        )


# ---------------------------------------------------------------------------
# Global Windows volume / brightness range enforcement
# ---------------------------------------------------------------------------


class GlobalRangeEnforcer(threading.Thread):
    """Keep Windows master volume and DDC/CI brightness within saved limits.

    Volume is checked frequently so changes made through Windows controls are
    corrected quickly. External-monitor brightness is checked less often to
    avoid sending unnecessary DDC/CI queries to the monitor.
    """

    VOLUME_INTERVAL_SECONDS = 0.25
    BRIGHTNESS_INTERVAL_SECONDS = 2.0
    ERROR_LOG_INTERVAL_SECONDS = 30.0

    def __init__(self, settings: dict) -> None:
        super().__init__(name="GlobalRangeEnforcer", daemon=True)
        self._settings_lock = threading.Lock()
        self._settings = dict(settings)
        self._next_brightness_check = 0.0
        self._stop_event = threading.Event()
        self._last_error_log = {"volume": 0.0, "brightness": 0.0}

    def update_settings(self, settings: dict) -> None:
        """Apply newly saved bounds and request an immediate brightness check."""
        with self._settings_lock:
            self._settings = dict(settings)
            self._next_brightness_check = 0.0

    def stop(self) -> None:
        self._stop_event.set()

    def _log_error_if_due(self, category: str, exc: Exception) -> None:
        now = time.monotonic()
        should_log = False
        with self._settings_lock:
            previous = self._last_error_log[category]
            if now - previous >= self.ERROR_LOG_INTERVAL_SECONDS:
                self._last_error_log[category] = now
                should_log = True
        if should_log:
            log_message(f"Global {category} range enforcement failed: {exc}")

    def run(self) -> None:
        log_message(
            "Global range enforcement started: master volume every "
            f"{self.VOLUME_INTERVAL_SECONDS:.2f}s; DDC/CI brightness every "
            f"{self.BRIGHTNESS_INTERVAL_SECONDS:.1f}s."
        )

        while not self._stop_event.is_set():
            now = time.monotonic()
            with self._settings_lock:
                settings = dict(self._settings)
                check_brightness = now >= self._next_brightness_check
                if check_brightness:
                    self._next_brightness_check = now + self.BRIGHTNESS_INTERVAL_SECONDS

            if not bool(settings.get("background_enabled", True)):
                break

            try:
                corrected_volume = controls.enforce_volume_range(settings)
                if corrected_volume is not None:
                    log_message(
                        "Windows master volume was outside the configured range; "
                        f"corrected to {corrected_volume}%."
                    )
            except Exception as exc:
                self._log_error_if_due("volume", exc)

            if check_brightness:
                try:
                    corrections = controls.enforce_brightness_range(settings)
                    for detail in corrections:
                        log_message(
                            f"Windows monitor brightness range enforcement: {detail}"
                        )
                except Exception as exc:
                    self._log_error_if_due("brightness", exc)

            self._stop_event.wait(self.VOLUME_INTERVAL_SECONDS)

        log_message("Global volume/brightness range enforcement stopped.")


# ---------------------------------------------------------------------------
# Local IPC server for the Control Center
# ---------------------------------------------------------------------------


class BackgroundIpcServer(QLocalServer):
    def __init__(self, on_shutdown, on_reload, parent=None) -> None:
        super().__init__(parent)
        self.on_shutdown = on_shutdown
        self.on_reload = on_reload
        self._buffers: dict[int, bytearray] = {}
        self.newConnection.connect(self._accept_connections)

    def _accept_connections(self) -> None:
        while self.hasPendingConnections():
            sock = self.nextPendingConnection()
            if sock is None:
                continue
            sock.readyRead.connect(lambda s=sock: self._read_socket(s))
            sock.disconnected.connect(sock.deleteLater)
            if sock.bytesAvailable():
                self._read_socket(sock)

    def _read_socket(self, sock: QLocalSocket) -> None:
        key = id(sock)
        buffer = self._buffers.setdefault(key, bytearray())
        buffer.extend(sock.readAll().data())

        while b"\n" in buffer:
            raw_line, _, remainder = buffer.partition(b"\n")
            self._buffers[key] = bytearray(remainder)
            buffer = self._buffers[key]
            try:
                request = json.loads(raw_line.decode("utf-8"))
                command = request.get("command") if isinstance(request, dict) else None
                if command == "ping":
                    response = {"ok": True, "state": "running"}
                elif command == "reload_settings":
                    self.on_reload()
                    response = {"ok": True, "state": "reloaded"}
                elif command == "shutdown":
                    response = {"ok": True, "state": "stopping"}
                    self._write_response(sock, response)
                    QTimer.singleShot(100, self.on_shutdown)
                    return
                else:
                    response = {"ok": False, "error": "unknown_command"}
            except Exception as exc:
                response = {"ok": False, "error": str(exc)}
            self._write_response(sock, response)

    @staticmethod
    def _write_response(sock: QLocalSocket, response: dict) -> None:
        try:
            sock.write((json.dumps(response) + "\n").encode("utf-8"))
            sock.flush()
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# Background application controller
# ---------------------------------------------------------------------------


class BackgroundController:
    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.settings = load_settings()
        self.osd = OnScreenDisplay()

        # Start the IPC endpoint before the hotkey thread. This ensures the
        # Control Center can reach the process as soon as hotkeys are active.
        self.server = BackgroundIpcServer(
            self.shutdown,
            self.reload_settings,
        )
        if not self.server.listen(BACKGROUND_SERVER_NAME):
            raise RuntimeError(
                "Could not start background IPC server: " + self.server.errorString()
            )

        self.range_enforcer = GlobalRangeEnforcer(self.settings)
        self.range_enforcer.start()

        self.event_timer = QTimer()
        self.event_timer.setInterval(40)
        self.event_timer.timeout.connect(self.process_events)
        self.event_timer.start()

        self.listener = threading.Thread(
            target=hotkey_message_loop,
            name="GlobalHotkeyListener",
            daemon=True,
        )
        self.listener.start()

    def reload_settings(self) -> None:
        self.settings = load_settings()
        self.range_enforcer.update_settings(self.settings)
        log_message("Settings reloaded from shared settings.json.")
        if not bool(self.settings.get("background_enabled", True)):
            log_message("background_enabled is false; stopping background process.")
            QTimer.singleShot(0, self.shutdown)

    def process_events(self) -> None:
        try:
            while True:
                event, value = UI_EVENTS.get_nowait()
                if event == "shutdown":
                    self.shutdown()
                    return
                if event == "osd":
                    if not isinstance(value, tuple) or len(value) != 2:
                        raise ValueError("Invalid OSD event payload")
                    action, message = value
                    # Reload current values so OSD preferences apply immediately.
                    self.settings = load_settings()
                    self.osd.show_action(str(action), str(message), self.settings)
                elif event == "error":
                    self.settings = load_settings()
                    self.osd.show_error(str(value), self.settings)
        except queue.Empty:
            pass
        except Exception as exc:
            log_message(f"Background event processing failed: {exc}")

    def shutdown(self) -> None:
        if getattr(self, "_shutting_down", False):
            return
        self._shutting_down = True
        log_message("Background shutdown requested.")
        self.range_enforcer.stop()
        self.event_timer.stop()
        self.osd.hide()
        request_hotkey_thread_exit()
        self.app.quit()

    def close(self) -> None:
        self.shutdown()
        if self.listener.is_alive():
            self.listener.join(timeout=2.0)
        if self.range_enforcer.is_alive():
            self.range_enforcer.join(timeout=3.0)
        self.server.close()
        QLocalServer.removeServer(BACKGROUND_SERVER_NAME)
        self.osd.close()


# ---------------------------------------------------------------------------
# Entry point and single-instance protection
# ---------------------------------------------------------------------------


def connect_to_existing_background() -> bool:
    probe = QLocalSocket()
    probe.connectToServer(BACKGROUND_SERVER_NAME)
    if not probe.waitForConnected(300):
        probe.abort()
        return False
    probe.write(b'{"command":"ping"}\n')
    probe.flush()
    probe.waitForBytesWritten(300)
    probe.disconnectFromServer()
    log_message("Another background instance is already running; exiting duplicate.")
    return True


def main() -> int:
    settings = load_settings()
    if not bool(settings.get("background_enabled", True)):
        log_message(
            "Background process not started because background_enabled is false."
        )
        return 0

    # QLocalSocket belongs to Qt's application event infrastructure, so create
    # QApplication before probing for another background instance.
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("WindowsVolumeBrightness")
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)

    if connect_to_existing_background():
        return 0

    # A stale local-server endpoint can remain after an abnormal termination.
    QLocalServer.removeServer(BACKGROUND_SERVER_NAME)

    controller = BackgroundController(app)
    HOTKEY_READY.wait(timeout=3.0)
    log_message("Background engine started without opening the Control Center.")

    try:
        return app.exec()
    finally:
        controller.close()
        log_message("Background engine exited.")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log_message(f"Fatal background error: {exc}")
        raise

"""
Control Center (VBHK-Utility) for the separate Windows background engine (vbhku_bgwrkr).

The Control Center edits shared settings and communicates with the background worker
over QLocalSocket. It does not register hotkeys or display the OSD itself.

Default shortcuts:
    Hold Ctrl + Alt + Up             Repeatedly increase master volume by 1%
    Hold Ctrl + Alt + Down           Repeatedly decrease master volume by 1%
    Ctrl + Alt + M                   Toggle master mute once
    Hold Ctrl + Alt + Shift + Up     Repeatedly increase brightness by 1%
    Hold Ctrl + Alt + Shift + Down   Repeatedly decrease brightness by 1%
    Ctrl + Alt + Q                   Exit the utility once

Volume and brightness repeat according to the Windows keyboard repeat delay
and repeat rate. Mute and Exit remain single-shot actions.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import queue
import socket
import subprocess
import sys
import threading
import time
import uuid
import shutil
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QProcess, QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QIcon, QPixmap
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizeGrip,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QScrollArea
)

# PLatform Detection and Windows API isolation
IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

if IS_WINDOWS:
    import winreg
else:
    winreg = None

# PyInstaller's --noconsole mode sets standard I/O streams to None.
# Redirect diagnostic output so the utility can run without a console.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# Resolve the project root in development and the install folder when frozen.
_THIS_FILE = Path(__file__).resolve()
if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).resolve().parent
elif _THIS_FILE.parent.name.lower() == "control_center":
    PROJECT_ROOT = _THIS_FILE.parent.parent
else:
    PROJECT_ROOT = _THIS_FILE.parent

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from shared.settings import APP_DATA_DIR
from shared.settings import LOG_FILE as SHARED_LOG_FILE
from shared.settings import load_settings as load_shared_settings
from shared.settings import save_settings as save_shared_settings
from shared.settings import setting_int as shared_setting_int

LOG_DIR = APP_DATA_DIR
LOG_FILE = SHARED_LOG_FILE
APP_TITLE = "Volume-Brightness Hotkey Utility [Control Center]"
APP_VERSION = "1.7.0"
BACKGROUND_SERVER_NAME = "vbhku_bg_v1.7.0"
BACKGROUND_EXE_NAME = "vbhku_bgwrkr.exe"
LINUX_BACKGROUND_EXE_NAME = "vbhku_bgwrkr_linux"
STARTUP_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "vbhku_bgwrkr_v1.7.0"
STARTUP_SETTING_KEY = "start_with_windows" if IS_WINDOWS else "start_with_linux"


def resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def log_message(message: str) -> None:
    """Write Control Center diagnostics to the shared per-user log."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        with LOG_FILE.open("a", encoding="utf-8") as log_file:
            log_file.write(f"[{timestamp}] [ControlCenter] {message}\n")
    except OSError:
        pass


SETTINGS = load_shared_settings()


def save_settings() -> bool:
    """Persist the current in-memory settings through the shared module."""
    return bool(save_shared_settings(SETTINGS))


def setting_int(name: str, default: int, minimum: int = 0, maximum: int = 100) -> int:
    return shared_setting_int(SETTINGS, name, default, minimum, maximum)


if not (IS_WINDOWS or IS_LINUX):
    raise SystemExit("This utility supports Windows and Linux only.")


# ---------------------------------------------------------------------------
# Shortcut configuration
# ---------------------------------------------------------------------------

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000  # Prevents key-repeat messages for one-shot actions.

# Repeating actions deliberately omit MOD_NOREPEAT. Windows then sends
# repeated WM_HOTKEY messages while the final key is held, using the user's
# configured keyboard repeat delay and repeat rate.
REPEAT_MODIFIERS = MOD_CONTROL | MOD_ALT
ONESHOT_MODIFIERS = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT

VK_UP = 0x26
VK_DOWN = 0x28
VK_M = 0x4D
VK_Q = 0x51

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_APP_SET_HOTKEYS = 0x8001
PM_NOREMOVE = 0x0000

VOLUME_STEP = 0.01  # Runtime fallback; user setting is read in adjust_volume().
BRIGHTNESS_STEP = (
    1  # Runtime fallback; user setting is read in adjust_brightness_ddc().
)
MIN_BRIGHTNESS_PERCENT = 30  # Conservative default for the Acer V193HQL.

HOTKEYS = {
    # Hold-to-repeat controls: Windows generates repeated WM_HOTKEY messages.
    1: (REPEAT_MODIFIERS, VK_UP, "increase"),
    2: (REPEAT_MODIFIERS, VK_DOWN, "decrease"),
    5: (REPEAT_MODIFIERS | MOD_SHIFT, VK_UP, "brightness_up"),
    6: (REPEAT_MODIFIERS | MOD_SHIFT, VK_DOWN, "brightness_down"),
    # One-shot controls: holding these keys will not repeat the action.
    3: (ONESHOT_MODIFIERS, VK_M, "mute"),
    4: (ONESHOT_MODIFIERS, VK_Q, "quit"),
}


# ---------------------------------------------------------------------------
# Windows / COM declarations
# ---------------------------------------------------------------------------

HRESULT = ctypes.c_long
ULONG = wintypes.ULONG

ole32 = None
user32 = None
kernel32 = None

if IS_WINDOWS:
    ole32 = ctypes.OleDLL("ole32")
    user32 = ctypes.WinDLL("user32", use_last_error=True)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, value: str) -> "GUID":
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


CLSID_MM_DEVICE_ENUMERATOR = GUID.from_string("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMM_DEVICE_ENUMERATOR = GUID.from_string("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAUDIO_ENDPOINT_VOLUME = GUID.from_string("5CDF2C82-841E-4546-9722-0CF74078229A")

CLSCTX_ALL = 0x17
COINIT_APARTMENTTHREADED = 0x2

if IS_WINDOWS:
    ole32.CoInitializeEx.argtypes = [wintypes.LPVOID, wintypes.DWORD]
    ole32.CoInitializeEx.restype = HRESULT
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT

    user32.RegisterHotKey.argtypes = [
        wintypes.HWND,
        ctypes.c_int,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL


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


if IS_WINDOWS:
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = ctypes.c_int

    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [
        wintypes.DWORD,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostThreadMessageW.restype = wintypes.BOOL

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD


_WINAPI_CALLBACK = ctypes.WINFUNCTYPE if IS_WINDOWS else ctypes.CFUNCTYPE


def check_hresult(hr: int, operation: str) -> None:
    if hr < 0:
        raise OSError(f"{operation} failed (HRESULT 0x{hr & 0xFFFFFFFF:08X}).")


def com_method(interface: ctypes.c_void_p, index: int, restype, argtypes):
    """Get a COM interface method by its vtable index."""
    vtable = ctypes.cast(
        interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
    ).contents
    prototype = _WINAPI_CALLBACK(restype, ctypes.c_void_p, *argtypes)
    return prototype(vtable[index])


def release_com(interface: ctypes.c_void_p | None) -> None:
    if interface:
        release = com_method(interface, 2, ULONG, [])
        release(interface)


class CoreAudioVolume:
    """Small context manager for the current default playback endpoint."""

    def __init__(self) -> None:
        self.enumerator = ctypes.c_void_p()
        self.device = ctypes.c_void_p()
        self.endpoint = ctypes.c_void_p()
        self.com_initialized = False

    def __enter__(self) -> "CoreAudioVolume":
        hr = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        check_hresult(hr, "CoInitializeEx")
        self.com_initialized = True

        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(CLSID_MM_DEVICE_ENUMERATOR),
                None,
                CLSCTX_ALL,
                ctypes.byref(IID_IMM_DEVICE_ENUMERATOR),
                ctypes.pointer(cast(ctypes.c_void_p, self.enumerator)),
            )
            check_hresult(hr, "Creating the audio-device enumerator")
            if not self.enumerator:
                raise OSError(
                    "Creating the audio-device enumerator returned a null interface"
                )

            # IMMDeviceEnumerator::GetDefaultAudioEndpoint is vtable slot 4.
            get_default = com_method(
                self.enumerator,
                4,
                HRESULT,
                [wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
            )
            # eRender = 0, eConsole = 0.
            hr = get_default(
                self.enumerator,
                0,
                0,
                ctypes.pointer(cast(ctypes.c_void_p, self.device)),
            )
            check_hresult(hr, "Getting the default playback device")
            if not self.device:
                raise OSError(
                    "Getting the default playback device returned a null interface"
                )

            # IMMDevice::Activate is vtable slot 3.
            activate = com_method(
                self.device,
                3,
                HRESULT,
                [
                    ctypes.POINTER(GUID),
                    wintypes.DWORD,
                    wintypes.LPVOID,
                    ctypes.POINTER(ctypes.c_void_p),
                ],
            )
            hr = activate(
                self.device,
                ctypes.byref(IID_IAUDIO_ENDPOINT_VOLUME),
                CLSCTX_ALL,
                None,
                ctypes.pointer(cast(ctypes.c_void_p, self.endpoint)),
            )
            check_hresult(hr, "Opening the master-volume interface")
            if not self.endpoint:
                raise OSError(
                    "Opening the master-volume interface returned a null interface"
                )
            return self

        except Exception:
            self.close()
            raise

    def get_volume(self) -> float:
        # IAudioEndpointVolume::GetMasterVolumeLevelScalar is slot 9.
        get_level = com_method(
            cast(ctypes.c_void_p, self.endpoint),
            9,
            HRESULT,
            [ctypes.POINTER(ctypes.c_float)],
        )
        level = ctypes.c_float()
        hr = get_level(
            cast(ctypes.c_void_p, self.endpoint),
            ctypes.byref(level),
        )
        check_hresult(hr, "Reading master volume")
        return float(level.value)

    def set_volume(self, level: float) -> None:
        # IAudioEndpointVolume::SetMasterVolumeLevelScalar is slot 7.
        set_level = com_method(
            cast(ctypes.c_void_p, self.endpoint),
            7,
            HRESULT,
            [ctypes.c_float, wintypes.LPVOID],
        )
        hr = set_level(
            cast(ctypes.c_void_p, self.endpoint),
            ctypes.c_float(level),
            None,
        )
        check_hresult(hr, "Changing master volume")

    def get_muted(self) -> bool:
        # IAudioEndpointVolume::GetMute is slot 15.
        get_mute = com_method(
            cast(ctypes.c_void_p, self.endpoint),
            15,
            HRESULT,
            [ctypes.POINTER(wintypes.BOOL)],
        )
        muted = wintypes.BOOL()
        hr = get_mute(
            cast(ctypes.c_void_p, self.endpoint),
            ctypes.byref(muted),
        )
        check_hresult(hr, "Reading mute state")
        return bool(muted.value)

    def set_muted(self, muted: bool) -> None:
        # IAudioEndpointVolume::SetMute is slot 14.
        set_mute = com_method(
            cast(ctypes.c_void_p, self.endpoint),
            14,
            HRESULT,
            [wintypes.BOOL, wintypes.LPVOID],
        )
        hr = set_mute(
            cast(ctypes.c_void_p, self.endpoint),
            bool(muted),
            None,
        )
        check_hresult(hr, "Changing mute state")

    def close(self) -> None:
        release_com(self.endpoint)
        release_com(self.device)
        release_com(self.enumerator)
        self.endpoint = None
        self.device = None
        self.enumerator = None
        if self.com_initialized:
            ole32.CoUninitialize()
            self.com_initialized = False

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()


def adjust_volume(direction: int) -> str:
    """Adjust the default playback volume using configured limits and step."""
    minimum = setting_int("volume_min", 0)
    maximum = setting_int("volume_max", 100)
    if minimum > maximum:
        minimum, maximum = maximum, minimum
    step_percent = setting_int("volume_step", 1, 1, 100)

    with CoreAudioVolume() as audio:
        current = audio.get_volume()
        target = max(
            minimum / 100.0,
            min(maximum / 100.0, current + (step_percent / 100.0) * direction),
        )
        if abs(target - current) > 0.000001:
            audio.set_volume(target)
        message = f"Volume: {round(target * 100)}%"
        print(message)
        return message


def toggle_mute() -> str:
    with CoreAudioVolume() as audio:
        new_state = not audio.get_muted()
        audio.set_muted(new_state)
        if new_state:
            message = "Volume muted"
        else:
            message = f"Volume unmuted: {round(audio.get_volume() * 100)}%"
        print(message)
        return message


# ---------------------------------------------------------------------------
# Display brightness control
# ---------------------------------------------------------------------------


DDC_DIAGNOSTICS: list[str] = []
LAST_BRIGHTNESS_PERCENT: int | None = None


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [
        ("hPhysicalMonitor", wintypes.HANDLE),
        ("szPhysicalMonitorDescription", wintypes.WCHAR * 128),
    ]


MONITORENUMPROC = _WINAPI_CALLBACK(
    wintypes.BOOL,
    wintypes.HANDLE,
    wintypes.HANDLE,
    ctypes.POINTER(RECT),
    wintypes.LPARAM,
)


def adjust_brightness_ddc(direction: int) -> bool:
    """Adjust external monitors through the standard DDC/CI VCP brightness code.

    VCP 0x10 is the MCCS brightness feature. Query each monitor first so the
    increment is based on that monitor's own reported maximum value.
    """
    try:
        dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)
    except OSError as exc:
        raise RuntimeError(
            f"Could not load the Windows monitor-control API: {exc}"
        ) from exc

    get_count = dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR
    get_count.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    get_count.restype = wintypes.BOOL

    get_monitors = dxva2.GetPhysicalMonitorsFromHMONITOR
    get_monitors.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(PHYSICAL_MONITOR),
    ]
    get_monitors.restype = wintypes.BOOL

    get_vcp = dxva2.GetVCPFeatureAndVCPFeatureReply
    get_vcp.argtypes = [
        wintypes.HANDLE,
        ctypes.c_ubyte,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_vcp.restype = wintypes.BOOL

    set_vcp = dxva2.SetVCPFeature
    set_vcp.argtypes = [wintypes.HANDLE, ctypes.c_ubyte, wintypes.DWORD]
    set_vcp.restype = wintypes.BOOL

    destroy_monitors = dxva2.DestroyPhysicalMonitors
    destroy_monitors.argtypes = [wintypes.DWORD, ctypes.POINTER(PHYSICAL_MONITOR)]
    destroy_monitors.restype = wintypes.BOOL

    global LAST_BRIGHTNESS_PERCENT
    LAST_BRIGHTNESS_PERCENT = None
    batches: list[Any] = []
    DDC_DIAGNOSTICS.clear()

    def collect_monitors(hmonitor, _hdc, _rect, _data) -> bool:
        count = wintypes.DWORD()
        if not get_count(hmonitor, ctypes.byref(count)):
            DDC_DIAGNOSTICS.append(
                "Could not count physical monitors "
                f"(Windows error {ctypes.get_last_error()})."
            )
            return True
        if count.value == 0:
            return True

        batch = (PHYSICAL_MONITOR * count.value)()
        if get_monitors(hmonitor, count.value, batch):
            batches.append(batch)
        else:
            DDC_DIAGNOSTICS.append(
                "Could not open physical monitor handles "
                f"(Windows error {ctypes.get_last_error()})."
            )
        return True

    callback = MONITORENUMPROC(collect_monitors)
    user32.EnumDisplayMonitors.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(RECT),
        MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL

    if not user32.EnumDisplayMonitors(None, None, callback, 0):
        raise ctypes.WinError(ctypes.get_last_error())

    changed = 0
    try:
        for batch in batches:
            for monitor in batch:
                monitor_name = (
                    monitor.szPhysicalMonitorDescription.strip() or "External monitor"
                )
                feature_type = wintypes.DWORD()
                current = wintypes.DWORD()
                maximum = wintypes.DWORD()

                # MCCS VCP feature 0x10 = Brightness.
                if not get_vcp(
                    monitor.hPhysicalMonitor,
                    0x10,
                    ctypes.byref(feature_type),
                    ctypes.byref(current),
                    ctypes.byref(maximum),
                ):
                    error_code = ctypes.get_last_error()
                    DDC_DIAGNOSTICS.append(
                        f"{monitor_name}: VCP brightness (0x10) query failed "
                        f"(Windows error {error_code}). The monitor, graphics "
                        "driver, cable, adapter, or dock may not pass DDC/CI."
                    )
                    continue

                if maximum.value == 0:
                    DDC_DIAGNOSTICS.append(
                        f"{monitor_name}: monitor reported a zero maximum "
                        "for VCP brightness (0x10)."
                    )
                    continue

                brightness_min = setting_int("brightness_min", MIN_BRIGHTNESS_PERCENT)
                brightness_max = setting_int("brightness_max", 100)
                if brightness_min > brightness_max:
                    brightness_min, brightness_max = brightness_max, brightness_min
                brightness_step = setting_int("brightness_step", 1, 1, 100)

                step = max(1, round(maximum.value * brightness_step / 100))
                minimum_level = round(maximum.value * brightness_min / 100)
                maximum_level = round(maximum.value * brightness_max / 100)
                target = int(current.value) + (step * direction)
                # Clamp both up/down actions to the monitor's safe minimum.
                # If the monitor is already below the limit, the next
                # brightness hotkey brings it back to the safe minimum.
                target = max(minimum_level, min(maximum_level, target))

                if target == current.value:
                    LAST_BRIGHTNESS_PERCENT = round(current.value * 100 / maximum.value)
                    DDC_DIAGNOSTICS.append(
                        f"{monitor_name}: brightness is already at its "
                        f"{'maximum' if direction > 0 else 'minimum'} "
                        f"({current.value}/{maximum.value})."
                    )
                    continue

                if set_vcp(monitor.hPhysicalMonitor, 0x10, target):
                    changed += 1
                    LAST_BRIGHTNESS_PERCENT = round(target * 100 / maximum.value)
                    DDC_DIAGNOSTICS.append(
                        f"{monitor_name}: brightness changed from "
                        f"{current.value} to {target} "
                        f"(range 0-{maximum.value}, VCP 0x10; minimum "
                        f"{minimum_level}/{maximum.value}, "
                        f"{brightness_min}%)."
                    )
                    print(DDC_DIAGNOSTICS[-1])
                else:
                    error_code = ctypes.get_last_error()
                    DDC_DIAGNOSTICS.append(
                        f"{monitor_name}: VCP brightness write failed "
                        f"(Windows error {error_code})."
                    )
    finally:
        for batch in batches:
            destroy_monitors(len(batch), batch)

    return changed > 0


def adjust_brightness(direction: int) -> str:
    """Adjust external monitor brightness using DDC/CI VCP code 0x10."""
    if adjust_brightness_ddc(direction):
        if LAST_BRIGHTNESS_PERCENT is not None:
            return f"Brightness: {LAST_BRIGHTNESS_PERCENT}%"
        return "Brightness adjusted."

    # Reaching the configured minimum/maximum is a normal outcome, not an
    # error. The monitor responded successfully but had nothing to change.
    for item in reversed(DDC_DIAGNOSTICS):
        if "brightness is already at its" in item:
            if LAST_BRIGHTNESS_PERCENT is not None:
                return f"Brightness: {LAST_BRIGHTNESS_PERCENT}%"
            return item

    details = "\n".join(DDC_DIAGNOSTICS)
    message = (
        "No detected external monitor accepted the DDC/CI brightness command. "
        "Check that DDC/CI is enabled and that the monitor supports MCCS VCP "
        "brightness feature 0x10."
    )
    if details:
        message += "\nMonitor diagnostics: " + details
    raise RuntimeError(message)


# ---------------------------------------------------------------------------
# GUI and global-hotkey integration
# ---------------------------------------------------------------------------

ACTION_LOCK = threading.Lock()
UI_EVENTS: queue.Queue[tuple[str, object]] = queue.Queue()
HOTKEY_THREAD_ID = 0
HOTKEY_READY = threading.Event()


def execute_action(action: str) -> str:
    """Run a GUI or hotkey action safely and return a user-facing result."""
    with ACTION_LOCK:
        if action == "volume_up":
            return adjust_volume(+1)
        if action == "volume_down":
            return adjust_volume(-1)
        if action == "mute":
            return toggle_mute()
        if action == "brightness_up":
            return adjust_brightness(+1)
        if action == "brightness_down":
            return adjust_brightness(-1)
        raise ValueError(f"Unknown action: {action}")


def hotkey_message_loop() -> None:
    """Own and dynamically control the Win32 global-hotkey registrations."""
    global HOTKEY_THREAD_ID

    registered = []
    HOTKEY_THREAD_ID = int(kernel32.GetCurrentThreadId())

    message = MSG()
    user32.PeekMessageW(ctypes.byref(message), None, 0, 0, PM_NOREMOVE)

    def apply_hotkeys(enabled: bool) -> None:
        nonlocal registered

        # Remove existing registrations first.
        for hotkey_id in registered:
            user32.UnregisterHotKey(None, hotkey_id)

        registered.clear()

        if not enabled:
            log_message("Background hotkeys disabled.")
            return

        # Register all shortcuts.
        for hotkey_id, (modifiers, virtual_key, _action) in HOTKEYS.items():
            if user32.RegisterHotKey(None, hotkey_id, modifiers, virtual_key):
                registered.append(hotkey_id)
            else:
                error_code = ctypes.get_last_error()
                log_message(
                    f"Shortcut {hotkey_id} unavailable (Windows error {error_code})."
                )

        log_message(
            f"Background hotkeys enabled: {len(registered)}/{len(HOTKEYS)} registered."
        )

    try:
        # Apply the saved preference when the application starts.
        apply_hotkeys(bool(SETTINGS.get("background_enabled", True)))

        HOTKEY_READY.set()

        while True:
            result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)

            if result == 0:
                break

            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())

            # Receive enable/disable requests from the GUI.
            if message.message == WM_APP_SET_HOTKEYS:
                apply_hotkeys(bool(message.wParam))
                continue

            if message.message != WM_HOTKEY:
                continue

            hotkey_id = int(message.wParam)

            if hotkey_id == 4:
                UI_EVENTS.put(("quit", None))
                break

            action_by_id = {
                1: "volume_up",
                2: "volume_down",
                3: "mute",
                5: "brightness_up",
                6: "brightness_down",
            }

            action = action_by_id.get(hotkey_id)

            if action is None:
                continue

            try:
                result = execute_action(action)
                UI_EVENTS.put(("osd", (action, result)))

            except Exception as exc:
                log_message(f"Hotkey action failed: {exc}")

                for item in DDC_DIAGNOSTICS:
                    log_message(item)

                UI_EVENTS.put(("error", action))

    except Exception as exc:
        log_message(f"Global hotkey listener failed: {exc}")
        UI_EVENTS.put(("error", "listener"))

    finally:
        HOTKEY_READY.set()

        for hotkey_id in registered:
            user32.UnregisterHotKey(None, hotkey_id)

        registered.clear()
        HOTKEY_THREAD_ID = 0


def request_hotkey_state(enabled: bool) -> bool:
    """Ask the listener thread to enable or disable global hotkeys."""
    if not HOTKEY_THREAD_ID:
        log_message("Hotkey listener is not available.")
        return False

    result = user32.PostThreadMessageW(
        HOTKEY_THREAD_ID, WM_APP_SET_HOTKEYS, int(enabled), 0
    )

    if not result:
        log_message(f"Unable to update hotkey state: {ctypes.get_last_error()}")

    return bool(result)


class OnScreenDisplay(QWidget):
    """Compact, always-on-top Qt OSD shown after volume/brightness changes."""

    WIDTH = 360
    HEIGHT = 112
    DISPLAY_MS = 1450

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setWindowTitle("Volume and Brightness OSD")
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowOpacity(0.97)

        outer = QFrame(self)
        outer.setObjectName("osdCard")
        outer.setGeometry(0, 0, self.WIDTH, self.HEIGHT)
        layout = QHBoxLayout(outer)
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
        self.progress.setValue(50)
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

    def show_osd(
        self,
        title: str,
        value: str,
        percent: int,
        icon: str,
        accent: str,
        hint: str,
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

        self.showNormal()
        self.raise_()
        duration = setting_int("osd_duration_ms", self.DISPLAY_MS, 300, 10000)
        self.hide_timer.start(duration)

    @staticmethod
    def _percent_from_message(message: str) -> int:
        if "%" in message:
            try:
                return max(
                    0, min(100, int(message.rsplit(":", 1)[-1].strip().rstrip("%")))
                )
            except ValueError:
                return 0
        return 0

    def show_action(self, action: str, message: str) -> None:
        if not bool(SETTINGS.get("osd_enabled", True)):
            return

        if action.startswith("volume_"):
            percent = self._percent_from_message(message)
            icon = "🔉" if percent <= 35 else "🔊"
            self.show_osd(
                "Volume", f"{percent}%", percent, icon, "#5795ff", "Master output level"
            )
            return

        if action == "mute":
            if message == "Volume muted":
                self.show_osd(
                    "Volume", "Muted", 0, "🔇", "#5795ff", "Master output muted"
                )
            else:
                percent = self._percent_from_message(message)
                self.show_osd(
                    "Volume",
                    f"{percent}%",
                    percent,
                    "🔊",
                    "#5795ff",
                    "Master output unmuted",
                )
            return

        if action.startswith("brightness_"):
            percent = self._percent_from_message(message)
            if percent == 0 and LAST_BRIGHTNESS_PERCENT is not None:
                percent = LAST_BRIGHTNESS_PERCENT
            self.show_osd(
                "Brightness",
                f"{percent}%",
                percent,
                "☀",
                "#f5b942",
                "External monitor · DDC/CI",
            )

    def show_error(self, action: str) -> None:
        if not bool(SETTINGS.get("osd_enabled", True)):
            return
        is_brightness = action.startswith("brightness_")
        title = "BRIGHTNESS UNAVAILABLE" if is_brightness else "VOLUME UNAVAILABLE"
        self.show_osd(
            title, "!", 0, "!", "#ef6464", "See diagnostic log for details", error=True
        )


def get_system_information() -> dict[str, str]:
    """Read Windows edition, display version, build, revision and architecture."""
    info = {
        "Operating system": platform.system() or "Windows",
        "Edition": "Unknown",
        "Version": platform.version(),
        "Display version": "Unknown",
        "Build": "Unknown",
        "Revision (UBR)": "Unknown",
        "Architecture": platform.machine() or "Unknown",
    }
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
        ) as key:
            for registry_name, display_name in (
                ("ProductName", "Edition"),
                ("DisplayVersion", "Display version"),
                ("CurrentBuildNumber", "Build"),
                ("UBR", "Revision (UBR)"),
            ):
                try:
                    value, _ = winreg.QueryValueEx(key, registry_name)
                    info[display_name] = str(value)
                except OSError:
                    pass
    except OSError as exc:
        log_message(f"Could not read Windows version registry values: {exc}")

    try:
        version = sys.getwindowsversion()
        info["Windows API version"] = f"{version.major}.{version.minor}.{version.build}"
    except Exception:
        info["Windows API version"] = "Unavailable"
    return info


def get_physical_monitor_names() -> list[str]:
    """Return monitor descriptions exposed by the Windows physical-monitor API."""
    try:
        dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)
        get_count = dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR
        get_count.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_count.restype = wintypes.BOOL
        get_monitors = dxva2.GetPhysicalMonitorsFromHMONITOR
        get_monitors.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(PHYSICAL_MONITOR),
        ]
        get_monitors.restype = wintypes.BOOL
        destroy = dxva2.DestroyPhysicalMonitors
        destroy.argtypes = [wintypes.DWORD, ctypes.POINTER(PHYSICAL_MONITOR)]
        destroy.restype = wintypes.BOOL
    except (OSError, AttributeError) as exc:
        log_message(f"Physical monitor enumeration unavailable: {exc}")
        return []

    batches = []
    names: list[str] = []

    def callback(hmonitor, _hdc, _rect, _data):
        count = wintypes.DWORD()
        if not get_count(hmonitor, ctypes.byref(count)) or count.value == 0:
            return True
        batch = (PHYSICAL_MONITOR * count.value)()
        if get_monitors(hmonitor, count.value, batch):
            batches.append(batch)
        return True

    enum_callback = MONITORENUMPROC(callback)
    user32.EnumDisplayMonitors.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(RECT),
        MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL
    try:
        if not user32.EnumDisplayMonitors(None, None, enum_callback, 0):
            return []
        for batch in batches:
            for monitor in batch:
                description = monitor.szPhysicalMonitorDescription.strip()
                if description and description not in names:
                    names.append(description)
    except Exception as exc:
        log_message(f"Monitor information query failed: {exc}")
    finally:
        for batch in batches:
            destroy(len(batch), batch)
    return names


# ---------------------------------------------------------------------------
# EDID monitor identification
# ---------------------------------------------------------------------------


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"
DISPLAY_ENUM_PATH = r"SYSTEM\CurrentControlSet\Enum\DISPLAY"

MANUFACTURER_NAMES = {
    "ACR": "Acer",
    "AOC": "AOC",
    "AUS": "ASUS",
    "BNQ": "BenQ",
    "DEL": "Dell",
    "EIZ": "EIZO",
    "GSM": "LG Electronics",
    "HWP": "HP",
    "IVM": "IBM",
    "LEN": "Lenovo",
    "NEC": "NEC",
    "PHI": "Philips",
    "SAM": "Samsung",
    "SNY": "Sony",
    "VSC": "ViewSonic",
}


def parse_edid(edid_data: bytes) -> dict[str, object] | None:
    """Decode standard base-block EDID identity and monitor descriptors."""
    if not isinstance(edid_data, (bytes, bytearray)):
        return None
    edid = bytes(edid_data)
    if len(edid) < 128 or edid[:8] != EDID_HEADER:
        return None

    manufacturer_word = (edid[8] << 8) | edid[9]
    manufacturer_id = "".join(
        chr(((manufacturer_word >> shift) & 0x1F) + 64) for shift in (10, 5, 0)
    )
    if not all("A" <= character <= "Z" for character in manufacturer_id):
        manufacturer_id = "Unknown"

    product_code = int.from_bytes(edid[10:12], byteorder="little")
    numeric_serial = int.from_bytes(edid[12:16], byteorder="little")

    monitor_name = ""
    serial_text = ""
    for offset in (54, 72, 90, 108):
        descriptor = edid[offset : offset + 18]
        if len(descriptor) != 18 or descriptor[:3] != b"\x00\x00\x00":
            continue
        descriptor_type = descriptor[3]
        if descriptor_type not in (0xFC, 0xFF):
            continue
        value = descriptor[5:18].decode("ascii", errors="replace")
        value = value.replace("\x00", "").replace("\n", "").replace("\r", "").strip()
        if descriptor_type == 0xFC and value:
            monitor_name = value
        elif descriptor_type == 0xFF and value:
            serial_text = value

    serial_number = serial_text
    if not serial_number and numeric_serial not in (0, 0xFFFFFFFF):
        serial_number = str(numeric_serial)

    manufacturer_name = MANUFACTURER_NAMES.get(manufacturer_id, manufacturer_id)

    return {
        "manufacturer_id": manufacturer_id,
        "manufacturer": manufacturer_name,
        "product_code": product_code,
        "model_name": monitor_name,
        "serial_number": serial_number or "Not provided by monitor",
        "edid_version": f"{edid[18]}.{edid[19]}",
    }


def get_active_monitor_hardware_ids() -> set[str]:
    """Return monitor hardware IDs Windows currently reports as attached."""
    enum_devices = user32.EnumDisplayDevicesW
    enum_devices.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(DISPLAY_DEVICEW),
        wintypes.DWORD,
    ]
    enum_devices.restype = wintypes.BOOL

    active_ids: set[str] = set()
    adapter_index = 0
    while adapter_index < 64:
        adapter = DISPLAY_DEVICEW()
        adapter.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if not enum_devices(None, adapter_index, ctypes.byref(adapter), 0):
            break

        adapter_index += 1
        monitor_index = 0
        while monitor_index < 64:
            monitor = DISPLAY_DEVICEW()
            monitor.cb = ctypes.sizeof(DISPLAY_DEVICEW)
            if not enum_devices(
                adapter.DeviceName, monitor_index, ctypes.byref(monitor), 0
            ):
                break
            monitor_index += 1

            device_parts = monitor.DeviceID.split("\\")
            if (
                len(device_parts) >= 2
                and device_parts[0].upper() == "MONITOR"
                and (monitor.StateFlags & 0x00000003)
            ):
                active_ids.add(device_parts[1].upper())

    return active_ids


def get_edid_monitor_information() -> list[dict[str, object]]:
    """Read EDID identity for active monitors from the Windows device registry.

    If Windows cannot match active monitor IDs, registered EDID records are
    returned with their active state unconfirmed rather than silently omitted.
    """
    try:
        active_ids = get_active_monitor_hardware_ids()
    except (AttributeError, OSError) as exc:
        log_message(f"Could not enumerate active monitor IDs: {exc}")
        active_ids = set()

    records: list[dict[str, object]] = []
    fallback_records: list[dict[str, object]] = []
    seen: set[tuple[str, int, str]] = set()

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, DISPLAY_ENUM_PATH) as root_key:
            device_index = 0
            while True:
                try:
                    hardware_id = winreg.EnumKey(root_key, device_index)
                except OSError:
                    break
                device_index += 1

                is_active = hardware_id.upper() in active_ids if active_ids else None
                if active_ids and not is_active:
                    # Still retain this record as a fallback in case a video
                    # driver does not publish monitor IDs through EnumDisplayDevices.
                    pass

                device_path = DISPLAY_ENUM_PATH + "\\" + hardware_id
                try:
                    with winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE, device_path
                    ) as device_key:
                        instance_index = 0
                        while True:
                            try:
                                instance_name = winreg.EnumKey(
                                    device_key, instance_index
                                )
                            except OSError:
                                break
                            instance_index += 1

                            edid_path = (
                                device_path
                                + "\\"
                                + instance_name
                                + r"\Device Parameters"
                            )
                            try:
                                with winreg.OpenKey(
                                    winreg.HKEY_LOCAL_MACHINE, edid_path
                                ) as parameters_key:
                                    edid_data, _ = winreg.QueryValueEx(
                                        parameters_key, "EDID"
                                    )
                            except OSError:
                                continue

                            parsed = parse_edid(edid_data)
                            if not parsed:
                                log_message(
                                    f"Invalid or unsupported EDID data for {hardware_id}."
                                )
                                continue

                            serial = str(parsed["serial_number"])
                            identity = (
                                hardware_id.upper(),
                                int(cast(Any, parsed["product_code"])),
                                serial,
                            )
                            if identity in seen:
                                continue
                            seen.add(identity)

                            record = dict(parsed)
                            record["hardware_id"] = hardware_id
                            record["instance_id"] = instance_name
                            record["active"] = is_active
                            if is_active:
                                records.append(record)
                            else:
                                fallback_records.append(record)
                except OSError as exc:
                    log_message(f"Could not read EDID device {hardware_id}: {exc}")

    except OSError as exc:
        log_message(f"Could not open the Windows display registry: {exc}")

    # Prefer confirmed active monitors. When Windows does not provide a
    # match, display the EDID records but clearly mark their status unknown.
    return records if records else fallback_records


def get_current_screen_information() -> list[dict[str, object]]:
    """Return Qt's current screen names and desktop resolutions."""
    result: list[dict[str, object]] = []
    try:
        primary = QGuiApplication.primaryScreen()
        for index, screen in enumerate(QGuiApplication.screens(), start=1):
            geometry = screen.geometry()
            result.append(
                {
                    "name": screen.name() or f"Display {index}",
                    "resolution": f"{geometry.width()} × {geometry.height()}",
                    "primary": screen == primary,
                    "scale": screen.devicePixelRatio(),
                }
            )
    except Exception as exc:
        log_message(f"Could not read active screen resolution: {exc}")
    return result


def get_linux_edid_monitor_information() -> list[dict[str, object]]:
    """Read connected monitor hardware information from Linux DRM sysfs."""

    records: list[dict[str, object]] = []
    drm_path = Path("/sys/class/drm")

    if not drm_path.is_dir():
        return records

    for connector_path in sorted(drm_path.glob("card*-*")):
        try:
            status_file = connector_path / "status"
            edid_file = connector_path / "edid"

            status = (
                status_file.read_text(encoding="utf-8").strip()
                if status_file.exists()
                else "unknown"
            )

            if status == "disconnected":
                continue

            if not edid_file.is_file():
                continue

            edid_data = edid_file.read_bytes()
            parsed = parse_edid(edid_data)

            if not parsed:
                continue

            record = dict(parsed)
            record["connector"] = connector_path.name
            record["connection_status"] = status
            records.append(record)

        except OSError as exc:
            log_message(
                f"Could not read EDID from {connector_path.name}: {exc}"
            )
    return records


def get_linux_ddcutil_displays(
    ddcutil_path: str,
) -> tuple[list[dict[str, object]], str]:
    """Detect monitors and extract their DDC/I2C identification."""

    try:
        result = subprocess.run(
            [ddcutil_path, "detect"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    except subprocess.TimeoutExpired:
        return [], "ddcutil detection timed out."

    except OSError as exc:
        return [], str(exc)

    displays: list[dict[str, object]] = []
    current: dict[str, object] | None = None

    for line in result.stdout.splitlines():
        stripped = line.strip()

        if stripped.startswith("Display "):
            number_text = stripped.removeprefix("Display ").strip()

            if number_text.isdigit():
                current = {"display_number": int(number_text)}
                displays.append(current)
                continue

        if current is not None and ":" in stripped:
            key, value = stripped.split(":", 1)
            current[key.strip().lower()] = value.strip()

    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return displays, detail or "ddcutil detection failed."

    if not displays:
        return [], "No MCCS/DDC-capable monitors were detected."

    return displays, ""


def get_linux_ddcutil_brightness(
    ddcutil_path: str,
    display_number: int,
) -> tuple[dict[str, int] | None, str]:
    """Read monitor brightness using DDC/CI VCP feature 0x10."""

    try:
        result = subprocess.run(
            [
                ddcutil_path,
                "--display",
                str(display_number),
                "getvcp",
                "10",
                "--brief",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    except subprocess.TimeoutExpired:
        return None, "Brightness query timed out."

    except OSError as exc:
        return None, str(exc)

    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return None, detail or "Brightness query failed."

    for line in result.stdout.splitlines():
        fields = line.strip().split()

        if len(fields) < 3 or fields[0].upper() != "VCP":
            continue

        feature_code = fields[1].lower().removeprefix("0x")

        if feature_code != "10":
            continue

        if fields[2].upper() == "ERR":
            return None, "VCP 0x10 is not supported or could not be read."

        if fields[2].upper() != "C" or len(fields) < 5:
            continue

        try:
            current = int(fields[3])
            maximum = int(fields[4])

            if maximum <= 0:
                return None, "Monitor reported an invalid brightness maximum."

            return {
                "current": current,
                "maximum": maximum,
                "percent": round(current * 100 / maximum),
            }, ""

        except ValueError:
            return None, "Could not parse the brightness response."

    return None, "No VCP 0x10 brightness response was returned."


def format_linux_monitor_information() -> str:
    """Build detailed Linux display and monitor hardware information."""

    lines: list[str] = []

    screens = get_current_screen_information()
    edid_monitors = get_linux_edid_monitor_information()

    ddcutil_path = shutil.which("ddcutil")
    ddc_displays: list[dict[str, object]] = []
    ddc_error = ""

    if ddcutil_path:
        ddc_displays, ddc_error = get_linux_ddcutil_displays(ddcutil_path)

    # ---------------------------------------------------------
    # Active desktop screens
    # ---------------------------------------------------------

    if screens:
        for index, screen in enumerate(screens, start=1):
            primary = " (Primary)" if screen["primary"] else ""

            lines.append(
                f"\nDisplay {index}: {screen['name']}{primary}"
            )
            lines.append(f"Resolution: {screen['resolution']}")
            lines.append(f"Scaling: {screen['scale']}x")
    else:
        lines.append("No active Qt display information available.")

    # ---------------------------------------------------------
    # Find the corresponding ddcutil monitor
    # ---------------------------------------------------------

    def find_ddc_display(
        monitor: dict[str, object],
    ) -> dict[str, object] | None:

        connector = str(monitor.get("connector", "")).strip()
        model = str(monitor.get("model_name", "")).strip().lower()

        # Best match: DRM connector name.
        if connector:
            for display in ddc_displays:
                if str(display.get("drm connector", "")).strip() == connector:
                    return display

        # Alternative match: monitor model.
        if model:
            for display in ddc_displays:
                ddc_model = str(display.get("model", "")).strip().lower()

                if ddc_model and (
                    model in ddc_model or ddc_model in model
                ):
                    return display

        # Single-monitor fallback.
        if len(edid_monitors) == 1 and len(ddc_displays) == 1:
            return ddc_displays[0]

        return None

    used_ddc_displays: set[int] = set()

    # ---------------------------------------------------------
    # Physical monitor hardware information
    # ---------------------------------------------------------

    lines.append("\n\nMONITOR HARDWARE INFORMATION")
    lines.append("=" * 32)

    if not edid_monitors:
        lines.append("EDID hardware information is unavailable.")

    for index, monitor in enumerate(edid_monitors, start=1):
        manufacturer = str(monitor.get("manufacturer", "Unknown"))
        manufacturer_id = str(
            monitor.get("manufacturer_id", "Unknown")
        )

        model = str(monitor.get("model_name", "")).strip()
        if not model:
            model = "Model name not provided by monitor"

        product_code = monitor.get("product_code", 0)

        try:
            product_code_text = (
                f"0x{int(product_code):04X} ({product_code})"
            )
        except (TypeError, ValueError):
            product_code_text = str(product_code)

        serial = str(
            monitor.get("serial_number", "Not provided by monitor")
        )

        lines.append(f"\nMonitor {index}: {manufacturer} {model}")
        lines.append(
            f"Manufacturer: {manufacturer} ({manufacturer_id})"
        )
        lines.append(f"Model: {model}")
        lines.append(f"Product code: {product_code_text}")
        lines.append(f"Serial number: {serial}")
        lines.append(
            f"EDID version: {monitor.get('edid_version', 'Unknown')}"
        )

        connector = str(monitor.get("connector", "Unknown"))
        connection_status = str(
            monitor.get("connection_status", "Unknown")
        )

        lines.append(f"DRM connector: {connector}")
        lines.append(f"Connection status: {connection_status}")

        # -----------------------------------------------------
        # DDC/CI and brightness information
        # -----------------------------------------------------

        ddc_display = find_ddc_display(monitor)

        if ddc_display is None:
            if not ddcutil_path:
                lines.append(
                    "DDC/CI: Cannot inspect (ddcutil is not installed)."
                )
            elif ddc_error:
                lines.append(
                    "DDC/CI detection: "
                    + ddc_error.splitlines()[0]
                )
            else:
                lines.append(
                    "DDC/CI: No matching monitor detected by ddcutil."
                )

            continue

        display_number = int(ddc_display["display_number"])
        used_ddc_displays.add(display_number)

        i2c_bus = str(ddc_display.get("i2c bus", "Unknown"))
        ddc_model = str(ddc_display.get("model", "Unknown"))
        vcp_version = str(ddc_display.get("vcp version", "Unknown"))

        lines.append("\nDDC/CI INFORMATION")
        lines.append(f"DDC monitor model: {ddc_model}")
        lines.append(f"I2C bus: {i2c_bus}")

        lines.append(
            f"MCCS / VCP version: {vcp_version}"
        )

        brightness, brightness_error = get_linux_ddcutil_brightness(
            ddcutil_path,
            display_number,
        )

        if brightness:
            lines.append(
                "DDC/CI status: Responsive"
            )
            lines.append(
                "Brightness VCP 0x10: Supported"
            )
            lines.append(
                "Current brightness: "
                f"{brightness['current']}/{brightness['maximum']} "
                f"({brightness['percent']}%)"
            )
        else:
            lines.append(
                "DDC/CI monitor detection: Successful"
            )
            lines.append(
                "Brightness VCP 0x10: Unavailable"
            )
            lines.append(
                f"Brightness query details: {brightness_error}"
            )

    # ---------------------------------------------------------
    # DDC displays not matched to an EDID connector
    # ---------------------------------------------------------

    unmatched = [
        display
        for display in ddc_displays
        if int(display["display_number"]) not in used_ddc_displays
    ]

    if unmatched:
        lines.append("\n\nADDITIONAL DDC-CAPABLE DISPLAYS")

        for display in unmatched:
            number = int(display["display_number"])

            lines.append(f"\nDDC Display {number}")
            lines.append(
                f"Model: {display.get('model', 'Unknown')}"
            )
            lines.append(
                f"I2C bus: {display.get('i2c bus', 'Unknown')}"
            )
            lines.append(
                f"DRM connector: {display.get('drm connector', 'Unknown')}"
            )
            lines.append(
                f"VCP version: {display.get('vcp version', 'Unknown')}"
            )

            brightness, error = get_linux_ddcutil_brightness(
                ddcutil_path,
                number,
            )

            if brightness:
                lines.append(
                    f"Brightness: {brightness['current']}/"
                    f"{brightness['maximum']} "
                    f"({brightness['percent']}%)"
                )
            else:
                lines.append(f"Brightness unavailable: {error}")

    # ---------------------------------------------------------
    # DDC/CI diagnostic
    # ---------------------------------------------------------

    if not ddcutil_path:
        lines.append(
            "\nDDC/CI diagnostic: ddcutil command not found."
        )
    elif not ddc_displays and ddc_error:
        lines.append(
            "\nDDC/CI diagnostic: "
            + ddc_error.splitlines()[0]
        )

    return "\n".join(lines)


def format_monitor_information() -> str:
    """Build readable monitor details from EDID, DDC names, and Qt screens."""
    if IS_LINUX:
        return format_linux_monitor_information()

    edid_monitors = get_edid_monitor_information()
    physical_names = get_physical_monitor_names()
    screens = get_current_screen_information()

    sections: list[str] = []

    for index, monitor in enumerate(edid_monitors, start=1):
        manufacturer = str(monitor.get("manufacturer", "Unknown"))
        model = str(monitor.get("model_name", "")).strip()
        physical_name = (
            physical_names[index - 1] if index <= len(physical_names) else ""
        )
        if not model:
            model = physical_name or "Model name not provided by monitor"
        elif manufacturer and manufacturer.lower() not in model.lower():
            model = f"{manufacturer} {model}"

        active = monitor.get("active")
        if active is True:
            connection_status = "Connected (Windows active-device match)"
        elif active is False:
            connection_status = "Registered EDID record; active status not confirmed"
        else:
            connection_status = "EDID found; active status unavailable"

        lines = [
            f"Monitor {index}: {model}",
            f"Status: {connection_status}",
            f"Manufacturer: {manufacturer} ({monitor.get('manufacturer_id', 'Unknown')})",
            (
                "Product code: "
                f"0x{int(cast(Any, monitor.get('product_code', 0))):04X} "
                f"({monitor.get('product_code', 0)})"
            ),
            f"Serial number: {monitor.get('serial_number', 'Not provided by monitor')}",
            f"EDID version: {monitor.get('edid_version', 'Unknown')}",
            f"Windows device ID: {monitor.get('hardware_id', 'Unknown')}",
        ]
        if physical_name:
            lines.append(f"Windows physical-monitor description: {physical_name}")
        sections.append("\n".join(lines))

    if not sections:
        if physical_names:
            sections.append(
                "Windows physical-monitor descriptions:\n"
                + "\n".join(f"• {name}" for name in physical_names)
                + "\n\nEDID identification data was not available."
            )
        else:
            sections.append(
                "Windows did not return EDID or physical-monitor details. "
                "Check the display connection and graphics driver."
            )

    if screens:
        screen_lines = ["Active display resolution(s):"]
        for screen in screens:
            primary_label = " (Primary)" if screen["primary"] else ""
            screen_lines.append(
                f"{screen['name']}: {screen['resolution']}{primary_label}"
            )
        sections.append("\n".join(screen_lines))

    sections.append(
        "Connection type: Not encoded in EDID; Windows connection-type "
        "detection can be added separately."
    )
    return "\n\n".join(sections)


def _send_linux_background_command(
    command: str,
    timeout_ms: int = 1000,
) -> dict | None:
    """Send a newline-delimited JSON command to the Linux background worker."""

    socket_path = APP_DATA_DIR / "background.sock"
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    try:
        client.settimeout(max(timeout_ms, 1) / 1000.0)
        client.connect(str(socket_path))

        payload = (json.dumps({"command": command}) + "\n").encode("utf-8")
        client.sendall(payload)

        response_data = bytearray()

        while b"\n" not in response_data and len(response_data) < 65536:
            chunk = client.recv(4096)

            if not chunk:
                break

            response_data.extend(chunk)

        if not response_data:
            return None

        response_line = bytes(response_data).split(b"\n", 1)[0]
        response = json.loads(response_line.decode("utf-8"))

        return response if isinstance(response, dict) else None

    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log_message(f"Linux background IPC command '{command}' failed: {exc}")
        return None

    finally:
        client.close()


def send_background_command(command: str, timeout_ms: int = 1000) -> dict | None:
    """Send one newline-delimited JSON command to Background.exe."""
    if IS_LINUX:
        return _send_linux_background_command(command, timeout_ms)

    socket = QLocalSocket()
    socket.connectToServer(BACKGROUND_SERVER_NAME)
    if not socket.waitForConnected(timeout_ms):
        socket.abort()
        return None

    try:
        payload = (json.dumps({"command": command}) + "\n").encode("utf-8")
        if socket.write(payload) < 0:
            return None
        if not socket.waitForBytesWritten(timeout_ms):
            return None

        response_data = bytearray()
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while b"\n" not in response_data:
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0 or not socket.waitForReadyRead(remaining):
                break
            response_data.extend(socket.readAll().data())

        if not response_data:
            return None
        response_line = bytes(response_data).split(b"\n", 1)[0]
        response = json.loads(response_line.decode("utf-8"))
        return response if isinstance(response, dict) else None
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log_message(f"Background IPC command '{command}' failed: {exc}")
        return None
    finally:
        socket.disconnectFromServer()
        if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            socket.waitForDisconnected(100)


def is_background_running() -> bool:
    response = send_background_command("ping", timeout_ms=350)
    return bool(response and response.get("ok") and response.get("state") == "running")


def _background_launch_command() -> tuple[str, list[str], str] | None:
    """Return the correct background process command for dev or frozen mode."""
    if IS_LINUX:
        if getattr(sys, "frozen", False):
            background_exe = PROJECT_ROOT / LINUX_BACKGROUND_EXE_NAME

            if background_exe.is_file():
                return str(background_exe), [], str(PROJECT_ROOT)

            return None

        background_script = (
            PROJECT_ROOT / "background" / "vbhku_bgwrkr_linux.py"
        )

        if not background_script.is_file():
            return None

        return (
            str(Path(sys.executable).resolve()),
            [str(background_script)],
            str(PROJECT_ROOT),
        )

    if getattr(sys, "frozen", False):
        background_exe = PROJECT_ROOT / BACKGROUND_EXE_NAME
        if background_exe.is_file():
            return str(background_exe), [], str(PROJECT_ROOT)
        return None

    background_script = PROJECT_ROOT / "background" / "vbhku_bgwrkr.py"
    if not background_script.is_file():
        return None

    python_exe = Path(sys.executable).resolve()
    pythonw_exe = python_exe.with_name("pythonw.exe")
    launcher = pythonw_exe if pythonw_exe.is_file() else python_exe
    return str(launcher), [str(background_script)], str(PROJECT_ROOT)


def start_background_process(timeout_seconds: float = 5.0) -> tuple[bool, str]:
    """Start Background.exe (installed) or background/main.py (development)."""
    if is_background_running():
        timeout = 15000 if IS_LINUX else 1000
        send_background_command("reload_settings", timeout_ms=timeout)
        return True, "Background process is already running."

    launch = _background_launch_command()
    if launch is None:
        if IS_LINUX:
            expected = PROJECT_ROOT / "background" / "vbhku_bgwrkr_linux.py"
        elif getattr(sys, "frozen", False):
            expected = PROJECT_ROOT / BACKGROUND_EXE_NAME
        else:
            expected = PROJECT_ROOT / "background" / "vbhku_bgwrkr.py"
        return False, f"Background program was not found:\n{expected}"

    program, arguments, working_directory = launch
    try:
        result = QProcess.startDetached(program, arguments, working_directory)
        started = bool(result[0]) if isinstance(result, tuple) else bool(result)
        if not started:
            return False, "Could not start the background process."
    except Exception as exc:
        log_message(f"Could not launch Background process: {exc}")
        return False, str(exc)

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = send_background_command("ping", timeout_ms=250)
        if response and response.get("ok"):
            # The Linux worker loads settings during initialization.
            # Keep the existing Windows reload behavior unchanged.
            if IS_WINDOWS:
                send_background_command("reload_settings", timeout_ms=500)

            log_message("Background process started and connected over IPC.")
            return True, "Background process started."
        time.sleep(0.1)

    return False, (
        "Background process was launched, but its IPC server did not become ready. "
        "Check volume_hotkeys.log for Background diagnostics."
    )


def apply_background_state(enabled: bool) -> tuple[bool, str]:
    """Start/reload Background when enabled, or ask it to exit when disabled."""
    if enabled:
        if is_background_running():
            timeout = 15000 if IS_LINUX else 1000
            response = send_background_command(
                "reload_settings",
                timeout_ms=timeout,
            )
            if response and response.get("ok"):
                return True, "Background settings reloaded."
            return False, "Background is running but did not accept the reload command."
        return start_background_process()

    response = send_background_command("shutdown")
    if response is None:
        return True, "Background process is already stopped."
    if response.get("ok"):
        return True, "Background shutdown requested."
    return False, str(response.get("error", "Background shutdown failed."))


def _desktop_exec_quote(argument: str) -> str:
    """Quote an argument for a freedesktop .desktop Exec entry."""
    argument = (
        argument.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{argument}"'


def set_linux_background_startup(enabled: bool) -> tuple[bool, str]:
    """Manage the Linux XFCE autostart entry without replacing the launcher."""

    launcher = PROJECT_ROOT / "run_vbhku.sh"

    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    autostart_dir = config_home / "autostart"
    desktop_file = autostart_dir / "vbhk-utility.desktop"

    try:
        if not enabled:
            desktop_file.unlink(missing_ok=True)
            log_message("Linux background startup disabled.")
            return True, "Linux background startup disabled."

        # Preserve the existing launcher and its contents.
        if not launcher.is_file():
            return False, (f"Linux launcher was not found:\n{launcher}")

        # Make sure the existing launcher is executable.
        launcher.chmod(launcher.stat().st_mode | 0o100)

        exec_command = "/bin/bash " + _desktop_exec_quote(str(launcher.resolve()))

        desktop_content = "\n".join(
            [
                "[Desktop Entry]",
                "Type=Application",
                "Version=1.0",
                "Name=VBHK Utility Background",
                "Comment=Start VBHK Utility background worker",
                f"Exec={exec_command}",
                "Terminal=false",
                "StartupNotify=false",
                "X-GNOME-Autostart-enabled=true",
                "",
            ]
        )

        autostart_dir.mkdir(parents=True, exist_ok=True)

        # Write atomically so an interrupted save cannot leave a partial file.
        temporary_file = desktop_file.with_name(desktop_file.name + ".tmp")
        temporary_file.write_text(
            desktop_content,
            encoding="utf-8",
        )
        temporary_file.replace(desktop_file)

        log_message(f"Linux background startup registered: {desktop_file}")

        return True, "Linux background startup enabled."

    except OSError as exc:
        log_message(f"Linux background startup update failed: {exc}")
        return False, str(exc)


def set_background_startup(enabled: bool) -> tuple[bool, str]:
    """Register Background EXE, or replace stale EXE registration with Python."""
    if IS_LINUX:
        return set_linux_background_startup(enabled)

    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_REGISTRY_KEY) as key:
            if not enabled:
                try:
                    winreg.DeleteValue(key, STARTUP_VALUE_NAME)
                except FileNotFoundError:
                    pass

                log_message("Background startup disabled.")
                return True, "Background startup disabled."

            # Locate Background EXE.
            if getattr(sys, "frozen", False):
                exe_candidates = [
                    Path(sys.executable).resolve().parent / BACKGROUND_EXE_NAME
                ]
            else:
                exe_candidates = [
                    PROJECT_ROOT / BACKGROUND_EXE_NAME,
                    PROJECT_ROOT / "dist" / BACKGROUND_EXE_NAME,
                ]

            background_exe = next(
                (path for path in exe_candidates if path.is_file()),
                None,
            )

            if background_exe:
                # EXE exists: register it.
                command = [str(background_exe)]
                log_message(f"Using Background EXE: {background_exe}")

            else:
                # EXE missing: remove the stale EXE registration immediately.
                try:
                    winreg.DeleteValue(key, STARTUP_VALUE_NAME)
                    log_message("Removed stale Background EXE startup registration.")
                except FileNotFoundError:
                    pass

                # Locate Python background script.
                background_script = PROJECT_ROOT / "background" / "vbhku_bgwrkr.py"

                if not background_script.is_file():
                    log_message(
                        f"Background Python script not found: {background_script}"
                    )
                    return False, (
                        "Background EXE and Python script were not found.\n\n"
                        f"{background_script}"
                    )

                # Locate Python without console window where possible.
                if not getattr(sys, "frozen", False):
                    python_exe = Path(sys.executable).resolve()
                    pythonw_exe = python_exe.with_name("pythonw.exe")

                    launcher = pythonw_exe if pythonw_exe.is_file() else python_exe

                else:
                    import shutil

                    launcher = shutil.which("pythonw.exe")

                    if not launcher:
                        python_exe = shutil.which("python.exe")

                        if python_exe:
                            sibling = Path(python_exe).with_name("pythonw.exe")
                            launcher = str(sibling) if sibling.is_file() else python_exe

                    if not launcher:
                        launcher = shutil.which("pyw.exe")

                    if not launcher:
                        return False, (
                            "Background EXE is missing and no Python interpreter "
                            "was found for the script fallback."
                        )

                command = [str(launcher), str(background_script)]

                log_message(
                    f"Using Python Background fallback: {launcher} {background_script}"
                )

            # Write the selected startup command.
            startup_command = subprocess.list2cmdline(command)

            winreg.SetValueEx(
                key,
                STARTUP_VALUE_NAME,
                0,
                winreg.REG_SZ,
                startup_command,
            )

            log_message(f"Background startup registered: {startup_command}")

        return True, "Background startup updated successfully."

    except Exception as exc:
        log_message(f"Background startup registration failed: {exc}")
        return False, str(exc)


# --------------------------------------------------------------------------- #
# qt stylesheet for dark mode                                                 #
# --------------------------------------------------------------------------- #

DARK_STYLESHEET = """
QWidget {
    color: #e8eaf0;
    font-family: "Segoe UI";
    font-size: 9pt;
}
QMainWindow, QWidget#centralPanel, QWidget#page {
    background: #080a0e;
}
QFrame#titleBar {
    background: #000000;
    border: none;
    border-bottom: 0px;
    min-height: 38px;
    max-height: 38px;
}
QLabel#appTitle {
    color: #e8eaf0;
    background: transparent;
    font-size: 9pt;
    font-weight: 700;
}
QLabel#versionBadge {
    color: #00df8a;
    background: #00351f;
    border-radius: 9px;
    padding: 3px 9px;
    font-size: 8pt;
    font-weight: 700;
}
QPushButton#minimizeButton, QPushButton#closeButton {
    color: #dce3ed;
    background: transparent;
    border: none;
    border-radius: 5px;
    padding: 0px;
    min-width: 38px;
    max-width: 38px;
    min-height: 26px;
    max-height: 26px;
    font-family: "Segoe UI";
    font-size: 14pt;
    font-weight: 500;
}
QPushButton#minimizeButton:hover {
    color: #ffffff;
    background: #35445a;
}
QPushButton#closeButton:hover {
    color: #ffffff;
    background: #c42b3a;
}
QPushButton#minimizeButton:pressed {
    background: #43536b;
}
QPushButton#closeButton:pressed {
    background: #9f1f2c;
}
QTabWidget::pane {
    border: none;
    background: #080a0e;
    top: 0px;
}
QTabBar {
    background: #182232;
}
QTabBar::tab {
    color: #d5dbe5;
    background: #202d40;
    border: none;
    border-radius: 7px;
    padding: 9px 15px;
    margin: 5px 3px 5px 3px;
    min-height: 18px;
    font-weight: 600;
}
QTabBar::tab:selected {
    color: #ffffff;
    background: #394b67;
}
QTabBar::tab:hover:!selected {
    background: #2b3a50;
}
QLabel#pageTitle {
    font-size: 11pt;
    font-weight: 700;
    color: #e8eaf0;
    background: transparent;
}
QFrame#sectionCard {
    background: #0b0e13;
    border: 1px solid #202834;
    border-radius: 9px;
}
QLabel#sectionTitle {
    color: #e8eaf0;
    font-weight: 700;
    font-size: 10pt;
    background: transparent;
}
QLabel#mutedText, QLabel#rowDescription {
    color: #a6afbd;
    background: transparent;
}
QLabel#statusPill {
    color: #00df8a;
    background: #00351f;
    border-radius: 10px;
    padding: 3px 9px;
    font-size: 8pt;
    font-weight: 700;
}
QLabel#statusPill[warning="true"] {
    color: #ffc75e;
    background: #49330a;
}
QLabel#statusPill[error="true"] {
    color: #ff8c8c;
    background: #4b171b;
}
QCheckBox {
    spacing: 9px;
    color: #e8eaf0;
    background: transparent;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #596579;
    border-radius: 4px;
    background: #151b25;
}
QCheckBox::indicator:checked {
    background: #2864e8;
    border: 1px solid #4280ff;
}
QSpinBox, QComboBox {
    color: #e8eaf0;
    background: #151c28;
    border: 1px solid #364255;
    border-radius: 6px;
    padding: 6px 8px;
    min-width: 86px;
}
QSpinBox:focus, QComboBox:focus {
    border: 1px solid #4f8cff;
}
QPushButton {
    color: #e8eaf0;
    background: #263346;
    border: 1px solid #38465b;
    border-radius: 7px;
    padding: 8px 15px;
    font-weight: 600;
}
QPushButton:hover {
    background: #31435d;
}
QPushButton:pressed {
    background: #1e55c6;
}
QPushButton#saveButton {
    color: #ffffff;
    background: #2864e8;
    border: none;
    padding: 9px 17px;
}
QPushButton#saveButton:hover {
    background: #3977fa;
}
QFrame#footer {
    background: #202b3b;
    border: none;
}
QLabel#saveStatus {
    color: #a6afbd;
    background: transparent;
}
QScrollArea {
    border: none;
    background: transparent;
}
"""


class WindowTitleBar(QFrame):
    """Minimal custom title bar with drag, minimize and close controls."""

    def __init__(self, window: QMainWindow) -> None:
        super().__init__(window)
        self._window = window
        self._drag_offset = None
        self.setObjectName("titleBar")
        self.setFixedHeight(38)

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFrameShadow(QFrame.Shadow.Plain)
        self.setLineWidth(0)
        self.setMidLineWidth(0)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 3, 8, 3)
        layout.setSpacing(8)

        self.title_label = QLabel(APP_TITLE)
        self.title_label.setObjectName("appTitle")

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(24, 24)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        icon_path = resource_path(os.path.join("..", "Assets", "vbhk_titlebar.png"))
        print(os.path.exists(icon_path), icon_path)

        icon_pixmap = QPixmap(icon_path)

        if not icon_pixmap.isNull():
            self.icon_label.setPixmap(
                icon_pixmap.scaled(
                    QSize(24, 24),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            log_message(f"Could not load title bar icon: {icon_path}")

        layout.addWidget(self.icon_label)

        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(self.title_label)

        layout.addStretch(1)

        self.version_label = QLabel(f"v{APP_VERSION}")
        self.version_label.setObjectName("versionBadge")
        self.version_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(self.version_label)

        self.minimize_button = QPushButton("—")
        self.minimize_button.setObjectName("minimizeButton")
        self.minimize_button.setToolTip("Minimize")
        self.minimize_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.minimize_button.clicked.connect(window.showMinimized)
        layout.addWidget(self.minimize_button)

        self.close_button = QPushButton("×")
        self.close_button.setObjectName("closeButton")
        self.close_button.setToolTip("Close")
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.clicked.connect(window.close)
        layout.addWidget(self.close_button)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint()
                - self._window.frameGeometry().topLeft()
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if (
            self._drag_offset is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self._window.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class MainWindow(QMainWindow):
    """PySide6 control center for the existing Windows hotkey engine."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(
            QIcon(resource_path(os.path.join("..", "Assets", "vbhk.ico")))
        )
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.resize(680, 530)
        self.setMinimumSize(QSize(680, 530))
        self.setStyleSheet(DARK_STYLESHEET)
        self._closing = False
        self._controls: dict[str, QSpinBox] = {}

        central = QWidget()
        central.setObjectName("centralPanel")
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Custom title bar with application name, version, and window controls.
        title_bar = WindowTitleBar(self)
        root_layout.addWidget(title_bar)

        # Tabs
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setExpanding(True)
        self.tabs.setUsesScrollButtons(False)
        root_layout.addWidget(self.tabs, 1)

        self._build_general_tab()
        self._build_volume_tab()
        self._build_brightness_tab()
        self._build_osd_tab()
        self._build_system_tab()

        # Footer
        footer = QFrame()
        footer.setObjectName("footer")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(18, 9, 12, 9)
        self.save_status = QLabel("Ready")
        self.save_status.setObjectName("saveStatus")
        footer_layout.addWidget(self.save_status)
        footer_layout.addStretch(1)
        self.save_button = QPushButton("Save Settings")
        self.save_button.setObjectName("saveButton")
        self.save_button.clicked.connect(self.save_all_settings)
        footer_layout.addWidget(self.save_button)
        footer_layout.addWidget(QSizeGrip(footer), 0, Qt.AlignmentFlag.AlignBottom)
        root_layout.addWidget(footer)

        # The Control Center does not own hotkeys or OSD. Those belong to Background.exe.
        self.background_status_timer = QTimer(self)
        self.background_status_timer.setInterval(1500)
        self.background_status_timer.timeout.connect(self.refresh_general_status)
        self.background_status_timer.start()

        self.refresh_general_status()
        QTimer.singleShot(250, self.ensure_background_if_enabled)
        log_message(
            "PySide6 Control Center created; Background.exe is a separate process."
        )

    def _page(self, tab_name: str, page_title: str) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(25, 15, 25, 18)
        layout.setSpacing(12)
        heading = QLabel(page_title)
        heading.setObjectName("pageTitle")
        layout.addWidget(heading)
        self.tabs.addTab(page, tab_name)
        return page, layout

    @staticmethod
    def _section(title: str) -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame()
        frame.setObjectName("sectionCard")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(14, 11, 14, 12)
        layout.setSpacing(9)
        label = QLabel(title)
        label.setObjectName("sectionTitle")
        layout.addWidget(label)
        return frame, layout

    @staticmethod
    def _status_pill(text: str, warning: bool = False, error: bool = False) -> QLabel:
        label = QLabel(text)
        label.setObjectName("statusPill")
        label.setProperty("warning", warning)
        label.setProperty("error", error)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        return label

    def _build_general_tab(self) -> None:
        page, layout = self._page("General", "General settings")

        background_card, background_layout = self._section("Background controls")
        self.background_check = QCheckBox("Enable global hotkeys and OSD")
        self.background_check.setChecked(bool(SETTINGS.get("background_enabled", True)))
        self.background_check.setToolTip(
            "Register or unregister the global volume and brightness shortcuts."
        )
        background_layout.addWidget(self.background_check)
        description = QLabel(
            "Enable global keyboard shortcuts and on-screen notifications."
        )
        description.setObjectName("rowDescription")
        description.setContentsMargins(25, 0, 0, 2)
        background_layout.addWidget(description)

        if IS_LINUX:
            startup_label = "Start background service when Linux starts"
            startup_tooltip = (
                "Automatically launch the background service when you sign in to Linux."
            )
        else:
            startup_label = "Start Background background service when Windows starts"
            startup_tooltip = (
                "Automatically launch Background Service when you sign in to Windows."
            )

        self.startup_check = QCheckBox(startup_label)
        self.startup_check.setChecked(bool(SETTINGS.get(STARTUP_SETTING_KEY, False)))
        self.startup_check.setEnabled(True)
        self.startup_check.setToolTip(startup_tooltip)

        self.startup_check.toggled.connect(self._mark_unsaved)
        background_layout.addWidget(self.startup_check)
        layout.addWidget(background_card)

        status_card, status_layout = self._section("Application status")
        self.hotkey_status = self._add_status_row(status_layout, "Hotkey listener")
        self.osd_status = self._add_status_row(status_layout, "OSD notifications")
        self.background_check.toggled.connect(self._mark_unsaved)
        lb_note1 = QLabel("""
        IMPORTANT:
            IF Hokeys Listener is not showing as running, the hotkeys will not work.
            And if OSD is not showing as enabled, the on-screen notifications will not appear.
        """)
        lb_note1.setObjectName("lbNote")
        status_layout.addWidget(lb_note1)
        layout.addWidget(status_card)
        layout.addStretch(1)

    def _add_status_row(self, layout: QVBoxLayout, label_text: str) -> QLabel:
        row = QHBoxLayout()
        label = QLabel(label_text)
        row.addWidget(label)
        row.addStretch(1)
        pill = self._status_pill("Running")
        row.addWidget(pill)
        layout.addLayout(row)
        return pill

    def _add_spin_row(
        self,
        layout: QVBoxLayout,
        label: str,
        key: str,
        default: int,
        minimum: int = 0,
        maximum: int = 100,
    ) -> None:
        row = QHBoxLayout()
        text_column = QVBoxLayout()
        name = QLabel(label)
        name.setObjectName("rowLabel")
        text_column.addWidget(name)
        row.addLayout(text_column, 1)
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setValue(setting_int(key, default, minimum, maximum))
        spin.setSuffix("%" if maximum == 100 else " ms")
        spin.setFixedWidth(115)
        spin.valueChanged.connect(self._mark_unsaved)
        row.addWidget(spin)
        layout.addLayout(row)
        self._controls[key] = spin

    def _build_volume_tab(self) -> None:
        page, layout = self._page("Volume", "Volume settings")
        card, card_layout = self._section("Master volume range")
        self._add_spin_row(card_layout, "Minimum volume", "volume_min", 0)
        self._add_spin_row(card_layout, "Maximum volume", "volume_max", 100)
        self._add_spin_row(card_layout, "Adjustment step", "volume_step", 1, 1, 100)
        note = QLabel("""
        Changes apply to the default Windows playback device
        Means that if you set the volume to 50%, it will be 50 percent for all applications that
        use the default playback device.

        If set "minimum volume" to 10 and "maximum volume" to 90, the volume will be adjusted
        between 10 and 90 percent. for all applications that use the default playback device.

        **Adjustment step** affects the granularity of volume changes.
        """)
        note.setObjectName("mutedText")
        card_layout.addWidget(note)
        layout.addWidget(card)
        layout.addStretch(1)

    def _build_brightness_tab(self) -> None:
        page, layout = self._page("Brightness", "Brightness settings")
        card, card_layout = self._section("Monitor brightness range")
        self._add_spin_row(card_layout, "Minimum brightness", "brightness_min", 30)
        self._add_spin_row(card_layout, "Maximum brightness", "brightness_max", 100)
        self._add_spin_row(card_layout, "Adjustment step", "brightness_step", 1, 1, 100)
        note = QLabel("""
        Set the minimum and maximum brightness levels for your monitor. The brightness will be
        adjusted between these values.

        IMPORTANT:
        * Only tested on external monitors that support DDC/CI. Laptop displays may not support DDC/CI.
          Only works for monitors that support DDC/CI.
        * Don't set the minimum brightness to 0 or less then 25 or 30, as some monitors may not support it and
          could become unresponsive.
        """)
        note.setObjectName("mutedText")
        note.setWordWrap(True)
        card_layout.addWidget(note)
        layout.addWidget(card)
        layout.addStretch(1)

    def _build_osd_tab(self) -> None:
        page, layout = self._page("OSD", "On-screen display settings")
        card, card_layout = self._section("Notifications")
        self.osd_check = QCheckBox("Show volume and brightness notifications")
        self.osd_check.setChecked(bool(SETTINGS.get("osd_enabled", True)))
        self.osd_check.toggled.connect(self._mark_unsaved)
        card_layout.addWidget(self.osd_check)
        self._add_spin_row(
            card_layout, "Notification duration", "osd_duration_ms", 1450, 300, 10000
        )
        note2 = QLabel("""
        The on-screen display (OSD) shows the current volume or brightness level when you adjust it.
        If you disable this option, the OSD will not appear, but the volume and brightness will still change
        when you use the hotkeys.

        Notification duration is the time in milliseconds that the OSD will be displayed on the screen.
        NOTE: The OSD duration is only a suggestion. The actual display time may be shorter or longer depending
        on the system and other factors.

        IMPORTANT: The OSD feature requires the Background process to be running. If the OSD is not showing,
        check the "Application status" in the General tab to see if the Background process is running.
        """)
        note2.setObjectName("mutedText")
        note2.setWordWrap(True)
        card_layout.addWidget(note2)
        layout.addWidget(card)
        layout.addStretch(1)

    def _build_system_tab(self) -> None:
        page, layout = self._page("System", "Display information")

        # Scroll area
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        # Scrollable content
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(12)

        monitor_card, monitor_layout = self._section("Connected monitors")

        self.monitor_label = QLabel(
            "Display information has not been refreshed."
        )
        self.monitor_label.setWordWrap(True)
        self.monitor_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        monitor_layout.addWidget(self.monitor_label)

        refresh = QPushButton("Refresh display information")
        refresh.clicked.connect(self.refresh_display_information)
        monitor_layout.addWidget(
            refresh,
            0,
            Qt.AlignmentFlag.AlignRight
        )

        content_layout.addWidget(monitor_card)
        content_layout.addStretch(1)
        scroll_area.setWidget(content)

        # Add scroll area to the System tab
        layout.addWidget(scroll_area, 1)
        self.refresh_display_information()

    def refresh_display_information(self) -> None:
        self.monitor_label.setText(format_monitor_information())

    def _mark_unsaved(self, *_args) -> None:
        self.save_status.setText("Unsaved changes")

    def refresh_general_status(self) -> None:
        running = is_background_running()
        self.hotkey_status.setText("Running" if running else "Stopped")
        self.hotkey_status.setProperty("warning", not running)
        self.hotkey_status.style().unpolish(self.hotkey_status)
        self.hotkey_status.style().polish(self.hotkey_status)

        osd_enabled = bool(SETTINGS.get("osd_enabled", True))
        self.osd_status.setText("Enabled" if osd_enabled else "Disabled")
        self.osd_status.setProperty("warning", not osd_enabled)
        self.osd_status.style().unpolish(self.osd_status)
        self.osd_status.style().polish(self.osd_status)

    def ensure_background_if_enabled(self) -> None:
        if not bool(SETTINGS.get("background_enabled", True)):
            self.refresh_general_status()
            return
        if not is_background_running():
            ok, message = start_background_process()
            if not ok:
                self.save_status.setText("Background start failed")
                QMessageBox.warning(self, "Background process", message)
        self.refresh_general_status()

    def save_all_settings(self) -> None:
        candidate = SETTINGS.copy()
        candidate["background_enabled"] = self.background_check.isChecked()
        candidate[STARTUP_SETTING_KEY] = self.startup_check.isChecked()
        candidate["osd_enabled"] = self.osd_check.isChecked()
        for key, widget in self._controls.items():
            candidate[key] = widget.value()

        for prefix in ("volume", "brightness"):
            if candidate[f"{prefix}_min"] > candidate[f"{prefix}_max"]:
                QMessageBox.warning(
                    self,
                    "Invalid range",
                    f"Minimum {prefix} cannot be greater than maximum {prefix}.",
                )
                return

        old_settings = SETTINGS.copy()
        if not save_shared_settings(candidate):
            QMessageBox.critical(
                self, "Save failed", "Could not write shared settings.json."
            )
            return

        SETTINGS.clear()
        SETTINGS.update(candidate)

        ok, message = apply_background_state(bool(candidate["background_enabled"]))
        if not ok:
            # Restore the previous configuration if the requested background
            # state could not be applied, keeping the UI and engine consistent.
            SETTINGS.clear()
            SETTINGS.update(old_settings)
            save_shared_settings(old_settings)
            self.background_check.setChecked(
                bool(old_settings.get("background_enabled", True))
            )
            QMessageBox.warning(self, "Background update failed", message)
            self.refresh_general_status()
            return

        startup_ok, startup_message = set_background_startup(
            bool(candidate[STARTUP_SETTING_KEY])
        )

        if not startup_ok:
            SETTINGS.clear()
            SETTINGS.update(old_settings)
            save_shared_settings(old_settings)

            set_background_startup(bool(old_settings.get(STARTUP_SETTING_KEY, False)))
            apply_background_state(bool(old_settings.get("background_enabled", True)))

            self.background_check.setChecked(
                bool(old_settings.get("background_enabled", True))
            )
            self.startup_check.setChecked(
                bool(old_settings.get(STARTUP_SETTING_KEY, False))
            )

            QMessageBox.warning(self, "Startup update failed", startup_message)
            self.refresh_general_status()
            return

        self.save_status.setText("Settings saved and applied")
        self.refresh_general_status()
        log_message("Settings saved; Background process synchronized over IPC.")

    def closeEvent(self, event) -> None:
        # Closing the Control Center must never stop the separate background engine.
        self.background_status_timer.stop()
        log_message("Control Center closed; Background.exe continues independently.")
        event.accept()


def create_gui() -> int:
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Windows Volume & Brightness Control Center")
    app.setOrganizationName("WindowsVolumeBrightness")
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_STYLESHEET)

    window = MainWindow()
    window.show()
    log_message("Control Center opened; no local hotkey listener was started.")
    return app.exec()


def main() -> int:
    if not (IS_WINDOWS or IS_LINUX):
        print("VBHK Utility supports Windows and Linux only.")
        return 1
    return create_gui()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log_message(f"Fatal application error: {exc}")
        raise

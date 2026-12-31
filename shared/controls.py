from __future__ import annotations
import sys
from typing import Any, Mapping
from .settings import setting_int


if sys.platform == "win32":

    # =========================================
    # WINDOWS IMPLEMENTATION
    # =========================================

    import ctypes
    import os
    import uuid
    import threading
    from ctypes import wintypes
    from typing import cast

    if os.name != "nt":
        raise RuntimeError("windows_controls is supported on Windows only")


    # ---------------------------------------------------------------------------
    # Core Audio / COM declarations
    # ---------------------------------------------------------------------------

    HRESULT = ctypes.c_long
    ULONG = wintypes.ULONG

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


    def check_hresult(hr: int, operation: str) -> None:
        if hr < 0:
            raise OSError(f"{operation} failed (HRESULT 0x{hr & 0xFFFFFFFF:08X}).")


    def com_method(interface: ctypes.c_void_p, index: int, restype, argtypes):
        """Resolve a COM interface method by its vtable index."""
        vtable = ctypes.cast(
            interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        ).contents
        prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        return prototype(vtable[index])


    def release_com(interface: ctypes.c_void_p | None) -> None:
        if interface:
            release = com_method(interface, 2, ULONG, [])
            release(interface)


    class CoreAudioVolume:
        """Context manager for the current default playback endpoint."""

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


    def adjust_volume(direction: int, settings: Mapping[str, Any]) -> str:
        """Adjust master volume using the supplied current settings."""
        minimum = setting_int(settings, "volume_min", 0, 0, 100)
        maximum = setting_int(settings, "volume_max", 100, 0, 100)
        if minimum > maximum:
            minimum, maximum = maximum, minimum
        step_percent = setting_int(settings, "volume_step", 1, 1, 100)

        with CoreAudioVolume() as audio:
            current = audio.get_volume()
            target = max(
                minimum / 100.0,
                min(maximum / 100.0, current + (step_percent / 100.0) * direction),
            )
            if abs(target - current) > 0.000001:
                audio.set_volume(target)
            message = f"Volume: {round(target * 100)}%"
            return message


    def enforce_volume_range(settings: Mapping[str, Any]) -> int | None:
        """Clamp Windows master volume to the configured range.

        Returns the corrected percentage when a correction was made; otherwise
        returns None. This is intended for periodic use by Background.exe.
        """
        minimum = setting_int(settings, "volume_min", 0, 0, 100)
        maximum = setting_int(settings, "volume_max", 100, 0, 100)
        if minimum > maximum:
            minimum, maximum = maximum, minimum

        with CoreAudioVolume() as audio:
            current = audio.get_volume()
            target = max(minimum / 100.0, min(maximum / 100.0, current))
            if abs(target - current) <= 0.00001:
                return None
            audio.set_volume(target)
            return round(target * 100)


    def toggle_mute() -> str:
        """Toggle mute on the current default playback endpoint."""
        with CoreAudioVolume() as audio:
            new_state = not audio.get_muted()
            audio.set_muted(new_state)
            if new_state:
                return "Volume muted"
            return f"Volume unmuted: {round(audio.get_volume() * 100)}%"


    # ---------------------------------------------------------------------------
    # External monitor DDC/CI brightness declarations
    # ---------------------------------------------------------------------------

    DDC_DIAGNOSTICS: list[str] = []
    LAST_BRIGHTNESS_PERCENT: int | None = None
    _DDC_LOCK = threading.RLock()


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


    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(RECT),
        wintypes.LPARAM,
    )


    def _adjust_brightness_ddc_unlocked(
        direction: int, settings: Mapping[str, Any]
    ) -> bool:
        """Adjust external-monitor brightness through MCCS VCP feature 0x10."""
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

                    brightness_min = setting_int(settings, "brightness_min", 25, 0, 100)
                    brightness_max = setting_int(settings, "brightness_max", 100, 0, 100)
                    if brightness_min > brightness_max:
                        brightness_min, brightness_max = brightness_max, brightness_min
                    brightness_step = setting_int(settings, "brightness_step", 1, 1, 100)

                    step = max(1, round(maximum.value * brightness_step / 100))
                    minimum_level = round(maximum.value * brightness_min / 100)
                    maximum_level = round(maximum.value * brightness_max / 100)
                    target = int(current.value) + (step * direction)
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
                            f"{minimum_level}/{maximum.value}, {brightness_min}%)."
                        )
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


    def adjust_brightness_ddc(direction: int, settings: Mapping[str, Any]) -> bool:
        """Adjust brightness while serializing access to the DDC/CI monitor APIs."""
        with _DDC_LOCK:
            return _adjust_brightness_ddc_unlocked(direction, settings)


    def enforce_brightness_range(settings: Mapping[str, Any]) -> list[str]:
        """Clamp DDC/CI monitor brightness to the configured percentage range.

        Returns descriptions of monitors that were corrected. Unsupported
        monitors are skipped; this function does not repeatedly raise for a monitor
        that does not expose MCCS VCP brightness feature 0x10.
        """
        with _DDC_LOCK:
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

            minimum_percent = setting_int(settings, "brightness_min", 25, 0, 100)
            maximum_percent = setting_int(settings, "brightness_max", 100, 0, 100)
            if minimum_percent > maximum_percent:
                minimum_percent, maximum_percent = maximum_percent, minimum_percent

            batches: list[Any] = []
            corrected: list[str] = []

            def collect_monitors(hmonitor, _hdc, _rect, _data) -> bool:
                count = wintypes.DWORD()
                if not get_count(hmonitor, ctypes.byref(count)) or count.value == 0:
                    return True
                batch = (PHYSICAL_MONITOR * count.value)()
                if get_monitors(hmonitor, count.value, batch):
                    batches.append(batch)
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

            try:
                for batch in batches:
                    for monitor in batch:
                        monitor_name = (
                            monitor.szPhysicalMonitorDescription.strip()
                            or "External monitor"
                        )
                        feature_type = wintypes.DWORD()
                        current = wintypes.DWORD()
                        maximum = wintypes.DWORD()
                        if (
                            not get_vcp(
                                monitor.hPhysicalMonitor,
                                0x10,
                                ctypes.byref(feature_type),
                                ctypes.byref(current),
                                ctypes.byref(maximum),
                            )
                            or maximum.value == 0
                        ):
                            continue

                        minimum_level = round(maximum.value * minimum_percent / 100)
                        maximum_level = round(maximum.value * maximum_percent / 100)
                        target = int(current.value)
                        if target < minimum_level:
                            target = minimum_level
                        elif target > maximum_level:
                            target = maximum_level

                        if target == current.value:
                            continue

                        if set_vcp(monitor.hPhysicalMonitor, 0x10, target):
                            corrected.append(
                                f"{monitor_name}: brightness corrected from "
                                f"{round(current.value * 100 / maximum.value)}% to "
                                f"{round(target * 100 / maximum.value)}% "
                                f"(allowed {minimum_percent}-{maximum_percent}%)."
                            )
            finally:
                for batch in batches:
                    destroy_monitors(len(batch), batch)

            return corrected


    def adjust_brightness(direction: int, settings: Mapping[str, Any]) -> str:
        """Adjust external-monitor brightness using DDC/CI VCP code 0x10."""
        if adjust_brightness_ddc(direction, settings):
            if LAST_BRIGHTNESS_PERCENT is not None:
                return f"Brightness: {LAST_BRIGHTNESS_PERCENT}%"
            return "Brightness adjusted."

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


    def execute_action(action: str, settings: Mapping[str, Any]) -> str:
        """Run a volume/brightness action using the supplied shared settings."""
        if action == "volume_up":
            return adjust_volume(+1, settings)
        if action == "volume_down":
            return adjust_volume(-1, settings)
        if action == "mute":
            return toggle_mute()
        if action == "brightness_up":
            return adjust_brightness(+1, settings)
        if action == "brightness_down":
            return adjust_brightness(-1, settings)
        raise ValueError(f"Unknown control action: {action}")

elif sys.platform.startswith("linux"):

    # =========================================
    # LINUX IMPLEMENTATION
    # =========================================

    import subprocess

    from backends.linux.volume import (
        get_volume,
        set_volume,
        change_volume,
    )

    from backends.linux.brightness import (
        get_brightness,
        set_brightness,
        change_brightness,
    )

    # Keep these names available because the background worker uses them
    # for diagnostics and status reporting on both platforms.
    DDC_DIAGNOSTICS: list[str] = []
    LAST_BRIGHTNESS_PERCENT: int | None = None

    def _volume_limits(settings: Mapping[str, Any]) -> tuple[int, int, int]:
        minimum = setting_int(settings, "volume_min", 0, 0, 100)
        maximum = setting_int(settings, "volume_max", 100, minimum, 100)
        step = setting_int(settings, "volume_step", 1, 1, 100)
        return minimum, maximum, step

    def _brightness_limits(settings: Mapping[str, Any]) -> tuple[int, int, int]:
        # 25% is the confirmed safe minimum for the user's Acer V193HQL.
        minimum = setting_int(settings, "brightness_min", 25, 25, 100)
        maximum = setting_int(settings, "brightness_max", 100, minimum, 100)
        step = setting_int(settings, "brightness_step", 1, 1, 100)
        return minimum, maximum, step

    def adjust_volume(direction: int, settings: Mapping[str, Any]) -> str:
        """Adjust Linux master volume using the shared application settings."""
        minimum, maximum, step = _volume_limits(settings)
        current = change_volume(
            step * direction,
            min_volume=minimum,
            max_volume=maximum,
        )
        return f"Volume: {current}%"

    def enforce_volume_range(settings: Mapping[str, Any]) -> int | None:
        """Clamp Linux master volume to the configured range.

        Return the corrected percentage if a correction was made; otherwise
        return None. This matches the Windows backend's public interface.
        """
        minimum, maximum, _step = _volume_limits(settings)
        current = get_volume()
        target = max(minimum, min(maximum, current))

        if target == current:
            return None

        return set_volume(
            target,
            min_volume=minimum,
            max_volume=maximum,
        )

    def toggle_mute() -> str:
        """Toggle mute on the current default PipeWire/PulseAudio sink."""
        try:
            status = subprocess.run(
                ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip().lower()

            if not status.startswith("mute:"):
                raise RuntimeError(
                    f"Unexpected pactl mute response: {status or '<empty>'}"
                )

            subprocess.run(
                ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )

            new_status = subprocess.run(
                ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip().lower()

        except FileNotFoundError as exc:
            raise RuntimeError(
                "pactl is not installed; install PulseAudio utilities."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("pactl mute operation timed out.") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise RuntimeError(detail or "Could not toggle audio mute.") from exc

        if "mute: yes" in new_status:
            return "Volume muted"
        if "mute: no" in new_status:
            return f"Volume unmuted: {get_volume()}%"

        raise RuntimeError(
            f"Could not determine the new mute state: {new_status or '<empty>'}"
        )

    def adjust_brightness_ddc(
        direction: int, settings: Mapping[str, Any]
    ) -> bool:
        """Adjust the default DDC/CI monitor using VCP brightness 0x10."""
        global LAST_BRIGHTNESS_PERCENT

        LAST_BRIGHTNESS_PERCENT = None
        DDC_DIAGNOSTICS.clear()

        try:
            minimum, maximum, step = _brightness_limits(settings)
            current = get_brightness()
            target = max(minimum, min(maximum, current + step * direction))

            if target == current:
                LAST_BRIGHTNESS_PERCENT = current
                limit_name = "maximum" if direction > 0 else "minimum"
                DDC_DIAGNOSTICS.append(
                    f"Monitor brightness is already at its {limit_name} "
                    f"({current}%)."
                )
                return False

            LAST_BRIGHTNESS_PERCENT = set_brightness(
                target,
                min_brightness=minimum,
                max_brightness=maximum,
            )
            DDC_DIAGNOSTICS.append(
                f"Monitor brightness changed from {current}% to "
                f"{LAST_BRIGHTNESS_PERCENT}% (allowed {minimum}-{maximum}%)."
            )
            return True

        except Exception as exc:
            DDC_DIAGNOSTICS.append(str(exc))
            return False

    def enforce_brightness_range(settings: Mapping[str, Any]) -> list[str]:
        """Clamp the detected Linux DDC/CI monitor to the configured range."""
        minimum, maximum, _step = _brightness_limits(settings)
        current = get_brightness()
        target = max(minimum, min(maximum, current))

        if target == current:
            return []

        corrected = set_brightness(
            target,
            min_brightness=minimum,
            max_brightness=maximum,
        )
        return [
            f"Monitor brightness corrected from {current}% to {corrected}% "
            f"(allowed {minimum}-{maximum}%)."
        ]

    def adjust_brightness(direction: int, settings: Mapping[str, Any]) -> str:
        """Adjust Linux external-monitor brightness and return its OSD text."""
        if adjust_brightness_ddc(direction, settings):
            return f"Brightness: {LAST_BRIGHTNESS_PERCENT}%"

        # Reaching a configured limit is not an error; report the current value.
        if LAST_BRIGHTNESS_PERCENT is not None and any(
            "already at its" in item for item in DDC_DIAGNOSTICS
        ):
            return f"Brightness: {LAST_BRIGHTNESS_PERCENT}%"

        details = "\n".join(DDC_DIAGNOSTICS)
        message = "Could not adjust monitor brightness through DDC/CI."
        if details:
            message += "\nMonitor diagnostics: " + details
        raise RuntimeError(message)

    def execute_action(action: str, settings: Mapping[str, Any]) -> str:
        """Run a volume/brightness action using the shared settings."""
        if action == "volume_up":
            return adjust_volume(+1, settings)
        if action == "volume_down":
            return adjust_volume(-1, settings)
        if action == "mute":
            return toggle_mute()
        if action == "brightness_up":
            return adjust_brightness(+1, settings)
        if action == "brightness_down":
            return adjust_brightness(-1, settings)
        raise ValueError(f"Unknown control action: {action}")

else:
    raise RuntimeError("Unsupported operating system")

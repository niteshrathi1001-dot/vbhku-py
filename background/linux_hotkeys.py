"""Linux global hotkeys and notification OSD for VBHK Utility."""

from __future__ import annotations

import queue
import shutil
import subprocess
import threading
import time
from typing import Any, Callable


HOTKEY_SETTING_NAMES = {
    "volume_up": "hotkey_volume_up",
    "volume_down": "hotkey_volume_down",
    "brightness_up": "hotkey_brightness_up",
    "brightness_down": "hotkey_brightness_down",
    "mute": "hotkey_mute",
}

MODIFIER_KEYS = {"ctrl", "alt", "shift", "super"}

SPECIAL_KEYS = {
    "up", "down", "left", "right",
    "page_up", "page_down",
    "home", "end", "insert", "delete",
    "space", "tab", "enter", "esc",
}


def parse_hotkey(value: str) -> frozenset[str]:
    """Parse a shortcut such as ctrl+alt+shift+up."""

    if not isinstance(value, str) or not value.strip():
        raise ValueError("Hotkey cannot be empty.")

    parts = [
        part.strip().lower().replace("<", "").replace(">", "")
        for part in value.split("+")
    ]

    aliases = {
        "control": "ctrl",
        "win": "super",
        "meta": "super",
        "pageup": "page_up",
        "pagedown": "page_down",
    }

    parts = [aliases.get(part, part) for part in parts]

    if len(parts) < 2 or len(set(parts)) != len(parts):
        raise ValueError(f"Invalid hotkey: {value}")

    modifiers = [p for p in parts if p in MODIFIER_KEYS]
    ordinary = [p for p in parts if p not in MODIFIER_KEYS]

    if not modifiers or len(ordinary) != 1:
        raise ValueError(
            "Use one or more modifiers and exactly one normal key."
        )

    key = ordinary[0]

    valid_key = (
        key in SPECIAL_KEYS
        or (len(key) == 1 and key.isalnum())
        or (
            key.startswith("f")
            and key[1:].isdigit()
            and 1 <= int(key[1:]) <= 24
        )
    )

    if not valid_key:
        raise ValueError(f"Unsupported key: {key}")

    return frozenset(parts)


class HotkeyController:
    """Listen for global shortcuts and support holding them."""

    # X11 may generate a release/press pair during auto-repeat.
    # This delay prevents that pair from being interpreted as a real release.
    RELEASE_DEBOUNCE_SECONDS = 0.07

    def __init__(self, settings: dict[str, Any]) -> None:

        self.settings = dict(settings)

        self.bindings = {
            action: parse_hotkey(
                str(settings.get(setting_name, ""))
            )
            for action, setting_name in HOTKEY_SETTING_NAMES.items()
        }

        # Prevent duplicate shortcut assignments.
        registered = {}

        for action, chord in self.bindings.items():

            if chord in registered:
                raise ValueError(
                    f"Hotkey collision between {action} "
                    f"and {registered[chord]}."
                )

            registered[chord] = action

        self.initial_repeat_delay = max(
            0.10,
            int(settings.get("hotkey_repeat_delay_ms", 400)) / 1000
        )

        self.repeat_interval = max(
            0.06,
            int(settings.get("hotkey_repeat_interval_ms", 140)) / 1000
        )

        self._events = queue.SimpleQueue()
        self._action_queue = queue.Queue()

        self._pressed: set[str] = set()
        self._pending_releases: dict[str, float] = {}

        self._active_actions: set[str] = set()
        self._next_repeat: dict[str, float] = {}

        self._listener = None

    @staticmethod
    def _key_token(key: Any) -> str | None:
        """Convert pynput key objects into normalized names."""

        if key is None:
            return None

        char = getattr(key, "char", None)

        if char:
            return str(char).lower()

        name = getattr(key, "name", None)

        if not name:
            rendered = str(key)

            if rendered.startswith("Key."):
                name = rendered[4:]

        if not name:
            return None

        name = str(name).lower()

        aliases = {
            "ctrl_l": "ctrl",
            "ctrl_r": "ctrl",
            "ctrl": "ctrl",

            "alt_l": "alt",
            "alt_r": "alt",
            "alt": "alt",

            "shift_l": "shift",
            "shift_r": "shift",
            "shift": "shift",

            "cmd_l": "super",
            "cmd_r": "super",
            "cmd": "super",

            "pageup": "page_up",
            "pagedown": "page_down",
        }

        return aliases.get(name, name)

    def start(self) -> None:
        """Start the global keyboard listener."""

        try:
            from pynput import keyboard

        except ImportError as exc:
            raise RuntimeError(
                "Global hotkeys require python3-pynput. "
                "Install it with: sudo apt install python3-pynput"
            ) from exc

        def on_press(key: Any, *_extra: Any) -> None:

            token = self._key_token(key)

            if token:
                self._events.put(
                    ("press", token, time.monotonic())
                )

        def on_release(key: Any, *_extra: Any) -> None:

            token = self._key_token(key)

            if token:
                self._events.put(
                    ("release", token, time.monotonic())
                )

        self._listener = keyboard.Listener(
            on_press=on_press,
            on_release=on_release,
        )

        self._listener.start()
        self._listener.wait()

        if not self._listener.is_alive():

            error = getattr(self._listener, "exception", None)

            if error:
                raise RuntimeError(
                    f"Keyboard listener failed: {error}"
                )

            raise RuntimeError(
                "Keyboard listener stopped during startup."
            )

    def stop(self) -> None:
        """Stop the listener."""

        listener = self._listener
        self._listener = None

        if listener is not None:

            try:
                listener.stop()

                if listener is not threading.current_thread():
                    listener.join(timeout=1.5)

            except Exception:
                pass

        self._pressed.clear()
        self._pending_releases.clear()
        self._active_actions.clear()
        self._next_repeat.clear()

    def _queue_action(self, action: str) -> None:
        self._action_queue.put(action)

    def poll_actions(self) -> list[str]:
        """Return shortcut actions due for execution."""

        now = time.monotonic()

        # Process keyboard events.
        while True:

            try:
                event_type, token, event_time = (
                    self._events.get_nowait()
                )

            except queue.Empty:
                break

            if event_type == "press":

                # Cancel a pending release caused by X11 auto-repeat.
                self._pending_releases.pop(token, None)

                was_pressed = token in self._pressed
                self._pressed.add(token)

                if not was_pressed:

                    for action, chord in self.bindings.items():

                        if (
                            chord.issubset(self._pressed)
                            and action not in self._active_actions
                        ):

                            self._active_actions.add(action)

                            self._next_repeat[action] = (
                                now + self.initial_repeat_delay
                            )

                            # Execute immediately on initial press.
                            self._queue_action(action)

            else:

                self._pending_releases[token] = (
                    event_time + self.RELEASE_DEBOUNCE_SECONDS
                )

        # Apply real key releases after the debounce period.
        for token, release_at in list(
            self._pending_releases.items()
        ):

            if now >= release_at:

                self._pending_releases.pop(token, None)
                self._pressed.discard(token)

        # Stop repeating actions after any shortcut key is released.
        for action in list(self._active_actions):

            chord = self.bindings[action]

            if not chord.issubset(self._pressed):

                self._active_actions.discard(action)
                self._next_repeat.pop(action, None)

        # Repeat held shortcuts.
        for action in list(self._active_actions):

            # Mute is a toggle. Never repeat it while held.
            if action == "mute":
                continue

            if now >= self._next_repeat.get(action, now + 1):

                self._queue_action(action)

                # Do not catch up in a burst after a slow DDC operation.
                self._next_repeat[action] = (
                    now + self.repeat_interval
                )

        actions = []

        while True:

            try:
                actions.append(self._action_queue.get_nowait())

            except queue.Empty:
                break

        return actions


class NotificationOSD:
    """Display replaceable notification-style OSD messages."""

    def __init__(self, log: Callable[[str], None]) -> None:

        self._log = log

        self._notification_ids: dict[str, int] = {}

        self._last_error_log = 0.0

    def show(
        self,
        channel: str,
        title: str,
        message: str,
        icon: str,
        settings: dict[str, Any],
    ) -> None:

        if not bool(settings.get("osd_enabled", True)):
            return

        notify_send = shutil.which("notify-send")

        if not notify_send:

            self._log_osd_error(
                "notify-send is not installed."
            )

            return

        duration = max(
            100,
            min(
                30000,
                int(settings.get("osd_duration_ms", 1450))
            )
        )

        command = [
            notify_send,
            "--app-name=VBHK Utility",
            "--expire-time",
            str(duration),
            "--icon",
            icon,
            "--print-id",
        ]

        previous_id = self._notification_ids.get(channel)

        if previous_id:

            command.extend([
                "--replace-id",
                str(previous_id),
            ])

        command.extend([title, message])

        try:

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=2.5,
            )

            if result.returncode != 0:

                detail = (
                    result.stderr
                    or result.stdout
                    or "notify-send failed"
                ).strip()

                self._log_osd_error(detail)
                return

            output = result.stdout.strip()

            if output.isdigit():

                self._notification_ids[channel] = int(output)

        except (OSError, subprocess.TimeoutExpired) as exc:

            self._log_osd_error(str(exc))

    def _log_osd_error(self, message: str) -> None:

        now = time.monotonic()

        if now - self._last_error_log >= 30:

            self._last_error_log = now

            self._log(
                f"OSD notification failed: {message}"
            )

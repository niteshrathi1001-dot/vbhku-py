import os
import json
from pathlib import Path

# =========================================================
# SHARED APPLICATION DATA
# =========================================================

APP_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "VBHK-Utility"
CONFIG_FILE = APP_DATA_DIR / "settings.json"
LOG_FILE = APP_DATA_DIR / "vbhk_utility.log"


# =========================================================
# DEFAULT SETTINGS
# =========================================================

DEFAULT_SETTINGS = {
    "background_enabled": True,
    "start_with_windows": False,
    "volume_min": 0,
    "volume_max": 100,
    "volume_step": 1,
    "brightness_min": 30,
    "brightness_max": 100,
    "brightness_step": 1,
    "osd_enabled": True,
    "osd_duration_ms": 1450,
}


# =========================================================
# LOAD SETTINGS
# =========================================================


def load_settings():
    settings = DEFAULT_SETTINGS.copy()
    try:
        if CONFIG_FILE.exists():
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for key in DEFAULT_SETTINGS:
                    if key in saved:
                        settings[key] = saved[key]

    except (OSError, json.JSONDecodeError) as exc:
        print(f"Settings loading failed: {exc}")

    return settings


# =========================================================
# SAVE SETTINGS
# =========================================================


def save_settings(settings):
    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary_file = CONFIG_FILE.with_suffix(".tmp")

    try:
        temporary_file.write_text(json.dumps(settings, indent=4), encoding="utf-8")
        os.replace(temporary_file, CONFIG_FILE)

        return True

    except OSError as exc:
        print(f"Settings saving failed: {exc}")

        try:
            temporary_file.unlink(missing_ok=True)
        except OSError:
            pass

        return False


# =========================================================
# SAFE INTEGER SETTINGS
# =========================================================


def setting_int(settings, name, default, minimum=0, maximum=100):
    try:
        value = int(settings.get(name, default))
    except (TypeError, ValueError):
        value = default

    return max(minimum, min(maximum, value))

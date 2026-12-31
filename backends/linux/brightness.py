import re
import subprocess


class BrightnessControlError(RuntimeError):
    """Raised when monitor brightness control fails."""


VCP_BRIGHTNESS = "10"


def _run_ddcutil(*args):
    try:
        result = subprocess.run(
            ["ddcutil", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=20
        )
        return result.stdout

    except FileNotFoundError:
        raise BrightnessControlError(
            "ddcutil is not installed."
        )

    except subprocess.TimeoutExpired:
        raise BrightnessControlError(
            "ddcutil operation timed out."
        )

    except subprocess.CalledProcessError as exc:
        error = exc.stderr.strip() or exc.stdout.strip()
        raise BrightnessControlError(
            error or "Monitor brightness control failed."
        )


def _validate_limits(min_brightness, max_brightness):
    if not 0 <= min_brightness <= max_brightness <= 100:
        raise ValueError(
            "Brightness limits must satisfy "
            "0 <= minimum <= maximum <= 100."
        )


def _get_brightness_values():
    """Return the monitor's raw current and maximum brightness values."""

    output = _run_ddcutil("getvcp", VCP_BRIGHTNESS)

    match = re.search(
        r"current value\s*=\s*(\d+)\s*,\s*max value\s*=\s*(\d+)",
        output,
        re.IGNORECASE
    )

    if not match:
        raise BrightnessControlError(
            "Could not determine monitor brightness."
        )

    current = int(match.group(1))
    maximum = int(match.group(2))

    if maximum <= 0:
        raise BrightnessControlError(
            "Monitor reported an invalid maximum brightness."
        )

    return current, maximum


def get_brightness():
    """Return current monitor brightness as an integer percentage."""

    current, maximum = _get_brightness_values()

    return round((current / maximum) * 100)


def set_brightness(
    percent,
    min_brightness=0,
    max_brightness=100
):
    """Set monitor brightness while enforcing configured limits."""

    _validate_limits(min_brightness, max_brightness)

    target_percent = max(
        min_brightness,
        min(max_brightness, round(percent))
    )

    _, hardware_max = _get_brightness_values()

    target_raw = round(
        (target_percent / 100) * hardware_max
    )

    _run_ddcutil(
        "setvcp",
        VCP_BRIGHTNESS,
        str(target_raw)
    )

    return get_brightness()


def change_brightness(
    delta,
    min_brightness=0,
    max_brightness=100
):
    """Increase or decrease monitor brightness by percentage points."""

    _validate_limits(min_brightness, max_brightness)

    current = get_brightness()

    return set_brightness(
        current + delta,
        min_brightness=min_brightness,
        max_brightness=max_brightness
    )

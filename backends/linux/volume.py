import re
import subprocess


class VolumeControlError(RuntimeError):
    """Raised when Linux volume control fails."""


def _run_pactl(*args):
    try:
        result = subprocess.run(
            ["pactl", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=10
        )
        return result.stdout

    except FileNotFoundError:
        raise VolumeControlError(
            "pactl is not installed. Install PulseAudio utilities."
        )

    except subprocess.TimeoutExpired:
        raise VolumeControlError("pactl operation timed out.")

    except subprocess.CalledProcessError as exc:
        error = exc.stderr.strip() or exc.stdout.strip()
        raise VolumeControlError(
            error or "Volume control failed."
        )


def _validate_limits(min_volume, max_volume):
    if not 0 <= min_volume <= max_volume <= 150:
        raise ValueError(
            "Volume limits must satisfy 0 <= minimum <= maximum <= 150."
        )


def get_volume(sink="@DEFAULT_SINK@"):
    """Return the current master volume as an integer percentage."""

    output = _run_pactl("get-sink-volume", sink)

    matches = re.findall(r"(\d{1,3})%", output)

    if not matches:
        raise VolumeControlError(
            "Could not determine the current volume."
        )

    # Average channel values in case left and right differ.
    return round(
        sum(map(int, matches)) / len(matches)
    )


def set_volume(
    percent,
    sink="@DEFAULT_SINK@",
    min_volume=0,
    max_volume=100
):
    """Set master volume while enforcing configured limits."""

    _validate_limits(min_volume, max_volume)

    target = max(
        min_volume,
        min(max_volume, round(percent))
    )

    _run_pactl(
        "set-sink-volume",
        sink,
        f"{target}%"
    )

    return get_volume(sink)


def change_volume(
    delta,
    sink="@DEFAULT_SINK@",
    min_volume=0,
    max_volume=100
):
    """Increase or decrease master volume by delta percentage points."""

    _validate_limits(min_volume, max_volume)

    current = get_volume(sink)

    return set_volume(
        current + delta,
        sink=sink,
        min_volume=min_volume,
        max_volume=max_volume
    )

"""Uninstaller for vbhk_utility 1.7.0.

Removes the installed application, shortcuts, and this application's Windows
startup and uninstall registry entries. Per-user settings and logs outside the
installation directory are intentionally preserved.

Run with: py uninstaller.py
"""

from __future__ import annotations
import base64
import csv
import ctypes
import os
import subprocess
import sys
import tempfile
import time
import traceback
import winreg
from pathlib import Path
import tkinter as tk
from tkinter import messagebox

APP_NAME = "vbhk_utility_v1.7.0"
DISPLAY_NAME = "Volume Brightness Hotkeys Utility"
PRODUCT_FOLDER = "vbhk_utility_v1.7.0"
START_MENU_FOLDER = "vbhk_utility_v1.7.0"
CONTROL_CENTER_EXE = "vbhku_cc.exe"
BACKGROUND_EXE = "vbhku_bgwrkr.exe"
UNINSTALLER_EXE = "vbhku_uninstaller.exe"

STARTUP_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "vbhku_bgwrkr_v1.7.0"
INSTALL_REGISTRY_KEY = r"Software\vbhk_utility_v1.7.0"
INSTALL_DIR_VALUE_NAME = "InstallDir"
UNINSTALL_REGISTRY_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall\vbhk_utility_v1.7.0"
)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)


def log_message(message: str) -> None:
    try:
        log_path = Path(tempfile.gettempdir()) / "vbhk_utility_uninstall.log"
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except OSError:
        pass


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def ensure_admin() -> bool:
    """Relaunch elevated when this source script is run directly."""
    if is_admin():
        return True

    if getattr(sys, "frozen", False):
        executable = sys.executable
        parameters = subprocess.list2cmdline(sys.argv[1:])
    else:
        executable = sys.executable
        parameters = subprocess.list2cmdline(
            [str(Path(__file__).resolve()), *sys.argv[1:]]
        )

    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", executable, parameters, None, 1
    )
    if int(result) <= 32:
        message = (
            "Administrator permission is required to remove the application "
            "from Program Files."
        )
        ctypes.windll.user32.MessageBoxW(
            None, message, f"{DISPLAY_NAME} Uninstaller", 0x10
        )
        return False
    return True


def read_install_directory() -> Path:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INSTALL_REGISTRY_KEY) as key:
            value, _ = winreg.QueryValueEx(key, INSTALL_DIR_VALUE_NAME)
            install_dir = Path(str(value)).expanduser().resolve()
    except OSError:
        executable_or_script = (
            Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)
        )
        install_dir = executable_or_script.resolve().parent

    if not install_dir.is_dir():
        raise FileNotFoundError(f"Installation directory was not found:\n{install_dir}")

    # Safety checks: never allow the uninstaller to recursively delete a drive
    # root or a Windows/system/program-files directory.
    protected_paths = {
        Path(os.environ.get("WINDIR", r"C:\Windows")),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        Path(os.environ.get("ProgramData", r"C:\ProgramData")),
        Path(os.environ.get("SystemDrive", "C:") + "\\"),
    }
    resolved_protected = set()
    for item in protected_paths:
        try:
            resolved_protected.add(item.resolve())
        except OSError:
            pass

    if install_dir == Path(install_dir.anchor) or install_dir in resolved_protected:
        raise RuntimeError(
            f"Refusing to remove a protected system directory:\n{install_dir}"
        )

    if not (install_dir / UNINSTALLER_EXE).is_file():
        raise RuntimeError(
            "The selected folder does not contain this application's uninstaller. "
            "The uninstall operation was cancelled for safety."
        )

    if not any(
        (install_dir / name).is_file() for name in (CONTROL_CENTER_EXE, BACKGROUND_EXE)
    ):
        raise RuntimeError(
            "The installation folder does not contain the expected application files. "
            "The uninstall operation was cancelled for safety."
        )

    return install_dir


def running_application_processes() -> list[str]:
    result = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
        check=False,
    )
    if result.returncode != 0:
        return []

    wanted = {CONTROL_CENTER_EXE.lower(), BACKGROUND_EXE.lower()}
    found: set[str] = set()
    for row in csv.reader(result.stdout.splitlines()):
        if row and row[0].lower() in wanted:
            found.add(row[0])
    return sorted(found)


def stop_application_processes() -> None:
    for process_name in (CONTROL_CENTER_EXE, BACKGROUND_EXE):
        subprocess.run(
            ["taskkill.exe", "/F", "/T", "/IM", process_name],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        remaining = running_application_processes()
        if not remaining:
            return
        time.sleep(0.25)

    remaining = running_application_processes()
    if remaining:
        raise RuntimeError(
            "Could not close these application processes:\n\n"
            + "\n".join(remaining)
            + "\n\nClose them manually and run the uninstaller again."
        )


def remove_shortcuts() -> None:
    """Remove only the shortcuts and Start Menu folder created by this app."""
    script = r"""
$ErrorActionPreference = 'Stop'
$appName = $env:VBHK_APP_NAME
$menuFolderName = $env:VBHK_START_MENU_FOLDER
$desktop = [Environment]::GetFolderPath('Desktop')
$programs = [Environment]::GetFolderPath('Programs')
$desktopShortcut = Join-Path $desktop ($appName + '.lnk')
$menuFolder = Join-Path $programs $menuFolderName
$menuShortcut = Join-Path $menuFolder ($appName + '.lnk')

if (Test-Path -LiteralPath $desktopShortcut) {
    Remove-Item -LiteralPath $desktopShortcut -Force
}
if (Test-Path -LiteralPath $menuShortcut) {
    Remove-Item -LiteralPath $menuShortcut -Force
}
if (Test-Path -LiteralPath $menuFolder) {
    $remaining = @(Get-ChildItem -LiteralPath $menuFolder -Force)
    if ($remaining.Count -eq 0) {
        Remove-Item -LiteralPath $menuFolder -Force
    }
}
"""
    environment = os.environ.copy()
    environment["VBHK_APP_NAME"] = APP_NAME
    environment["VBHK_START_MENU_FOLDER"] = START_MENU_FOLDER
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        env=environment,
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
        check=False,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "Unknown PowerShell error").strip()
        raise RuntimeError(f"Could not remove Control Center shortcuts: {details}")


def delete_registry_value(key_path: str, value_name: str) -> None:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            try:
                winreg.DeleteValue(key, value_name)
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass


def remove_registry_entries() -> None:
    # Remove only this application's named startup value; leave the shared Run key intact.
    delete_registry_value(STARTUP_REGISTRY_KEY, STARTUP_VALUE_NAME)

    # Remove the Installed Apps registration created by this installer.
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            UNINSTALL_REGISTRY_KEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            value_names = []
            index = 0
            while True:
                try:
                    value_names.append(winreg.EnumValue(key, index)[0])
                    index += 1
                except OSError:
                    break
            for value_name in value_names:
                winreg.DeleteValue(key, value_name)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_REGISTRY_KEY)
    except FileNotFoundError:
        pass

    # Remove this application's install marker, but not unrelated user registry data.
    delete_registry_value(INSTALL_REGISTRY_KEY, INSTALL_DIR_VALUE_NAME)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, INSTALL_REGISTRY_KEY)
    except OSError:
        # The key may contain unrelated values or subkeys; leave those untouched.
        pass


def schedule_install_directory_removal(install_dir: Path) -> None:
    """Delete the installation directory after the uninstaller exits."""

    cleanup_log = Path(tempfile.gettempdir()) / "vbhk_utility_cleanup.log"
    output_log = Path(tempfile.gettempdir()) / "vbhk_utility_cleanup_output.log"

    script_path = Path(tempfile.gettempdir()) / f"vbhk_cleanup_{os.getpid()}.ps1"

    script = r"""
$ErrorActionPreference = 'Stop'

$logPath = $env:VBHK_CLEANUP_LOG

function Write-CleanupLog($message) {
    $timestamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'

    Add-Content -LiteralPath $logPath -Value (
        "[$timestamp] $message"
    ) -ErrorAction Stop
}

try {
    Write-CleanupLog "PowerShell cleanup script started."
    Write-CleanupLog "PowerShell PID: $PID"

    $target = [System.IO.Path]::GetFullPath(
        $env:VBHK_UNINSTALL_TARGET
    )

    Write-CleanupLog "Target: $target"

    # Wait until the uninstaller process has completely exited.
    $parentPid = [int]$env:VBHK_UNINSTALLER_PID

    try {
        Wait-Process -Id $parentPid -Timeout 30 -ErrorAction SilentlyContinue
    }
    catch {
        Write-CleanupLog "Parent process wait: $($_.Exception.Message)"
    }

    Start-Sleep -Milliseconds 500

    for ($attempt = 1; $attempt -le 40; $attempt++) {

        if (-not (Test-Path -LiteralPath $target)) {
            Write-CleanupLog "SUCCESS: Installation directory removed."
            exit 0
        }

        try {
            Write-CleanupLog "Deletion attempt: $attempt"

            Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction Stop

            if (-not (Test-Path -LiteralPath $target)) {
                Write-CleanupLog "SUCCESS: Installation directory removed."
                exit 0
            }
        }
        catch {
            Write-CleanupLog "Deletion error: $($_.Exception.Message)"
        }

        Start-Sleep -Milliseconds 750
    }

    Write-CleanupLog "FAILED: Installation directory still exists."

    if (Test-Path -LiteralPath $target) {
        Get-ChildItem -LiteralPath $target -Force |
            ForEach-Object {
                Write-CleanupLog "Remaining: $($_.FullName)"
            }
    }
}
catch {
    Write-CleanupLog "FATAL ERROR: $($_.Exception.Message)"
    Write-CleanupLog "Details: $($_.ScriptStackTrace)"
    exit 1
}
"""

    # Create a real PowerShell script in TEMP.
    script_path.write_text(script, encoding="utf-8-sig")

    environment = os.environ.copy()
    environment["VBHK_UNINSTALL_TARGET"] = str(install_dir)
    environment["VBHK_CLEANUP_LOG"] = str(cleanup_log)
    environment["VBHK_UNINSTALLER_PID"] = str(os.getpid())

    powershell = (
        Path(os.environ.get("WINDIR", r"C:\Windows"))
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )

    if not powershell.is_file():
        raise FileNotFoundError(f"PowerShell was not found: {powershell}")

    # Record the launch details and capture PowerShell errors.
    with output_log.open("ab") as output:
        output.write(
            f"\nStarting PowerShell cleanup: {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode()
        )
        output.write(f"Script: {script_path}\n".encode())
        output.flush()

        process = subprocess.Popen(
            [
                str(powershell),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            env=environment,
            cwd=str(cleanup_log.parent),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
            close_fds=True,
        )

    log_message(f"PowerShell cleanup launched. PID: {process.pid}")


def uninstall() -> int:
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)

    try:
        install_dir = read_install_directory()
    except Exception as exc:
        messagebox.showerror(
            f"{DISPLAY_NAME} Uninstaller",
            str(exc),
            parent=root,
        )
        root.destroy()
        return 1

    confirmed = messagebox.askyesno(
        f"Uninstall {DISPLAY_NAME}",
        f"Are you sure you want to uninstall {DISPLAY_NAME}?\n\n"
        f"Installation folder:\n{install_dir}\n\n"
        "The Control Center, Background service, shortcuts and startup entry will be removed.\n\n"
        "Your settings and logs stored outside the installation folder will be preserved.",
        icon="warning",
        parent=root,
    )
    if not confirmed:
        root.destroy()
        return 0

    try:
        log_message(f"Uninstall started for: {install_dir}")
        stop_application_processes()
        remove_shortcuts()
        remove_registry_entries()

        # Show the completion message before starting the delayed cleanup. This
        # avoids the retry window expiring while the user leaves the dialog open.
        messagebox.showinfo(
            f"{DISPLAY_NAME} Uninstaller",
            f"{DISPLAY_NAME} has been unregistered. Its installation files will be removed "
            "when this dialog closes.\n\n"
            "Your settings and logs outside the installation folder were preserved.",
            parent=root,
        )
        schedule_install_directory_removal(install_dir)
        log_message(
            "Uninstall completed; installation directory cleanup was scheduled."
        )
        root.destroy()
        return 0
    except Exception as exc:
        log_message(f"Uninstall failed: {exc}\n{traceback.format_exc()}")
        messagebox.showerror(
            f"{DISPLAY_NAME} Uninstaller",
            f"Uninstallation could not be completed:\n\n{exc}\n\n"
            f"Diagnostic log:\n{Path(tempfile.gettempdir()) / 'vbhk_utility_uninstall.log'}",
            parent=root,
        )
        root.destroy()
        return 1


def main() -> int:
    if os.name != "nt":
        raise SystemExit("This uninstaller runs on Windows only.")
    if not is_admin():
        ensure_admin()
        return 0
    return uninstall()


if __name__ == "__main__":
    raise SystemExit(main())

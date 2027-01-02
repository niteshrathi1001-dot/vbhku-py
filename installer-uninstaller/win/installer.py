"""Installer for vbhk_Utility
APP Verison             :   1.7.0
INSTALLER               :   installer.py
INSTALLER version       :   1.4.0

Installs Control Center, Background service and the uninstaller,
creates shortcuts, and registers Background to start with Windows.

Run with:  py installer.py
"""

from __future__ import annotations
import ctypes
import os
import shutil
import struct
import subprocess
import sys
import traceback
import winreg
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_NAME = "vbhk_utility_v1.7.0_cc"
APP_VERSION = "1.7.0"
PRODUCT_FOLDER = "vbhk_utility_v1.7.0"
START_MENU_FOLDER = "vbhk_utility_v1.7.0"
CONTROL_CENTER_EXE = "vbhku_cc.exe"
BACKGROUND_EXE = "vbhku_bgwrkr.exe"
UNINSTALLER_EXE = "vbhku_uninstaller.exe"
UNINSTALL_DISPLAY_NAME = "Volume Brightness Hotkeys Utility"

# Keep these values identical to those used by Control Center.
STARTUP_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "vbhku_bgwrkr_v1.7.0"

# Installer-owned marker: used to distinguish a fresh install from an upgrade.
INSTALL_REGISTRY_KEY = r"Software\vbhk_utility_v1.7.0"
INSTALL_DIR_VALUE_NAME = "InstallDir"

# Windows Installed Apps / Apps & Features registration (per-user).
UNINSTALL_REGISTRY_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall\vbhk_utility_v1.7.0"
)

BG = "#10151d"
PANEL = "#171f2b"
PANEL_ALT = "#202b3a"
TEXT = "#edf2f8"
MUTED = "#9eabbc"
ACCENT = "#4e9cff"
ACCENT_HOVER = "#6aabff"
BORDER = "#303d4f"
SUCCESS = "#53d69a"
ERROR = "#ff7373"


def resource_path(relative_path: str) -> str:
    """Resolve a bundled resource or a file beside this source script."""
    base_path = getattr(
        sys,
        "_MEIPASS",
        os.path.dirname(os.path.abspath(__file__)),
    )
    return os.path.join(base_path, relative_path)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def ensure_admin() -> bool:
    """Restart the installer elevated when it was opened without admin rights."""
    if is_admin():
        return True

    if getattr(sys, "frozen", False):
        executable = sys.executable
        parameters = subprocess.list2cmdline(["--elevated"])
    else:
        executable = sys.executable
        script_path = str(Path(__file__).resolve())
        parameters = subprocess.list2cmdline([script_path, "--elevated"])

    result = ctypes.windll.shell32.ShellExecuteW(
        None,
        "runas",
        executable,
        parameters,
        None,
        1,
    )
    if int(result) <= 32:
        ctypes.windll.user32.MessageBoxW(
            None,
            "Administrator permission is required to install into Program Files.",
            f"{APP_NAME} Setup",
            0x10,
        )
    return False


def default_install_directory() -> str:
    """Choose Program Files matching the bitness of this installer build."""
    pointer_bits = struct.calcsize("P") * 8
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)")
    program_w6432 = os.environ.get("ProgramW6432")
    is_64bit_windows = bool(program_w6432 or os.environ.get("PROCESSOR_ARCHITEW6432"))

    if pointer_bits == 32 and is_64bit_windows:
        base = program_files_x86 or os.path.join(
            os.environ.get("SystemDrive", "C:"), "Program Files (x86)"
        )
    elif pointer_bits == 64:
        base = program_w6432 or program_files
    else:
        base = program_files

    return os.path.join(base, PRODUCT_FOLDER)


def read_registry_value(key_path: str, value_name: str) -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
            return str(value)
    except FileNotFoundError:
        return None
    except OSError:
        return None


def write_background_startup(background_path: Path) -> None:
    command = subprocess.list2cmdline([str(background_path)])
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_REGISTRY_KEY) as key:
        winreg.SetValueEx(
            key,
            STARTUP_VALUE_NAME,
            0,
            winreg.REG_SZ,
            command,
        )


def store_install_directory(destination: Path) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, INSTALL_REGISTRY_KEY) as key:
        winreg.SetValueEx(
            key,
            INSTALL_DIR_VALUE_NAME,
            0,
            winreg.REG_SZ,
            str(destination),
        )


def register_uninstaller(destination: Path) -> None:
    """Register this installation in Windows Installed Apps / Apps & Features."""
    uninstaller_path = destination / UNINSTALLER_EXE
    control_center_path = destination / CONTROL_CENTER_EXE
    if not uninstaller_path.is_file():
        raise FileNotFoundError(f"Uninstaller was not found: {uninstaller_path}")

    uninstall_command = subprocess.list2cmdline([str(uninstaller_path)])
    display_icon = f"{control_center_path},0"

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_REGISTRY_KEY) as key:
        values = (
            ("DisplayName", UNINSTALL_DISPLAY_NAME, winreg.REG_SZ),
            ("DisplayVersion", APP_VERSION, winreg.REG_SZ),
            ("Publisher", "vbhk_utility", winreg.REG_SZ),
            ("InstallLocation", str(destination), winreg.REG_SZ),
            ("UninstallString", uninstall_command, winreg.REG_SZ),
            ("DisplayIcon", display_icon, winreg.REG_SZ),
            ("NoModify", 1, winreg.REG_DWORD),
            ("NoRepair", 1, winreg.REG_DWORD),
        )
        for name, value, value_type in values:
            winreg.SetValueEx(key, name, 0, value_type, value)


def create_control_center_shortcuts(control_center_path: Path) -> None:
    """Create only Control Center shortcuts on the Desktop and Start Menu."""
    powershell_script = r"""
$ErrorActionPreference = 'Stop'
$target = $env:VBB_CONTROL_CENTER_TARGET
$appName = $env:VBB_APP_NAME
$menuFolderName = $env:VBB_START_MENU_FOLDER

$shell = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$programs = [Environment]::GetFolderPath('Programs')
$menuFolder = Join-Path $programs $menuFolderName

New-Item -ItemType Directory -Path $menuFolder -Force | Out-Null

function New-AppShortcut([string]$shortcutPath, [string]$description) {
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $target
    $shortcut.WorkingDirectory = Split-Path -Parent $target
    $shortcut.Description = $description
    $shortcut.IconLocation = "$target,0"
    $shortcut.Save()
}

New-AppShortcut (Join-Path $desktop "$appName.lnk") "$appName Control Center"
New-AppShortcut (Join-Path $menuFolder "$appName.lnk") "$appName Control Center"
"""

    environment = os.environ.copy()
    environment["VBB_CONTROL_CENTER_TARGET"] = str(control_center_path)
    environment["VBB_APP_NAME"] = APP_NAME
    environment["VBB_START_MENU_FOLDER"] = START_MENU_FOLDER

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            powershell_script,
        ],
        env=environment,
        capture_output=True,
        text=True,
        creationflags=creation_flags,
        check=False,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "Unknown PowerShell error").strip()
        raise RuntimeError(f"Could not create Control Center shortcuts: {details}")


def running_processes() -> list[str]:
    """Return installed application processes that would block an update."""
    names = (CONTROL_CENTER_EXE.lower(), BACKGROUND_EXE.lower())
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        creationflags=creation_flags,
        check=False,
    )
    if result.returncode != 0:
        return []

    found: list[str] = []
    for line in result.stdout.splitlines():
        lowered = line.lower()
        for name in names:
            if f'"{name}"' in lowered and name not in found:
                found.append(name)
    return found


class InstallerWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} Setup")
        self.root.geometry("750x550")
        self.root.resizable(False, False)
        self.root.configure(bg=BG)

        self.install_path = tk.StringVar(value=default_install_directory())
        self.status_text = tk.StringVar(value="Ready to install")

        self._configure_styles()
        self._build_ui()

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure(
            "TLabel",
            background=BG,
            foreground=TEXT,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Muted.TLabel",
            background=BG,
            foreground=MUTED,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Panel.TLabel",
            background=PANEL,
            foreground=TEXT,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Title.TLabel",
            background=BG,
            foreground=TEXT,
            font=("Segoe UI Semibold", 19),
        )
        style.configure(
            "TEntry",
            fieldbackground=PANEL_ALT,
            foreground=TEXT,
            insertcolor=TEXT,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=9,
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", ACCENT)],
            lightcolor=[("focus", ACCENT)],
            darkcolor=[("focus", ACCENT)],
        )
        style.configure(
            "TButton",
            background=PANEL_ALT,
            foreground=TEXT,
            bordercolor=BORDER,
            padding=(13, 8),
            font=("Segoe UI Semibold", 9),
        )
        style.map(
            "TButton",
            background=[("active", "#2b3a4e"), ("disabled", "#222a35")],
            foreground=[("disabled", "#707b89")],
        )
        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#07111f",
            bordercolor=ACCENT,
            padding=(19, 9),
            font=("Segoe UI Semibold", 10),
        )
        style.map(
            "Accent.TButton",
            background=[("active", ACCENT_HOVER), ("disabled", "#42566e")],
            foreground=[("disabled", "#a3adba")],
        )
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=PANEL_ALT,
            background=ACCENT,
            bordercolor=PANEL_ALT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=8,
        )

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=(28, 24, 28, 22))
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x")

        ttk.Label(
            header,
            text="VOLUME BRIGHTNESS HOTKEYS UTILITY - SETUP WIZARD",
            foreground=ACCENT,
        ).pack(anchor="w")
        ttk.Label(header, text="Setup Wizard", style="Title.TLabel").pack(
            anchor="w", pady=(5, 1)
        )
        ttk.Label(
            header,
            text=f"Version {APP_VERSION}  ·  Windows installer",
            style="Muted.TLabel",
        ).pack(anchor="w")

        separator = tk.Frame(outer, bg=BORDER, height=1)
        separator.pack(fill="x", pady=(20, 18))

        panel = tk.Frame(
            outer, bg=PANEL, highlightthickness=1, highlightbackground=BORDER
        )
        panel.pack(fill="x")
        panel_inner = ttk.Frame(panel, style="Panel.TFrame", padding=18)
        panel_inner.pack(fill="x")

        ttk.Label(panel_inner, text="Installation location", style="Panel.TLabel").pack(
            anchor="w"
        )
        ttk.Label(
            panel_inner,
            text="Applications will be installed in the selected folder.",
            style="Panel.TLabel",
            foreground=MUTED,
        ).pack(anchor="w", pady=(4, 12))

        path_row = ttk.Frame(panel_inner, style="Panel.TFrame")
        path_row.pack(fill="x")
        self.path_entry = ttk.Entry(path_row, textvariable=self.install_path)
        self.path_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(path_row, text="Browse…", command=self.browse_folder).pack(
            side="left", padx=(8, 0)
        )

        ttk.Label(
            outer,
            text="The installer creates Desktop and Start Menu shortcuts for Control Center only.",
            style="Muted.TLabel",
            wraplength=585,
        ).pack(anchor="w", pady=(15, 5))
        ttk.Label(
            outer,
            text="Background starts automatically at sign-in. You can change this later in Control Center.",
            style="Muted.TLabel",
            wraplength=585,
        ).pack(anchor="w")

        self.progress = ttk.Progressbar(outer, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(22, 7))
        self.status_label = ttk.Label(
            outer, textvariable=self.status_text, style="Muted.TLabel"
        )
        self.status_label.pack(anchor="w")

        button_row = ttk.Frame(outer)
        button_row.pack(fill="x", pady=(17, 0))
        ttk.Button(button_row, text="Close", command=self.root.destroy).pack(
            side="right"
        )
        self.install_button = ttk.Button(
            button_row,
            text="Install",
            style="Accent.TButton",
            command=self.install_application,
        )
        self.install_button.pack(side="right", padx=(0, 9))

    def browse_folder(self) -> None:
        selected = filedialog.askdirectory(
            title="Choose installation folder",
            initialdir=self.install_path.get() or default_install_directory(),
            mustexist=False,
        )
        if selected:
            self.install_path.set(selected)

    def _set_progress(self, value: int, message: str) -> None:
        self.progress["value"] = value
        self.status_text.set(message)
        self.root.update_idletasks()

    def _add_uninstaller_to_existing_install(self, existing_install_dir: Path) -> None:
        """Add uninstall support without reinstalling or replacing either app EXE."""
        uninstaller_source = Path(
            resource_path(os.path.join("payload", UNINSTALLER_EXE))
        )
        if not uninstaller_source.is_file():
            messagebox.showerror(
                "Uninstaller Payload Missing",
                f"The existing application is installed at:\n{existing_install_dir}\n\n"
                f"To add uninstall support, place {UNINSTALLER_EXE} in the installer's payload folder "
                "and rebuild the setup package.",
                parent=self.root,
            )
            return

        try:
            existing_install_dir = existing_install_dir.resolve()
            uninstaller_target = existing_install_dir / UNINSTALLER_EXE
            if not uninstaller_target.is_file():
                shutil.copy2(uninstaller_source, uninstaller_target)
            register_uninstaller(existing_install_dir)
            messagebox.showinfo(
                "Uninstaller Added",
                f"Uninstall support was added to the existing installation.\n\n"
                f"Location:\n{existing_install_dir}\n\n"
                "Your Control Center and Background EXE files were not reinstalled or changed.\n"
                "You can now uninstall the application from Windows Settings → Apps → Installed apps.",
                parent=self.root,
            )
            self.status_text.set("Uninstaller added to existing installation")
        except Exception as exc:
            messagebox.showerror(
                "Could Not Add Uninstaller",
                str(exc),
                parent=self.root,
            )
            self.status_text.set("Could not add uninstaller")

    def _register_startup_for_install(
        self, destination: Path, background_path: Path
    ) -> bool:
        """Register on first install; preserve a user's disabled choice on upgrade."""
        previously_installed = (
            read_registry_value(
                INSTALL_REGISTRY_KEY,
                INSTALL_DIR_VALUE_NAME,
            )
            is not None
        )
        existing_startup = read_registry_value(
            STARTUP_REGISTRY_KEY,
            STARTUP_VALUE_NAME,
        )

        should_enable = (not previously_installed) or (existing_startup is not None)
        if should_enable:
            write_background_startup(background_path)
        return should_enable

    def install_application(self) -> None:

        # Prevent installing the application more than once.
        existing_install_dir = read_registry_value(
            INSTALL_REGISTRY_KEY,
            INSTALL_DIR_VALUE_NAME,
        )

        if existing_install_dir:
            existing_control_center = Path(existing_install_dir) / CONTROL_CENTER_EXE
            existing_background = Path(existing_install_dir) / BACKGROUND_EXE

            if existing_control_center.is_file() or existing_background.is_file():
                existing_uninstaller = Path(existing_install_dir) / UNINSTALLER_EXE
                uninstall_registered = read_registry_value(
                    UNINSTALL_REGISTRY_KEY,
                    "UninstallString",
                )

                # One-time migration for installs created before the uninstaller
                # was added. Do not reinstall or overwrite the working app EXEs.
                if not existing_uninstaller.is_file() or not uninstall_registered:
                    self._add_uninstaller_to_existing_install(
                        Path(existing_install_dir)
                    )
                else:
                    messagebox.showinfo(
                        "Already Installed",
                        f"{APP_NAME} is already installed on this system.\n\n"
                        f"Installation location:\n{existing_install_dir}\n\n"
                        "Use Windows Settings → Apps → Installed apps to uninstall it.",
                        parent=self.root,
                    )
                    self.status_text.set("Application is already installed")
                return

        destination_text = self.install_path.get().strip()
        if not destination_text:
            messagebox.showerror(
                "Installation Error",
                "Choose an installation directory.",
                parent=self.root,
            )
            return

        destination = Path(destination_text).expanduser()
        control_center_source = Path(
            resource_path(os.path.join("payload", CONTROL_CENTER_EXE))
        )
        background_source = Path(resource_path(os.path.join("payload", BACKGROUND_EXE)))
        uninstaller_source = Path(
            resource_path(os.path.join("payload", UNINSTALLER_EXE))
        )

        missing = [
            path.name
            for path in (control_center_source, background_source, uninstaller_source)
            if not path.is_file()
        ]
        if missing:
            messagebox.showerror(
                "Installation Error",
                "The following application payload files were not found:\n\n"
                + "\n".join(missing)
                + "\n\nPlace both EXE files in the installer's payload folder before building setup.",
                parent=self.root,
            )
            return

        processes = running_processes()
        if processes:
            messagebox.showwarning(
                "Close running applications",
                "Close these applications before installing or updating:\n\n"
                + "\n".join(processes)
                + "\n\nThen run the installer again.",
                parent=self.root,
            )
            return

        self.install_button.configure(state="disabled")
        try:
            destination.mkdir(parents=True, exist_ok=True)
            control_center_target = destination / CONTROL_CENTER_EXE
            background_target = destination / BACKGROUND_EXE
            uninstaller_target = destination / UNINSTALLER_EXE

            self._set_progress(12, "Copying Control Center…")
            shutil.copy2(control_center_source, control_center_target)

            self._set_progress(30, "Copying Background service…")
            shutil.copy2(background_source, background_target)

            self._set_progress(48, "Copying uninstaller…")
            shutil.copy2(uninstaller_source, uninstaller_target)

            self._set_progress(65, "Creating Control Center shortcuts…")
            create_control_center_shortcuts(control_center_target)

            self._set_progress(80, "Configuring Windows startup…")
            startup_enabled = self._register_startup_for_install(
                destination, background_target
            )
            store_install_directory(destination)

            self._set_progress(92, "Registering Windows uninstaller…")
            register_uninstaller(destination)

            self._set_progress(100, "Installation completed")
            startup_message = (
                "Background will start automatically when you sign in to Windows."
                if startup_enabled
                else "Your existing preference to keep Background out of Windows startup was preserved."
            )

            messagebox.showinfo(
                "Installation Complete",
                f"{APP_NAME} installed successfully.\n\n"
                f"Location:\n{destination}\n\n"
                "Desktop and Start Menu shortcuts were created for Control Center.\n"
                "Uninstall is available in Windows Settings → Apps → Installed apps.\n\n"
                f"{startup_message}",
                parent=self.root,
            )
            self.status_text.set("Installation completed successfully")
        except Exception as exc:
            log_text = traceback.format_exc()
            try:
                log_path = (
                    Path(os.environ.get("TEMP", str(Path.home())))
                    / "WindowsVolumeBrightnessSetup.log"
                )
                log_path.write_text(log_text, encoding="utf-8")
            except OSError:
                log_path = None

            details = str(exc)
            if log_path:
                details += f"\n\nDiagnostic log:\n{log_path}"
            messagebox.showerror("Installation Failed", details, parent=self.root)
            self.status_text.set("Installation failed")
        finally:
            self.install_button.configure(state="normal")


def main() -> int:
    if os.name != "nt":
        raise SystemExit("This installer runs on Windows only.")

    # The --uac-admin PyInstaller manifest normally handles this for the EXE.
    # This fallback also supports running installer.py directly with Python.
    if not is_admin():
        ensure_admin()
        return 0

    root = tk.Tk()
    InstallerWindow(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

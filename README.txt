VBHK UTILITY
Volume & Brightness Hotkeys Utility
Version 1.7.0

============================================================
OVERVIEW
============================================================

VBHK Utility is a Windows and Linux desktop utility for controlling system
volume and compatible monitor brightness with keyboard hotkeys.
It includes a Control Center (GUI for Windows Only) for managing the utility and a separate
background worker that handles the hotkeys and on-screen display
(OSD).

The background worker can run independently of the Control Center,
so you do not need to keep the settings window open to use the
hotkeys.

============================================================
FEATURES
============================================================

- Adjust master volume using keyboard hotkeys.
- Adjust brightness on compatible external monitors.
- Hold the assigned hotkeys for continuous adjustment.
- Display an on-screen notification when volume or brightness changes.
- Enable or disable the OSD.
- Configure volume and brightness minimum and maximum limits.
- Enable or disable the background worker from the Control Center.
- Configure whether the background worker starts with OS (LINUX-WINDOWS Both supported).
- Keep the Control Center separate from the background worker.
- Uninstall the application and remove its installed files, shortcuts,
  startup entry, and application registry entries.
- Preserve user settings and logs stored outside the installation folder
  during uninstallation.

NOTE: Monitor brightness control depends on the monitor, connection,
and DDC/CI support. Results can vary by monitor and hardware.

============================================================
SYSTEM REQUIREMENTS
============================================================

- Microsoft Windows 10, build 19044 or later.
- A compatible Windows display and audio setup.
- For external-monitor brightness control, a monitor and connection
  that support brightness control through DDC/CI.

============================================================
INSTALLATION
============================================================

1. Download the latest release or installer from the project's GitHub
   Releases page, when available.
2. Run the VBHK Utility setup program.
3. Approve the Windows permission prompt if it appears.
4. Complete the installation.
5. Open the Control Center from the Desktop or Start Menu shortcut.

The installer places the application in its selected installation
folder. The standard installation location for version 1.7.0 is:

    C:\Program Files\vbhk_utility_v1.7.0

The installer creates shortcuts for the Control Center. The background
worker is managed separately by the Control Center.

============================================================
USING THE UTILITY
============================================================

CONTROL CENTER

Open the Control Center to manage the utility's settings. Available
controls include volume and brightness limits, OSD enable/disable,
and background-worker enable/disable.

BACKGROUND WORKER

The background worker is responsible for listening for the assigned
hotkeys and displaying the OSD. It can run without the Control Center
being open.

START WITH WINDOWS

Use the startup option in the Control Center to decide whether the
background worker should start automatically when you sign in to
Windows. This is separate from enabling or disabling the background
worker during the current Windows session.

VOLUME AND BRIGHTNESS LIMITS

The minimum and maximum settings define the range within which the
utility adjusts volume and brightness. The effective brightness range
may also be limited by the capabilities of the connected monitor.

============================================================
UNINSTALLATION
============================================================

Uninstall VBHK Utility through Windows Installed Apps / Apps & features,
or run vbhku_uninstaller.exe from the installation folder.

The uninstaller requests administrator permission when required. It
closes the application's Control Center and background worker, removes
the application's startup registration and shortcuts, and schedules
the installed application folder for removal after the uninstaller
exits.

Settings and logs stored outside the installation folder are preserved.

============================================================
APPLICATION FILES
============================================================

The installed application includes these main executables:

    vbhku_cc.exe          Control Center
    vbhku_bgwrkr.exe      Background worker
    vbhku_uninstaller.exe Uninstaller

Do not delete individual executables manually while the application is
installed. Use the uninstaller to remove the application cleanly.

============================================================
TROUBLESHOOTING
============================================================

HOTKEYS OR OSD DO NOT WORK

- Check that the background worker is enabled in the Control Center.
- Check that the background worker is running.
- Check that the OSD is enabled if you expect visual notifications.
- Restart the background worker after changing relevant settings.

MONITOR BRIGHTNESS DOES NOT CHANGE

- Confirm that the monitor supports DDC/CI brightness control.
- Enable DDC/CI in the monitor's on-screen menu, if the option exists.
- Check the cable and connection type; some adapters or docks may not
  pass DDC/CI commands correctly.
- Remember that the monitor itself may enforce brightness limits.

UNINSTALLATION DOES NOT COMPLETE

- Close the Control Center and background worker before trying again.
- Run the uninstaller with administrator permission.
- If the problem continues, provide the diagnostic logs from the
  Windows temporary directory when requesting support:

      %TEMP%\vbhk_utility_uninstall.log
      %TEMP%\vbhk_utility_cleanup.log
      %TEMP%\vbhk_utility_cleanup_output.log

============================================================
SUPPORT AND CONTRIBUTIONS
============================================================

For bug reports, questions, or feature suggestions, open an issue in
the project's GitHub repository. Include your Windows version, a clear
description of the problem, and relevant diagnostic information.

When reporting monitor-brightness issues, include the monitor model,
connection type, and whether DDC/CI is enabled.

============================================================
PROJECT INFORMATION
============================================================

Project:  VBHK Utility
Display name: Volume Brightness Hotkeys Utility
Version:  1.7.0
Platform: Windows

Refer to the GitHub repository for source code, release downloads,
updates, and project-specific licensing information.

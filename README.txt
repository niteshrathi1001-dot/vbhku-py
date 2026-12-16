vbhk_utility 1.7.0 - Uninstaller integration
Installer source version: 1.4.0

WHAT THIS PACKAGE DOES
- Adds vbhku_uninstaller.exe to the installed application folder.
- Registers the application in the current user's Windows Installed Apps /
  Apps & Features list (HKCU Uninstall registry key).
- Removes the app's Run startup value, Desktop shortcut, Start Menu shortcut,
  uninstall registration, install marker, and installation directory on uninstall.
- Preserves settings and logs stored outside the installation directory.
- When run over an existing installation that predates this uninstaller, the
  installer adds only the uninstaller and its Windows uninstall registration.
  It does not reinstall or overwrite vbhku_cc.exe or vbhku_bgwrkr.exe.

FILES
installer.py       Updated installer source (your uploaded v1.7.0 source retained)
uninstaller.py     New standalone uninstaller source
payload\           Place the three compiled EXEs here before building setup

BUILD STEPS (run from this package directory on Windows)

1. Build the uninstaller:
   py -m PyInstaller --clean --noconfirm --onefile --noconsole --uac-admin --name vbhku_uninstaller uninstaller.py

2. Copy the built uninstaller into the installer's payload folder:
   copy dist\vbhku_uninstaller.exe payload\vbhku_uninstaller.exe

3. Ensure payload contains all three files:
   payload\vbhku_cc.exe
   payload\vbhku_bgwrkr.exe
   payload\vbhku_uninstaller.exe

   The first two are your already-built application executables.

4. Build the installer:
   py -m PyInstaller --clean --noconfirm --onefile --noconsole --uac-admin --name vbhk_utility_setup --add-data "payload;payload" installer.py

5. Run dist\vbhk_utility_setup.exe.

EXISTING v1.7.0 INSTALLATION
If the application is already installed but does not yet contain
vbhku_uninstaller.exe, run this updated setup once. It detects the existing
install marker and adds only vbhku_uninstaller.exe plus the Windows uninstall
registration. It does not replace the two working application EXEs, shortcuts,
or the Background startup preference.

UNINSTALL
After installation, open Windows Settings > Apps > Installed apps and select
"Volume Brightness Hotkeys Utility" > Uninstall.

The uninstaller requires elevation to remove files from Program Files. It
removes only the folder recorded in HKCU\Software\vbhk_utility, after verifying
that the expected application files and uninstaller are present. It refuses to
remove drive roots and protected Windows / Program Files locations.

USER DATA
The uninstaller deliberately does not delete files outside the installation
folder (including settings and logs under %LOCALAPPDATA%).

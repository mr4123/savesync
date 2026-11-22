@echo off
REM Builds standalone executables (no Python needed on the PC that runs them):
REM   dist\SaveSync.exe      - tray app + window (double-click this)
REM   dist\savesync-cli.exe  - command line (also used by the Playnite extension)
REM Requires Python 3.10+ from python.org (includes Tk) on the build machine.
setlocal
cd /d "%~dp0"
python -m pip install --upgrade -r requirements.txt || exit /b 1
python tray_icons.py savesync.ico || exit /b 1

python -m PyInstaller --noconfirm --onefile --windowed --name SaveSync --icon savesync.ico ^
  --add-data "..\shared\savesync_core.py;." ^
  --add-data "..\shared\savesync_detect.py;." ^
  --add-data "..\shared\savesync_vpn.py;." ^
  --hidden-import savesync_core --hidden-import savesync_detect --hidden-import savesync_vpn --hidden-import savesync_gui ^
  --hidden-import pystray._win32 --hidden-import PIL._tkinter_finder ^
  --paths ..\shared ^
  savesync_tray.py || exit /b 1

python -m PyInstaller --noconfirm --onefile --console --name savesync-cli --icon savesync.ico ^
  --add-data "..\shared\savesync_core.py;." ^
  --add-data "..\shared\savesync_detect.py;." ^
  --add-data "..\shared\savesync_vpn.py;." ^
  --hidden-import savesync_core --hidden-import savesync_detect --hidden-import savesync_vpn ^
  --paths ..\shared ^
  savesync.py || exit /b 1

echo.
echo Built dist\SaveSync.exe (tray app) and dist\savesync-cli.exe (command line).
echo Run install.bat to install them for your user.

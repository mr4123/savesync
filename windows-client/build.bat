@echo off
REM Builds standalone executables (no Python needed on the target machine):
REM   dist\SaveSync.exe      - desktop app (double-click this)
REM   dist\savesync-cli.exe  - command-line version
REM Requires Python 3.10+ (from python.org, which includes Tk) on the build machine.
python -m pip install --upgrade pyinstaller || exit /b 1

python -m PyInstaller --noconfirm --onefile --windowed --name SaveSync ^
  --add-data "..\shared\savesync_core.py;." ^
  --add-data "..\shared\savesync_detect.py;." ^
  --hidden-import savesync_core --hidden-import savesync_detect ^
  --paths ..\shared ^
  savesync_gui.py || exit /b 1

python -m PyInstaller --noconfirm --onefile --console --name savesync-cli ^
  --add-data "..\shared\savesync_core.py;." ^
  --add-data "..\shared\savesync_detect.py;." ^
  --hidden-import savesync_core --hidden-import savesync_detect ^
  --paths ..\shared ^
  savesync.py || exit /b 1

echo.
echo Built dist\SaveSync.exe (desktop app) and dist\savesync-cli.exe (command line)

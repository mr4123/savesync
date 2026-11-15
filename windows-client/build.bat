@echo off
REM Builds a standalone savesync.exe (no Python needed on the target machine).
REM Requires Python 3.10+ on the build machine.
python -m pip install --upgrade pyinstaller || exit /b 1
python -m PyInstaller --onefile --name savesync --console ^
  --add-data "..\shared\savesync_core.py;." ^
  --add-data "..\shared\savesync_detect.py;." ^
  --hidden-import savesync_detect ^
  --paths ..\shared ^
  savesync.py || exit /b 1
echo.
echo Built dist\savesync.exe

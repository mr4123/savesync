@echo off
REM Installs SaveSync for the current user (no admin rights needed):
REM   %LOCALAPPDATA%\Programs\SaveSync\SaveSync.exe and savesync-cli.exe, plus a Start menu shortcut.
REM The Playnite extension looks for savesync-cli.exe in this folder by default.
setlocal
cd /d "%~dp0"
set DEST=%LOCALAPPDATA%\Programs\SaveSync
if not exist dist\SaveSync.exe (
  echo dist\SaveSync.exe not found. Run build.bat first.
  exit /b 1
)
tasklist /FI "IMAGENAME eq SaveSync.exe" | find /I "SaveSync.exe" >nul && (
  echo SaveSync is running. Quit it from the tray icon, then run this again.
  exit /b 1
)
if not exist "%DEST%" mkdir "%DEST%"
copy /Y dist\SaveSync.exe "%DEST%\" >nul || exit /b 1
copy /Y dist\savesync-cli.exe "%DEST%\" >nul || exit /b 1
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Programs')+'\SaveSync.lnk');" ^
  "$s.TargetPath='%DEST%\SaveSync.exe'; $s.WorkingDirectory='%DEST%'; $s.Description='SaveSync'; $s.Save()"
echo Installed to %DEST%
echo Start menu shortcut: SaveSync
start "" "%DEST%\SaveSync.exe"

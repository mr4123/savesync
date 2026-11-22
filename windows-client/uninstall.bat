@echo off
REM Removes SaveSync for the current user (undoes install.bat).
REM Your game saves are never touched. Cloud copies on your server are kept.
setlocal EnableExtensions
cd /d "%~dp0"
set "DEST=%LOCALAPPDATA%\Programs\SaveSync"
set "DATA=%APPDATA%\SaveSync"
set "LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\SaveSync.lnk"

echo This removes SaveSync from this PC:
echo   - the programs in %DEST%
echo   - the Start menu shortcut and "Start with Windows"
echo   - SaveSync's permission to switch WireGuard, if you set it up (needs admin)
echo Your game saves are NOT touched, the cloud copies on your server are kept,
echo and your WireGuard app and tunnels are left exactly as they are.
echo.
choice /C YN /M "Continue"
if errorlevel 2 exit /b 0

REM 1. SaveSync must not be running (it could be in the middle of a sync).
tasklist /FI "IMAGENAME eq SaveSync.exe" | find /I "SaveSync.exe" >nul
if not errorlevel 1 (
  echo.
  echo SaveSync is running. Quit it from its tray icon ^(right-click, Quit SaveSync^).
  pause
  tasklist /FI "IMAGENAME eq SaveSync.exe" | find /I "SaveSync.exe" >nul
  if not errorlevel 1 (
    choice /C YN /M "It's still running. Force it to close"
    if errorlevel 2 exit /b 1
    taskkill /IM SaveSync.exe /F >nul
    timeout /t 2 /nobreak >nul
  )
)

REM 2. Start with Windows, shortcut, programs.
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v SaveSync /f >nul 2>&1 && echo Removed "Start with Windows"
if exist "%LINK%" del /f /q "%LINK%" && echo Removed Start menu shortcut
if exist "%DEST%" (
  rmdir /s /q "%DEST%"
  if exist "%DEST%" (echo Couldn't fully remove %DEST% - delete it by hand.) else (echo Removed %DEST%)
)

REM 3. WireGuard: remove only SaveSync's two scheduled tasks (needs admin). The tunnel itself is
REM    not touched - it stays connected or disconnected exactly as it is now.
schtasks /Query /TN "SaveSync VPN Up" >nul 2>&1
if not errorlevel 1 (
  echo.
  echo SaveSync has permission to switch your WireGuard tunnel ^(two scheduled tasks^).
  choice /C YN /M "Remove that permission now (Windows will ask for administrator permission)"
  if not errorlevel 2 (
    if exist "%~dp0vpn-setup.ps1" (
      powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"%~dp0vpn-setup.ps1\" -Remove'"
    ) else (
      echo vpn-setup.ps1 isn't next to this script. Run it as administrator with -Remove to finish.
    )
  )
)

REM 4. Settings, sync history and local backups: only if asked.
if exist "%DATA%" (
  echo.
  echo Settings, sync history and local save backups are in %DATA%
  choice /C YN /M "Delete them too (keep them if you might reinstall)"
  if not errorlevel 2 (
    rmdir /s /q "%DATA%" && echo Removed %DATA%
  ) else (
    echo Kept %DATA%
  )
)

echo.
echo SaveSync is uninstalled.
echo If you use the Playnite extension, remove it in Playnite: Add-ons, Installed, Generic, SaveSync.
pause

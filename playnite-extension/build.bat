@echo off
REM Builds SaveSync.pext (double-click it, or drag it onto Playnite, to install).
REM Needs the .NET SDK 6 or newer: https://dotnet.microsoft.com/download  (winget install Microsoft.DotNet.SDK.8)
setlocal
cd /d "%~dp0"
dotnet build -c Release || exit /b 1
set OUT=bin\Release
if exist SaveSync.pext del SaveSync.pext
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "Compress-Archive -Force -Path '%OUT%\SaveSyncPlaynite.dll','%OUT%\extension.yaml','%OUT%\icon.png' -DestinationPath 'SaveSync.zip'; Move-Item -Force 'SaveSync.zip' 'SaveSync.pext'" || exit /b 1
echo.
echo Built %~dp0SaveSync.pext

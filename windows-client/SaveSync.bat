@echo off
REM Run the tray app from source (needs Python from python.org plus: pip install pystray Pillow).
start "" pythonw "%~dp0savesync_tray.py"

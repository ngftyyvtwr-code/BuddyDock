@echo off
rem Launch installed BuddyDock as administrator. A UAC prompt appears on the desktop; click Yes.
set "EXE=%LOCALAPPDATA%\Programs\BuddyDock\BuddyDock.exe"
if not exist "%EXE%" (
  echo BuddyDock is not installed at "%EXE%"
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%EXE%' -Verb RunAs"
if errorlevel 1 (
  echo Elevation was not granted. You can also right-click the BuddyDock shortcut and choose "Run as administrator".
  pause
  exit /b 1
)

@echo off
rem BuddyDock demo mode: no real Windows user, no copy, no virtual machine
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "%~dp0main.py" --demo %*
) else (
    start "" pythonw "%~dp0main.py" --demo %*
)
endlocal

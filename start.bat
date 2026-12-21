@echo off
rem BuddyDock local mode (real isolation; may trigger an admin UAC prompt)
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "%~dp0main.py" %*
) else (
    echo Missing .venv. Run: py -m venv .venv ^&^& .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
)
endlocal

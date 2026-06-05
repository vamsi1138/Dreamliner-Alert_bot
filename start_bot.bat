@echo off

cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
) else (
    set "PYTHON_EXE=python"
)

:loop
"%PYTHON_EXE%" dreamliner_alert.py monitor

timeout /t 10 /nobreak
goto loop

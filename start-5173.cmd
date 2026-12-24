@echo off
cd /d "%~dp0"
set "MOUSE_HARNESS_PORT=5173"
"%~dp0.venv\Scripts\python.exe" "%~dp0scripts\manage.py" start
if errorlevel 1 pause

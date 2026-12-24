@echo off
setlocal
cd /d "%~dp0"
title Mouse Harness - Google Cloud login
".venv\Scripts\python.exe" scripts\vertex_cloud.py login
if errorlevel 1 goto end
".venv\Scripts\python.exe" scripts\vertex_cloud.py check
:end
echo.
echo You can close this window. Do not copy credentials into chat.
pause

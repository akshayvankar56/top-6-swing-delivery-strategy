@echo off
setlocal
cd /d "%~dp0"
py -3.11 -m venv .venv
if errorlevel 1 exit /b %errorlevel%
.venv\Scripts\python.exe -m pip install -e ".[test]"
if errorlevel 1 exit /b %errorlevel%
.venv\Scripts\python.exe -m pytest -q
exit /b %errorlevel%

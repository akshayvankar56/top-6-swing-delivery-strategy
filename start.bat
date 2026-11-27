@echo off
cd /d "%~dp0"
.venv\Scripts\python.exe -m uvicorn swing.app:app --host 127.0.0.1 --port 3000

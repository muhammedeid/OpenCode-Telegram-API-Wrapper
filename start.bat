@echo off
cd /d "%~dp0"
title Instinct Telegram API Wrapper (127.0.0.1:8000)
echo Starting Instinct Telegram OpenAI Wrapper on http://127.0.0.1:8000 ...
".venv\Scripts\uvicorn.exe" server:app --host 127.0.0.1 --port 8000
pause

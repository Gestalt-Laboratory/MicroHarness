@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" launch_micro_harness.py %*
) else (
    python launch_micro_harness.py %*
)

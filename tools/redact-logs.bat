@echo off
REM Masque les dictees et les octets audio dans logs\*.log*
REM Usage : tools\redact-logs.bat [--errors-only] [--dry-run]
setlocal
cd /d "%~dp0.."
python tools\redact_logs.py %*
endlocal

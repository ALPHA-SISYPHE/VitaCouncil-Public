@echo off
setlocal
set "PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo VitaCouncil needs the separate .venv in this folder. See README.md.
  exit /b 1
)
"%PYTHON%" -I -B -X utf8 "%~dp0scripts\group_chat.py" %*
exit /b %ERRORLEVEL%

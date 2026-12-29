@echo off
setlocal
set "APP_DIR=%~dp0."
set "PYTHON=%APP_DIR%\.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo VitaCouncil needs the separate .venv in this folder. See README.md.
  pause
  exit /b 1
)
if not exist "%APP_DIR%\web\index.html" (
  echo Build the frontend before starting VitaCouncil.
  pause
  exit /b 1
)
pushd "%APP_DIR%" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONPATH="
set "OPENAI_LOG="
set "VC_PORT="
set "VITACOUNCIL_LAUNCH_PROVIDER="
for /f "tokens=1,2" %%P in ('.venv\Scripts\python.exe -B -m core.product_model') do (
  set "VC_PORT=%%P"
  set "VITACOUNCIL_LAUNCH_PROVIDER=%%Q"
)
if not defined VC_PORT (
  echo Invalid model.toml. The service was not started.
  popd
  pause
  exit /b 1
)
"%PYTHON%" -B -P -c "import socket; s = socket.socket(); s.bind(('127.0.0.1', %VC_PORT%)); s.close()" >nul 2>&1
if errorlevel 1 (
  echo Port %VC_PORT% is busy or unavailable. No process was stopped.
  popd
  pause
  exit /b 1
)
set "VITACOUNCIL_DATA_DIR=%LOCALAPPDATA%\VitaCouncil\3.2-astra\%VITACOUNCIL_LAUNCH_PROVIDER%"
set "VITACOUNCIL_NATIVE_TOOLS_ENABLED=0"
set "VITACOUNCIL_MODEL_TIMEOUT_SECONDS=120"
echo VitaCouncil 3.2 Astra - %VITACOUNCIL_LAUNCH_PROVIDER% - http://127.0.0.1:%VC_PORT%/
echo Keep this window open. Press Ctrl+C to stop this local service.
"%PYTHON%" -B -P -m uvicorn api.main:app --app-dir "%APP_DIR%" --host 127.0.0.1 --port %VC_PORT% --no-access-log
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%

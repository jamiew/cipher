@echo off
rem Desktop launcher for Windows. The first launch uses the bundled uv to install
rem Python and the analysis libraries (about 2 GB); later launches start in seconds.
setlocal
if not defined CIPHER_HOME set "CIPHER_HOME=%LOCALAPPDATA%\Cipher"
set "UV_PROJECT_ENVIRONMENT=%CIPHER_HOME%\env"
set "UV_PYTHON_INSTALL_DIR=%CIPHER_HOME%\python"
set "PYTHONPYCACHEPREFIX=%CIPHER_HOME%\pycache"
rem the code reads and writes UTF-8 text without naming the encoding; Windows defaults to cp1252
set "PYTHONUTF8=1"
set "RT=%~dp0runtime"

if "%~1"=="--cli" (
  "%RT%\uv.exe" run --project "%RT%\app" --frozen --no-dev --python-preference only-managed python "%RT%\app\sample_cli.py" %*
  exit /b
)

"%RT%\uv.exe" sync --project "%RT%\app" --frozen --no-dev --python-preference only-managed
if errorlevel 1 (
  echo Cipher setup failed. See the messages above.
  pause
  exit /b 1
)

set "PY=%UV_PROJECT_ENVIRONMENT%\Scripts\python.exe"
if "%~1"=="--smoke" (
  "%PY%" "%RT%\app\desktop.py" %*
  exit /b
)
rem minimized console: analysis subprocesses share it instead of flashing their own
start "Cipher" /min "%PY%" "%RT%\app\desktop.py" %*

@echo off
title Session Scribe
setlocal
set "BUILD_DIR=%~dp0"
set "VENV_DIR=%BUILD_DIR%.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_ACT=%VENV_DIR%\Scripts\activate.bat"

if not exist "%VENV_PY%" (
    echo.
    echo [ERROR] Session Scribe virtual environment was not found at:
    echo   "%VENV_DIR%"
    echo.
    echo Expected Python executable:
    echo   "%VENV_PY%"
    echo.
    echo Please create or rebuild the virtual environment inside the Build folder,
    echo then try launching again.
    echo.
    pause
    exit /b 1
)

echo Starting Session Scribe from "%VENV_DIR%"...
cd /d "%BUILD_DIR%"
if exist "%VENV_ACT%" (
    call "%VENV_ACT%"
)
"%VENV_PY%" -m gui.app
set "EXIT_CODE=%ERRORLEVEL%"
if %EXIT_CODE% NEQ 0 (
    echo.
    echo Application exited with error code %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%

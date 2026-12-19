@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\homework-tracker.exe" (
    ".venv\Scripts\homework-tracker.exe" %*
    goto :after
)
set "UV_CMD=uv"
where uv >nul 2>nul
if errorlevel 1 (
    if exist "%LOCALAPPDATA%\Microsoft\WinGet\Packages\astral-sh.uv_Microsoft.Winget.Source_8wekyb3d8bbwe\uv.exe" (
        set "UV_CMD=%LOCALAPPDATA%\Microsoft\WinGet\Packages\astral-sh.uv_Microsoft.Winget.Source_8wekyb3d8bbwe\uv.exe"
    ) else (
        echo [ERROR] uv not found. Please install uv or recreate .venv.
        pause
        exit /b 1
    )
)
"%UV_CMD%" run homework-tracker %*
:after
if errorlevel 1 (
    echo.
    echo [ERROR] Program exited with an error. See output above.
    pause
)

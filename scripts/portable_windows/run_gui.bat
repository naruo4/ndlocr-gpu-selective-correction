@echo off
setlocal EnableExtensions DisableDelayedExpansion
"%~dp0python\python.exe" -I -B -X utf8 -u "%~dp0WEBUI\server.py" --open-browser %*
set "NDLOCR_EXIT=%ERRORLEVEL%"
if not "%NDLOCR_EXIT%"=="0" (
    echo NDLOCR Web UI exited with code %NDLOCR_EXIT%.
    pause
)
exit /b %NDLOCR_EXIT%

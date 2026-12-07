@echo off
setlocal EnableExtensions DisableDelayedExpansion
"%~dp0python\python.exe" -I -B -X utf8 -u "%~dp0PIPELINE\pipeline_windows.py" %*
exit /b %ERRORLEVEL%

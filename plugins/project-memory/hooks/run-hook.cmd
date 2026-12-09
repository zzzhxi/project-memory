@echo off
where py.exe >nul 2>nul
if not errorlevel 1 goto launcher
python.exe "%~dp0project_memory.py"
exit /b %errorlevel%
:launcher
py.exe -3 "%~dp0project_memory.py"
exit /b %errorlevel%

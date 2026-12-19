@echo off
rem Double-click to start. First run creates .venv and installs dependencies.
chcp 65001 >nul
cd /d "%~dp0"
where py >/dev/null 2>nul
if %errorlevel%==0 (py -3 app.py) else (python app.py)
if errorlevel 1 pause

@echo off
rem ContractSentinel launcher. This file is intentionally ASCII-only:
rem cmd.exe parses .bat files with the OEM code page, so Chinese text here
rem can break parsing. All Chinese messages are printed by Python instead.
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto :novenv
start "" ".venv\Scripts\pythonw.exe" -X utf8 "scripts\launch_component.py" %*
goto :done

:novenv
echo.
echo [ERROR] Virtual environment not found: .venv\Scripts\python.exe
echo         Do the first-time setup first (see the recipient readme, section 2):
echo           - double-click the setup bat in this folder, or
echo           - run manually:
echo               python -m venv .venv
echo               .venv\Scripts\pip install -r requirements.txt
echo.
pause
exit /b 2

:done

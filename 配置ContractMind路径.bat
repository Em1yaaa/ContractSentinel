@echo off
rem ============================================================
rem  Tell ContractSentinel where ContractMind is installed.
rem  (ASCII only: cmd.exe reads .bat text in the OEM code page.)
rem
rem  Tip: you can also DRAG the ContractMind folder onto this file -
rem  its path is then passed in as %1 and used directly.
rem ============================================================
setlocal
cd /d "%~dp0"
title ContractSentinel - ContractMind location
set "PYEXE=%~dp0.venv\Scripts\python.exe"

if not exist "%PYEXE%" (
    echo.
    echo   [!] .venv not found.
    echo       Please run the first-time setup bat first.
    echo.
    pause
    exit /b 1
)

if "%~1"=="" goto interactive
"%PYEXE%" scripts\set_contractmind_root.py --set "%~1"
echo.
"%PYEXE%" scripts\first_run_check.py
echo.
pause
exit /b 0

:interactive
"%PYEXE%" scripts\set_contractmind_root.py
echo.
pause
exit /b 0

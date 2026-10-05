@echo off
rem ============================================================
rem  ContractSentinel - first time setup  (ASCII only on purpose:
rem  cmd.exe reads .bat text in the OEM code page, so any non-ASCII
rem  byte inside a .bat can be garbled on another machine.)
rem ============================================================
setlocal
cd /d "%~dp0"
title ContractSentinel - First Time Setup
set "PYEXE=%~dp0.venv\Scripts\python.exe"

echo ============================================================
echo   ContractSentinel  -  First Time Setup
echo ============================================================
echo.

if exist "%PYEXE%" goto deps

echo [1/3] Looking for Python 3.11 ...
set "PYCMD="
py -3.11 -c "import sys" >nul 2>&1
if not errorlevel 1 set "PYCMD=py -3.11"
if defined PYCMD goto makevenv
python -c "import sys;raise SystemExit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>&1
if not errorlevel 1 set "PYCMD=python"
if defined PYCMD goto makevenv

echo.
echo   [!] Python 3.11 x64 was not found on this machine.
echo.
echo       Download:  https://www.python.org/downloads/release/python-3119/
echo       Choose the "Windows installer (64-bit)" package, and during
echo       installation tick "Add python.exe to PATH".
echo.
echo       Python 3.12 / 3.13 / 3.14 will NOT work: the OCR stack
echo       (onnxruntime + rapidocr) and PySide6 are pinned to 3.11.
echo.
pause
exit /b 1

:makevenv
echo       found: %PYCMD%
%PYCMD% -m venv .venv
if errorlevel 1 goto venvfail
if not exist "%PYEXE%" goto venvfail
echo       .venv created.

:deps
echo [2/3] Installing dependencies ...
echo       (about 1.1 GB download, 5-15 minutes depending on your network)
echo.
"%PYEXE%" -m pip install --upgrade pip setuptools wheel -q
"%PYEXE%" -m pip install -r requirements.txt
if errorlevel 1 goto pipfail
rem pip installs by dependency order, not file order, so the CPU build of
rem onnxruntime can overwrite the DirectML one. Re-apply DirectML last so this
rem machine matches the reference machine (rapidocr always keeps the CPU
rem execution provider in its list, so a machine without DirectML still runs).
"%PYEXE%" -m pip install --force-reinstall --no-deps -q onnxruntime-directml==1.24.4
if errorlevel 1 goto pipfail
"%PYEXE%" -c "import PySide6, cv2, onnxruntime, rapidocr_onnxruntime, httpx, win32crypt" >nul 2>&1
if errorlevel 1 goto pipfail
echo.
echo       dependencies installed.

echo [3/3] Environment check ...
echo.
"%PYEXE%" scripts\first_run_check.py
echo.
echo ------------------------------------------------------------
echo   Checking whether ContractMind was found ...
echo.
"%PYEXE%" scripts\set_contractmind_root.py --auto
echo.
echo ------------------------------------------------------------
echo   Setup finished.
echo.
echo   Next steps:
echo     1. Start the ContractMind backend (uvicorn on 127.0.0.1:8000).
echo     2. Double-click the launcher bat to start the overlay.
echo     3. Log in to ContractMind inside the overlay panel once.
echo   Please read the recipient readme (Chinese) for details.
echo ------------------------------------------------------------
pause
exit /b 0

:venvfail
echo.
echo   [!] Could not create .venv. Check that the folder is writable and
echo       that the Python installation is complete.
pause
exit /b 1

:pipfail
echo.
echo   [!] Installing dependencies failed.
echo       - Check your network or proxy, then run this file again.
echo       - If it mentions DirectML or GPU errors, run:
echo           .venv\Scripts\pip uninstall -y onnxruntime-directml
echo         then run this file again (CPU-only, same results, slower OCR).
pause
exit /b 1

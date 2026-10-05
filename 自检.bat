@echo off
rem ASCII-only on purpose (see the launcher header). Python prints the Chinese text.
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto :novenv
echo.
echo [1/6] Sentinel regression suite (M1 / M2 / M3)
".venv\Scripts\python.exe" -X utf8 "scripts\selftest_all.py"
echo.
echo [2/6] Document library (scan once, then reuse)
".venv\Scripts\python.exe" -X utf8 "scripts\qa_doc_library.py"
echo.
echo [3/6] Auto-archive switch (default OFF)
".venv\Scripts\python.exe" -X utf8 "scripts\qa_auto_archive.py"
echo.
echo [4/6] CPU gate / doc-switch / UI false-positive
".venv\Scripts\python.exe" -X utf8 "scripts\qa_cpu_gate.py"
echo.
echo [5/6] Backend conclusions -> boxes on original text
".venv\Scripts\python.exe" -X utf8 "scripts\qa_remote_chain.py"
echo.
echo [6/6] ContractMind alignment suite
".venv\Scripts\python.exe" -X utf8 "scripts\qa_contractmind_all.py"
pause
exit /b 0

:novenv
echo.
echo [ERROR] Virtual environment not found: .venv\Scripts\python.exe
echo.
pause
exit /b 2


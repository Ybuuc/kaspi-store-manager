@echo off
setlocal
cd /d "%~dp0.."
if not exist "lz14\.venv\Scripts\python.exe" (
    python -m venv lz14\.venv
    if errorlevel 1 goto failed
)
"lz14\.venv\Scripts\python.exe" -c "import streamlit" >nul 2>&1
if errorlevel 1 (
    "lz14\.venv\Scripts\python.exe" -m pip install -r lz14\requirements.txt
    if errorlevel 1 goto failed
)
"lz14\.venv\Scripts\python.exe" -m streamlit run lz14\dashboard.py --server.address 127.0.0.1 --browser.gatherUsageStats false
exit /b
:failed
echo Dashboard setup failed. Check Python and internet access, then run again.
pause
exit /b 1

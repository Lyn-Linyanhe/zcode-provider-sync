@echo off
cd /d "%~dp0"
where pythonw >nul 2>&1
if not errorlevel 1 (
  start "" pythonw "%~dp0app.py"
  exit /b 0
)
where pyw >nul 2>&1
if not errorlevel 1 (
  start "" pyw -3 "%~dp0app.py"
  exit /b 0
)
where python >nul 2>&1
if not errorlevel 1 (
  start "" python "%~dp0app.py"
  exit /b 0
)
echo Python 3.10+ was not found. Install Python and add it to PATH.
pause
exit /b 1

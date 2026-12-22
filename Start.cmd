@echo off
setlocal
set "runner=python"
python -B -E -S -c "import sys, sqlite3;sys.exit(sys.version_info[:2] < (3,10))" >nul 2>&1
if not errorlevel 1 goto launch
set "runner=py -3"
py -3 -B -E -S -c "import sys, sqlite3;sys.exit(sys.version_info[:2] < (3,10))" >nul 2>&1
if not errorlevel 1 goto launch
echo Python 3.10+ with SQLite required. Install Python and enable python or py in PATH.
pause
exit /b 1
:launch
%runner% -B -E -S -X utf8 "%~dp0studio.py"
if errorlevel 1 pause

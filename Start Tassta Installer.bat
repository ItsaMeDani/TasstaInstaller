@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul && (start "" pythonw "tassta_installer.py" & exit /b)
where py >nul 2>nul && (start "" py -3 "tassta_installer.py" & exit /b)
where python >nul 2>nul && (python "tassta_installer.py" & exit /b)
echo Python is not installed. Get it from https://www.python.org/downloads/ (tick "Add python.exe to PATH").
pause

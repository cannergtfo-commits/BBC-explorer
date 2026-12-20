@echo off
rem Builds BBC-Explorer.exe (one file, no console window). Needs Python 3.9+ from python.org.
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Get it from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^)
  pause
  exit /b 1
)
py -m pip install --upgrade pyinstaller
if errorlevel 1 goto fail
py -m PyInstaller --noconfirm --clean --onefile --windowed --name BBC-Explorer --add-data "static;static" app.py
if errorlevel 1 goto fail
echo.
echo Done: dist\BBC-Explorer.exe
pause
exit /b 0
:fail
echo Build failed.
pause
exit /b 1

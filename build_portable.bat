@echo off
chcp 65001 >nul
echo Building the portable PlayStation Library Manager...
python -m pip install pyinstaller
if errorlevel 1 exit /b 1
python build_portable.py
if errorlevel 1 exit /b 1
echo.
echo Portable package generated in dist\
pause

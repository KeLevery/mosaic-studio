@echo off
setlocal
set "APP=%~dp0mosaic_studio.py"
set "PYW=C:\Program Files\Python310\pythonw.exe"

if exist "%PYW%" (
    start "" "%PYW%" "%APP%" %*
    exit /b 0
)

where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3.10 "%APP%" %*
    exit /b 0
)

echo.
echo Python 3.10 (with PySide6) was not found.
echo Install Python 3.10, then run:
echo   pip install PySide6 Pillow
echo.
pause
exit /b 1

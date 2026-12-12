@echo off
cd /d "%~dp0"
set "PY="
where python >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
  where py >nul 2>nul
  if not errorlevel 1 set "PY=py -3"
)
if not defined PY goto NOPY
choice /c YN /n /m "Overwrite originals? [Y/N] "
if errorlevel 2 exit /b 0
%PY% "%~dp0clean_comfyui.py" --inplace %*
echo.
pause
exit /b 0
:NOPY
echo Error: Python 3 not found.
pause
exit /b 1

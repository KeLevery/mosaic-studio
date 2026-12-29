@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"

echo 正在打包「打码工坊」独立程序...
python -m PyInstaller ^
  --noconfirm ^
  --clean ^
  --windowed ^
  --onedir ^
  --name "打码工坊" ^
  --icon "app_icon.ico" ^
  --add-data "app_icon.ico;." ^
  --add-data "fonts;fonts" ^
  --exclude-module tkinter ^
  --exclude-module numpy ^
  --exclude-module scipy ^
  --exclude-module matplotlib ^
  --exclude-module cv2 ^
  --exclude-module torch ^
  --exclude-module PySide6.QtWebEngineCore ^
  --exclude-module PySide6.QtWebEngineWidgets ^
  --exclude-module PySide6.QtQml ^
  --exclude-module PySide6.QtQuick ^
  --exclude-module PySide6.Qt3DCore ^
  --exclude-module PySide6.Qt3DRender ^
  --exclude-module PySide6.QtMultimedia ^
  --exclude-module PySide6.QtSql ^
  --exclude-module PySide6.QtCharts ^
  --exclude-module PySide6.QtPdf ^
  --exclude-module PySide6.QtNetwork ^
  --exclude-module PySide6.QtOpenGL ^
  --exclude-module PySide6.QtOpenGLWidgets ^
  --exclude-module PySide6.QtTest ^
  "mosaic_studio.py"

if errorlevel 1 (
  echo.
  echo 打包失败，请检查上方错误信息。
  pause
  exit /b 1
)

echo.
echo 打包完成！输出位置：dist\打码工坊\打码工坊.exe
pause

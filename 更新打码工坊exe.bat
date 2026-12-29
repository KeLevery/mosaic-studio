@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

powershell -NoProfile -Command "if (Get-Process -Name '打码工坊','打码工坊_new' -ErrorAction SilentlyContinue) { exit 1 }"
if errorlevel 1 goto :running

if not exist "dist\打码工坊_new" goto :no_new

rem 保留旧版里的用户设置到新包
if exist "dist\打码工坊\mosaic_studio_settings.json" (
    copy /y "dist\打码工坊\mosaic_studio_settings.json" "dist\打码工坊_new\mosaic_studio_settings.json" >nul
)

rem 删除旧版本目录（只保留最新一份，不再生成备份目录）
if exist "dist\打码工坊" (
    rd /s /q "dist\打码工坊"
    if exist "dist\打码工坊" goto :remove_fail
)

move "dist\打码工坊_new" "dist\打码工坊"
if errorlevel 1 goto :move_fail
if exist "dist\打码工坊\打码工坊_new.exe" ren "dist\打码工坊\打码工坊_new.exe" "打码工坊.exe"
if not exist "dist\打码工坊\打码工坊.exe" goto :move_fail

rem 顺手清理历史遗留的备份目录
for /d %%d in ("dist\打码工坊_*") do if exist "%%~d" rd /s /q "%%~d"

echo.
echo 更新完成：dist\打码工坊\打码工坊.exe
echo 已保留你的设置，旧版本已清理。
echo.
pause
exit /b 0

:running
echo.
echo 请先关闭正在运行的「打码工坊」窗口，再重新双击本脚本。
echo.
pause
exit /b 1

:no_new
echo.
echo 没有找到 dist\打码工坊_new，可能已经更新过了。
if exist "dist\打码工坊\打码工坊.exe" echo 当前版本：dist\打码工坊\打码工坊.exe
echo.
pause
exit /b 0

:remove_fail
echo.
echo 删除旧版本失败，请检查「打码工坊」是否已关闭后重试。
echo.
pause
exit /b 1

:move_fail
echo.
echo 更新失败，请检查 dist 目录是否被占用后重试。
echo.
pause
exit /b 1

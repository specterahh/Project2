@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

echo ========================================
echo 打包办公助手 exe
echo ========================================
echo 需要本机已安装 Python 3.10 或更新版本。打出来的 exe 给别人用时，对方不用再装 Python。
echo 这个脚本只打包，不会启动 New API，也不会打开页面。
echo.

where python >nul 2>&1
if errorlevel 1 goto no_python

echo 安装依赖和 PyInstaller...
python -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto pip_fail

echo.
echo 执行：python -m PyInstaller --noconfirm --clean 办公助手.spec
python -m PyInstaller --noconfirm --clean 办公助手.spec
if errorlevel 1 goto build_fail

echo.
echo 打包完成：dist\运行客户端.exe
echo 把这个 exe 拷到要运行的目录，双击即可。不要把 dist、build 或 exe 提交到 git。
echo.
pause
exit /b 0

:no_python
echo 找不到 python。请先安装 Python 3.10 或更新版本，再双击本文件。
echo.
pause
exit /b 1

:pip_fail
echo pip 安装没有成功，exe 没有生成。
echo.
pause
exit /b 1

:build_fail
echo PyInstaller 没有成功，exe 没有生成。请看上面的报错。
echo.
pause
exit /b 1

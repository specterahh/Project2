@echo off
chcp 65001 >nul
setlocal EnableExtensions
title 办公助手
cd /d "%~dp0"

echo ========================================
echo 启动办公助手
echo ========================================
echo 模型走本机 New API。页面在 4721，管理页仍是 5000。
echo.

call :port_open 3000
if errorlevel 1 goto start_newapi
echo New API 已经在 127.0.0.1:3000 上，不再启动第二个。
goto newapi_ready

:start_newapi
echo 3000 端口还没有服务，准备启动 New API。
where wslc >nul 2>&1
if errorlevel 1 goto no_wslc
echo 执行：wslc start new-api
wslc start new-api
if errorlevel 1 goto create_newapi
goto wait_newapi

:create_newapi
echo.
echo wslc start 没有成功。如果容器还不存在，现在创建并启动。
echo 执行：wslc run -d --name new-api -p 3000:3000 -v new-api-data:/data calciumion/new-api:latest
wslc run -d --name new-api -p 3000:3000 -v new-api-data:/data calciumion/new-api:latest
if errorlevel 1 (
  echo.
  echo 创建命令也没有成功。再等一会儿端口，确认容器是不是其实已经在跑。
)

:wait_newapi
echo 正在等待 New API 在 127.0.0.1:3000 接受连接...
call :wait_port 3000 60
if errorlevel 1 goto newapi_down
echo New API 已在 3000 端口响应。

:newapi_ready
call :port_open 4721
if not errorlevel 1 goto flask_already
if not exist "%~dp0app.py" goto no_app

set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%PY%" goto have_py
set "PY=python"
where python >nul 2>&1
if errorlevel 1 goto no_python

:have_py
echo.
echo 使用 Python：%PY%
echo 工作目录：%~dp0
echo 关掉这个窗口，办公助手会停。New API 会继续在后台跑。
echo 页面起来后会打开 http://127.0.0.1:4721
echo.
start /b "" powershell -NoProfile -ExecutionPolicy Bypass -Command "foreach ($i in 1..60) { try { $c = New-Object System.Net.Sockets.TcpClient; $c.Connect('127.0.0.1', 4721); $c.Close(); Start-Process 'http://127.0.0.1:4721'; exit 0 } catch { Start-Sleep -Milliseconds 500 } }; Write-Host ''; Write-Host '页面没有在 127.0.0.1:4721 起来，浏览器没有打开。请看上面的报错。'"
"%PY%" app.py
if errorlevel 1 goto flask_exit_fail
goto :eof

:flask_already
echo 办公助手已经在 127.0.0.1:4721 上，不再启动第二个。
start "" "http://127.0.0.1:4721"
echo.
echo 这个窗口没有新开页面进程。关掉它不会停掉已经在跑的页面。
echo New API 会继续在后台运行。
echo.
pause
goto :eof

:no_wslc
echo.
echo 启动失败：找不到 wslc。
echo New API 跑在 WSL Container CLI 里，容器名是 new-api，镜像是 calciumion/new-api:latest。
echo 请先装好 wslc，再双击本文件。办公助手没有启动。
echo.
pause
exit /b 1

:newapi_down
echo.
echo 启动失败：127.0.0.1:3000 没有响应。
echo 办公助手没有启动，浏览器也不会打开。
echo 请看上面 wslc 的报错。需要本机有 wslc，容器名 new-api，端口 3000。
echo 手动启动可以试：wslc start new-api
echo 容器还不存在时：wslc run -d --name new-api -p 3000:3000 -v new-api-data:/data calciumion/new-api:latest
echo.
pause
exit /b 1

:no_app
echo.
echo 启动失败：找不到 app.py。请在项目目录里双击 启动办公助手.bat。
echo.
pause
exit /b 1

:no_python
echo.
echo 启动失败：找不到 Python。
echo 可以在项目目录准备 .venv\Scripts\python.exe，或者把 python 加进 PATH。
echo New API 如果刚刚被拉起来，它会继续在后台跑。办公助手没有启动。
echo.
pause
exit /b 1

:flask_exit_fail
echo.
echo 办公助手退出了。上面如果有报错，按那个排查。
pause
exit /b 1

:port_open
powershell -NoProfile -Command "try { $c = New-Object System.Net.Sockets.TcpClient; $iar = $c.BeginConnect('127.0.0.1', %1, $null, $null); if (-not $iar.AsyncWaitHandle.WaitOne(800)) { $c.Close(); exit 1 }; $c.EndConnect($iar); $c.Close(); exit 0 } catch { exit 1 }"
goto :eof

:wait_port
set /a _tries=%2
:wait_port_loop
call :port_open %1
if not errorlevel 1 goto :eof
set /a _tries-=1
if %_tries% LEQ 0 exit /b 1
set /a _mod=_tries %% 5
if %_mod%==0 echo   还在等 127.0.0.1:%1 ...
ping -n 2 127.0.0.1 >nul
goto wait_port_loop

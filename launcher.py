"""exe 的启动，以及 Windows 上弹出选文件夹窗口。

用 python app.py，或者双击 启动办公助手.bat 时，不走这里的启动。
bat 自己会看 3000 端口。exe 里再做一遍，两处就会各启一次。
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser

NEWAPI_RUN = (
    "wslc",
    "run",
    "-d",
    "--name",
    "new-api",
    "-p",
    "3000:3000",
    "-v",
    "new-api-data:/data",
    "calciumion/new-api:latest",
)

_FOLDER_DIALOG = r"""
Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = -join (@(DESC) | ForEach-Object { [char]$_ })
$d.ShowNewFolderButton = $true
$initial = $env:WORKBUDDY_BROWSE_INITIAL
if ($initial) { $d.SelectedPath = $initial }
$result = $d.ShowDialog()
if ($result -eq [System.Windows.Forms.DialogResult]::OK -and $d.SelectedPath) {
  [Console]::Out.Write($d.SelectedPath)
}
"""


class FolderDialogError(Exception):
    pass


def configure_console() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def pause(message: str = "按回车关闭这个窗口。") -> None:
    print()
    try:
        input(message)
    except EOFError:
        return


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_port(port: int, attempts: int = 60, port_open_fn=port_open, sleep_fn=time.sleep) -> bool:
    for left in range(attempts, 0, -1):
        if port_open_fn(port):
            return True
        if left == 1:
            break
        sleep_fn(1)
    return False


def run_command(argv: list[str]) -> bool:
    try:
        completed = subprocess.run(argv, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def ensure_new_api(
    port_open_fn=port_open,
    run_fn=None,
    which_fn=shutil.which,
    sleep_fn=time.sleep,
    log=print,
) -> bool:
    """3000 上没有服务时，用 wslc 把 New API 拉起来。已经在跑就不再启动第二个。"""
    if port_open_fn(3000):
        log("New API 已经在 127.0.0.1:3000 上，不再启动第二个。")
        return True
    log("3000 端口还没有服务，准备启动 New API。")
    if which_fn("wslc") is None:
        log("启动失败：找不到 wslc。")
        log("New API 跑在 WSL Container CLI 里，容器名是 new-api，镜像是 calciumion/new-api:latest。")
        log("请先装好 wslc。办公助手没有启动。")
        return False
    log("执行：wslc start new-api")
    runner = run_fn or run_command
    if not runner(["wslc", "start", "new-api"]):
        log("wslc start 没有成功。如果容器还不存在，现在创建并启动。")
        log(
            "执行：wslc run -d --name new-api -p 3000:3000 -v new-api-data:/data calciumion/new-api:latest"
        )
        runner(list(NEWAPI_RUN))
    log("正在等待 New API 在 127.0.0.1:3000 接受连接...")
    if wait_port(3000, 60, port_open_fn, sleep_fn):
        log("New API 已在 3000 端口响应。")
        return True
    log("启动失败：127.0.0.1:3000 没有响应。")
    log("办公助手没有启动，浏览器也不会打开。")
    log("请看上面 wslc 的报错。需要本机有 wslc，容器名 new-api，端口 3000。")
    log("手动启动可以试：wslc start new-api")
    log("容器还不存在时：wslc run -d --name new-api -p 3000:3000 -v new-api-data:/data calciumion/new-api:latest")
    return False


def open_browser(port: int) -> None:
    webbrowser.open(f"http://127.0.0.1:{port}/")


def open_browser_when_ready(port: int = 4721, attempts: int = 60) -> None:
    for _ in range(attempts):
        if port_open(port, timeout=0.3):
            open_browser(port)
            return
        time.sleep(0.5)
    print()
    print("页面没有在 127.0.0.1:4721 起来，浏览器没有打开。请看上面的报错。")


def startup_for_exe(port: int = 4721) -> bool:
    """给双击 exe 用。返回 False 时不要再启动 Flask。"""
    configure_console()
    print("=" * 40)
    print("启动办公助手")
    print("=" * 40)
    print("模型走本机 New API。页面在 4721，管理页仍是 5000。")
    print()
    if not ensure_new_api():
        pause()
        return False
    if port_open(port):
        print(f"办公助手已经在 127.0.0.1:{port} 上，不再启动第二个。")
        open_browser(port)
        print()
        print("这个窗口没有新开页面进程。关掉它不会停掉已经在跑的页面。")
        print("New API 会继续在后台运行。")
        pause()
        return False
    print()
    print("关掉这个窗口，办公助手会停。New API 会继续在后台跑。")
    print(f"页面起来后会打开 http://127.0.0.1:{port}")
    print()
    threading.Thread(
        target=open_browser_when_ready,
        args=(port,),
        name="open-browser",
        daemon=True,
    ).start()
    return True


def folder_dialog_script() -> str:
    description = "选择办公助手的工作区文件夹"
    codes = ",".join(str(ord(char)) for char in description)
    return _FOLDER_DIALOG.replace("DESC", codes)


def _decode_output(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if b"\x00" in raw[:80]:
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


def _run_dialog(argv: list[str], env: dict) -> str:
    try:
        completed = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            env=env,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FolderDialogError("没有打开选文件夹的窗口。请直接填写路径。") from exc
    text = _decode_output(completed.stdout).strip()
    if completed.returncode != 0 and not text:
        detail = _decode_output(completed.stderr).strip().splitlines()
        tail = detail[-1] if detail else "窗口没有打开"
        raise FolderDialogError(f"没有打开选文件夹的窗口。请直接填写路径。{tail[:120]}")
    return text


def pick_folder(initial: str | None = None, runner=None, system: str | None = None) -> str | None:
    """弹出系统的选文件夹窗口。取消时返回 None。Linux 上说明原因，不假装选到了。"""
    if (system or os.name) != "nt":
        raise FolderDialogError("这里弹不出选文件夹的窗口。请把路径填到输入框，再点保存路径。")
    env = os.environ.copy()
    env["WORKBUDDY_BROWSE_INITIAL"] = initial or ""
    argv = ["powershell", "-NoProfile", "-STA", "-Command", folder_dialog_script()]
    text = (runner or _run_dialog)(argv, env)
    cleaned = (text or "").strip().strip('"')
    return cleaned or None

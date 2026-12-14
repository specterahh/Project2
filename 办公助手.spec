# -*- mode: python ; coding: utf-8 -*-
"""把办公助手打成一个 Windows 控制台 exe。

在项目目录执行：
    python -m PyInstaller --noconfirm --clean 办公助手.spec

模板和静态文件打进 exe。工作区在 exe 旁边，不在解压临时目录里。
"""

datas = [
    ("templates", "templates"),
    ("static", "static"),
    ("workspace/示例-会议记录.txt", "workspace"),
]

hiddenimports = [
    "launcher",
    "agent_loop",
    "tools",
    "workspace_config",
    "office_files",
    "task_store",
    "tool_registry",
    "models_config",
    "platform_hub",
    "knowledge_base",
    "docx",
    "docx.oxml",
    "docx.oxml.ns",
    "lxml",
    "lxml.etree",
    "openpyxl",
    "pypdf",
    "reportlab",
    "reportlab.pdfbase",
    "reportlab.pdfbase.cidfonts",
    "reportlab.pdfbase.ttfonts",
    "reportlab.pdfgen",
    "reportlab.platypus",
]

try:
    from PyInstaller.utils.hooks import collect_data_files, collect_submodules

    hiddenimports += collect_submodules("reportlab")
    hiddenimports += collect_submodules("openpyxl")
    hiddenimports += collect_submodules("pypdf")
    datas += collect_data_files("reportlab")
except Exception:
    pass

a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="运行客户端",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

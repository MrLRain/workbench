# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec：把 Workbench 桌面端打成单文件 exe。

用法：
    .venv\\Scripts\\python.exe -m PyInstaller --noconfirm --clean Workbench.spec

产物：dist/Workbench.exe。可写数据不在包内，而在 exe 同级：
    .env / data/ / workspace/ / materials/ / workbench.log
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()

hiddenimports = []
for package in ("uvicorn", "openharness", "webview", "pymysql", "pypdf", "lark_oapi"):
    try:
        hiddenimports += collect_submodules(package)
    except Exception:
        pass
hiddenimports += [
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
]
hiddenimports = sorted(set(hiddenimports))

datas = [
    (str(ROOT / "workbench" / "static"), "workbench/static"),
    (str(ROOT / "materials" / "business.example.md"), "materials"),
    (str(ROOT / ".env.example"), "."),
]

a = Analysis(
    [str(ROOT / "workbench_exe.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest", "PyInstaller"],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="Workbench",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec：把 Workbench 桌面端打成 macOS 的 Workbench.app。

用法（推荐直接跑 ./build-dmg.sh，它会顺带出 dmg）：
    .venv/bin/python -m PyInstaller --noconfirm --clean Workbench-mac.spec

产物：dist/Workbench.app。可写数据不在包内，而在
~/Library/Application Support/Workbench/（.env / data/ / workspace/ / workbench.log）。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()

import re

VERSION = re.search(
    r'__version__\s*=\s*"([^"]+)"',
    (ROOT / "workbench" / "__init__.py").read_text(encoding="utf-8"),
).group(1)

hiddenimports = []
for package in ("uvicorn", "openharness", "pymysql", "pypdf", "objc", "lark_oapi"):
    try:
        hiddenimports += collect_submodules(package)
    except Exception:
        pass
hiddenimports += [
    "webview",
    "webview.platforms.cocoa",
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
    excludes=["tkinter", "pytest", "PyInstaller", "pythonnet"],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Workbench",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Workbench",
)

app = BUNDLE(
    coll,
    name="Workbench.app",
    bundle_identifier="com.workbench.desktop",
    info_plist={
        "CFBundleDisplayName": "Workbench",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,
        # WebView 加载 http://127.0.0.1 本地服务，需放行本地网络
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    },
)
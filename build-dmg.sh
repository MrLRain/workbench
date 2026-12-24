#!/bin/bash
# 把 Workbench 桌面端打成 macOS dmg。
#
# 用法：./build-dmg.sh
# 产物：dist/Workbench-<版本>-macos-<架构>.dmg
#       （内含 Workbench.app、Applications 快捷方式、.env.example、materials 样例）
# 版本：每次运行自动把 workbench/__init__.py 的补丁版本 +1（0.2.0 → 0.2.1），
#       DMG 与 app 内的版本号同步；要升 minor / major 直接手改 __init__.py。
#
# 首次运行会自动往 .venv 里补装 pyinstaller / pywebview（含 mac 所需 pyobjc）。
set -euo pipefail
cd "$(dirname "$0")"

PY=.venv/bin/python
if [ ! -x "$PY" ]; then
    echo "[ERROR] 找不到 $PY，先建好虚拟环境并安装 requirements.txt" >&2
    exit 1
fi

echo "==> 版本号 +1"
"$PY" packaging/bump_version.py

echo "==> 检查打包依赖"
if ! "$PY" -c "import PyInstaller, webview" >/dev/null 2>&1; then
    echo "==> 补装 pyinstaller / pywebview"
    if command -v uv >/dev/null 2>&1; then
        uv pip install --python "$PY" "pyinstaller>=6.22" "pywebview>=6.2"
    else
        "$PY" -m pip install "pyinstaller>=6.22" "pywebview>=6.2"
    fi
fi

VERSION=$("$PY" -c "import workbench; print(workbench.__version__)")
ARCH=$(uname -m)
DMG="dist/Workbench-${VERSION}-macos-${ARCH}.dmg"

echo "==> PyInstaller 构建 Workbench.app"
"$PY" -m PyInstaller --noconfirm --clean Workbench-mac.spec

echo "==> ad-hoc 签名（Apple Silicon 必须签名才能运行）"
codesign --force --deep --sign - dist/Workbench.app

echo "==> 组装 dmg 内容"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
cp -R dist/Workbench.app "$STAGE/"
ln -s /Applications "$STAGE/Applications"
cp .env.example "$STAGE/.env.example"
mkdir -p "$STAGE/materials"
cp materials/business.example.md "$STAGE/materials/"

echo "==> hdiutil 出 dmg"
rm -f "$DMG"
hdiutil create -volname "Workbench" -srcfolder "$STAGE" -ov -format UDZO "$DMG"

echo
echo "[OK] 产物: $DMG"
echo "     拖 Workbench.app 到 Applications 即可；配置与数据在"
echo "     ~/Library/Application Support/Workbench/（.env / data / workspace / workbench.log）"
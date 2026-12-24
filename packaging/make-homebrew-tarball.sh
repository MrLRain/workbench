#!/usr/bin/env bash
# 生成 Homebrew 用的源码 tarball：只含 workbench 包、CLI 入口和最小依赖清单。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(grep -m1 '__version__' "$ROOT/workbench/__init__.py" | sed -E 's/.*"([^"]+)".*/\1/')"
OUT="${1:-$ROOT/dist/workbench-homebrew-${VERSION}.tar.gz}"
STAGE="$(mktemp -d)"
trap 'find "$STAGE" -depth -delete 2>/dev/null || true' EXIT

mkdir -p "$STAGE/pkg" "$(dirname "$OUT")"
cp "$ROOT/requirements-cli.txt" "$STAGE/pkg/requirements-cli.txt"
cp "$ROOT/packaging/homebrew/wb" "$STAGE/pkg/wb"
chmod +x "$STAGE/pkg/wb"

tar -C "$ROOT" \
  --exclude='workbench/data' \
  --exclude='workbench/exports' \
  --exclude='workbench/__pycache__' \
  --exclude='workbench/*.pyc' \
  -cf - workbench | tar -C "$STAGE/pkg" -xf -

tar -czf "$OUT" -C "$STAGE/pkg" .
if command -v shasum >/dev/null 2>&1; then
  SHA="$(shasum -a 256 "$OUT" | awk '{print $1}')"
else
  SHA="$(sha256sum "$OUT" | awk '{print $1}')"
fi

FORMULA="$(dirname "$OUT")/workbench.rb"
sed -e "s/REPLACE_WITH_SHA256/$SHA/" -e "s/version \"0.1.0\"/version \"$VERSION\"/" \
  "$ROOT/packaging/homebrew/workbench.rb" > "$FORMULA"

echo "$OUT"
echo "$FORMULA"
echo "$SHA"

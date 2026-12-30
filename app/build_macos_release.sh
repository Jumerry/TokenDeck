#!/bin/bash
# 构建 macOS 发布产物：dist/TokenDeck.app -> release/TokenDeck-<version>-macOS.zip / .dmg
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="${1:-$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/wooldash/version.py" | head -1)}"
VERSION="${VERSION:-0.0.0}"
cd "$ROOT"

# 发布包必须同时内置 arm64 / x86_64 后端，避免 Intel Mac 无可用后端
REQUIRE_UNIVERSAL_BACKEND=1 bash app/build.sh

REL="$ROOT/release"
rm -rf "$REL/macos-stage"
mkdir -p "$REL/macos-stage"
cp -R "$ROOT/dist/TokenDeck.app" "$REL/macos-stage/"
ln -s /Applications "$REL/macos-stage/Applications"

ZIP="$REL/TokenDeck-${VERSION}-macOS.zip"
DMG="$REL/TokenDeck-${VERSION}-macOS.dmg"
rm -f "$ZIP" "$DMG"
ditto -c -k --sequesterRsrc --keepParent "$ROOT/dist/TokenDeck.app" "$ZIP"
hdiutil create -volname "TokenDeck" -srcfolder "$REL/macos-stage" -ov -format ULMO "$DMG" >/dev/null
rm -rf "$REL/macos-stage"

echo "built:"
ls -lh "$ZIP" "$DMG"

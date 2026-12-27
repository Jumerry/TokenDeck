#!/bin/bash
# 编译原生 macOS 应用壳 -> dist/TokenDeck.app
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$ROOT/dist/TokenDeck.app"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/wooldash/version.py" | head -1)"
VERSION="${VERSION:-0.0.0}"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>TokenDeck</string>
  <key>CFBundleDisplayName</key><string>TokenDeck</string>
  <key>CFBundleIdentifier</key><string>local.tokendeck.app</string>
  <key>CFBundleExecutable</key><string>TokenDeck</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${VERSION}</string>
  <key>CFBundleVersion</key><string>${VERSION}</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
</dict></plist>
PLIST
# 把运行时拷进 bundle：应用单独拷走也能跑
rm -rf "$APP/Contents/Resources/wool"
mkdir -p "$APP/Contents/Resources/wool"
cp "$ROOT/wool" "$APP/Contents/Resources/wool/wool"
cp -R "$ROOT/wooldash" "$APP/Contents/Resources/wool/wooldash"
cp -R "$ROOT/web" "$APP/Contents/Resources/wool/web"
cp "$ROOT/assets/icons/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
find "$APP/Contents/Resources/wool" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
swiftc -O -framework Cocoa -framework WebKit "$ROOT/app/main.swift" -o "$APP/Contents/MacOS/TokenDeck"
# ad-hoc 签名，避免 Gatekeeper 对本机编译产物报错
codesign --force --deep --sign - "$APP" >/dev/null 2>&1 || true
echo "built: $APP"

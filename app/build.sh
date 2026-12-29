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
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
</dict></plist>
PLIST
# 把源码运行时拷进 bundle（Intel 无内置后端或 PyInstaller 缺失时回退系统 python3 用）
rm -rf "$APP/Contents/Resources/wool"
mkdir -p "$APP/Contents/Resources/wool"
cp "$ROOT/wool" "$APP/Contents/Resources/wool/wool"
cp -R "$ROOT/wooldash" "$APP/Contents/Resources/wool/wooldash"
cp "$ROOT/assets/icons/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"

# 优先打包独立后端可执行文件（不依赖系统 python3 / Command Line Tools）
BACKEND_BUILT=0
if python3 -m PyInstaller --version >/dev/null 2>&1; then
  BACKEND_DIST="$ROOT/build/macos-backend-dist"
  BACKEND_WORK="$ROOT/build/macos-backend-work"
  rm -rf "$BACKEND_DIST" "$BACKEND_WORK"
  python3 -m PyInstaller --noconfirm --clean --distpath "$BACKEND_DIST" --workpath "$BACKEND_WORK" "$ROOT/app/TokenDeckBackend.spec" >/dev/null
  HOST_ARCH="$(uname -m)"
  [ "$HOST_ARCH" = "arm64" ] || HOST_ARCH="x86_64"
  BACKEND_DIR="$APP/Contents/Resources/wool/backend/macos-$HOST_ARCH"
  rm -rf "$APP/Contents/Resources/wool/backend"
  mkdir -p "$BACKEND_DIR"
  cp -R "$BACKEND_DIST/TokenDeckBackend/." "$BACKEND_DIR/"
  # 精简未使用的 Python 扩展（保留 UTF-8/中文/SSL/SQLite/XML 等所需模块）
  DYNLOAD="$BACKEND_DIR/_internal/python3.9/lib-dynload"
  if [ -d "$DYNLOAD" ]; then
    for name in _decimal _codecs_jp _codecs_hk _codecs_tw _codecs_kr _codecs_iso2022; do
      rm -f "$DYNLOAD/${name}".*.so
    done
  fi
  BACKEND_BUILT=1
  echo "bundled backend ($HOST_ARCH): $(du -sh "$BACKEND_DIR" | cut -f1)"
else
  echo "WARN: 未安装 PyInstaller，将不内置后端可执行文件（目标机器需要自带 python3）。" >&2
fi

# 内置后端已带 web 资源；仅在无内置后端时复制外层 web 供源码运行
if [ "$BACKEND_BUILT" = "0" ]; then
  cp -R "$ROOT/web" "$APP/Contents/Resources/wool/web"
fi
find "$APP/Contents/Resources/wool" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

# 编译 universal2 原生壳（arm64 + x86_64），并显式指定最低系统版本
TMPBIN="$(mktemp -d)"
trap 'rm -rf "$TMPBIN"' EXIT
swiftc -O -target arm64-apple-macos14.0 -framework Cocoa -framework WebKit "$ROOT/app/main.swift" -o "$TMPBIN/TokenDeck-arm64"
swiftc -O -target x86_64-apple-macos14.0 -framework Cocoa -framework WebKit "$ROOT/app/main.swift" -o "$TMPBIN/TokenDeck-x86_64"
lipo -create "$TMPBIN/TokenDeck-arm64" "$TMPBIN/TokenDeck-x86_64" -output "$APP/Contents/MacOS/TokenDeck"
chmod +x "$APP/Contents/MacOS/TokenDeck"
# ad-hoc 签名，避免 Gatekeeper 对本机编译产物报错
codesign --force --deep --sign - "$APP" >/dev/null 2>&1 || true
echo "built: $APP"

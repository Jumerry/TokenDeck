#!/bin/bash
# 构建按芯片拆分的 macOS 发布产物：
#   release/TokenDeck-<version>-macOS-arm64.zip / .dmg
#   release/TokenDeck-<version>-macOS-x86_64.zip / .dmg
# 可通过 MACOS_RELEASE_ARCHS="arm64 x86_64"（默认）或单个架构覆盖。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="${1:-$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/wooldash/version.py" | head -1)}"
VERSION="${VERSION:-0.0.0}"
cd "$ROOT"

REL="$ROOT/release"
mkdir -p "$REL" "$ROOT/build"

HOST_ARCH="$(uname -m)"
[ "$HOST_ARCH" = "arm64" ] || HOST_ARCH="x86_64"
ARCHS="${MACOS_RELEASE_ARCHS:-arm64 x86_64}"
case "$ARCHS" in
  *[![:space:]]*) ;;
  *) echo "ERROR: MACOS_RELEASE_ARCHS 不能为空" >&2; exit 1 ;;
esac
BUILT_HOST=0

for arch in $ARCHS; do
  case "$arch" in
    arm64|x86_64) ;;
    *) echo "ERROR: 不支持的 macOS 架构：$arch" >&2; exit 1 ;;
  esac
  echo "==> building macOS $arch package"
  # 发布包必须内置目标架构后端；单架构构建只打入对应架构
  TARGET_ARCH="$arch" REQUIRE_UNIVERSAL_BACKEND=1 bash app/build.sh

  APP_SRC="$ROOT/dist/TokenDeck.app"
  APP_HOLD="$ROOT/build/macos-app-$arch"
  rm -rf "$APP_HOLD"
  mkdir -p "$APP_HOLD"
  cp -R "$APP_SRC" "$APP_HOLD/TokenDeck.app"
  APP_DIR="$APP_HOLD/TokenDeck.app"

  # 校验：壳与内置后端均只包含目标架构，且不混入另一架构
  SHELL_ARCHS="$(lipo -archs "$APP_DIR/Contents/MacOS/TokenDeck")"
  if [ "$SHELL_ARCHS" != "$arch" ]; then
    echo "ERROR: 原生壳架构与目标不符（期望 ${arch}，实际 ${SHELL_ARCHS}）" >&2
    exit 1
  fi
  BACKEND="$APP_DIR/Contents/Resources/wool/backend/macos-$arch/TokenDeckBackend"
  if [ ! -x "$BACKEND" ]; then
    echo "ERROR: 缺少内置后端：$BACKEND" >&2
    exit 1
  fi
  BACKEND_ARCHS="$(lipo -archs "$BACKEND")"
  if [ "$BACKEND_ARCHS" != "$arch" ]; then
    echo "ERROR: 内置后端架构与目标不符（期望 ${arch}，实际 ${BACKEND_ARCHS}）" >&2
    exit 1
  fi
  if [ "$arch" = "arm64" ]; then OTHER="x86_64"; else OTHER="arm64"; fi
  if [ -e "$APP_DIR/Contents/Resources/wool/backend/macos-$OTHER" ]; then
    echo "ERROR: 单架构包不应包含 $OTHER 后端目录" >&2
    exit 1
  fi

  ZIP="$REL/TokenDeck-${VERSION}-macOS-${arch}.zip"
  DMG="$REL/TokenDeck-${VERSION}-macOS-${arch}.dmg"
  rm -f "$ZIP" "$DMG"
  ditto -c -k --sequesterRsrc --keepParent "$APP_DIR" "$ZIP"

  STAGE="$ROOT/build/macos-dmg-stage-$arch"
  rm -rf "$STAGE"
  mkdir -p "$STAGE"
  cp -R "$APP_DIR" "$STAGE/"
  ln -s /Applications "$STAGE/Applications"
  hdiutil create -volname "TokenDeck-$arch" -srcfolder "$STAGE" -ov -format ULMO "$DMG" >/dev/null
  rm -rf "$STAGE"

  if [ "$arch" = "$HOST_ARCH" ]; then BUILT_HOST=1; fi
  echo "built $arch:"
  ls -lh "$ZIP" "$DMG"
done

# dist/TokenDeck.app 保留宿主架构版本，方便本地直接运行；未构建宿主架构时保留最后构建结果
if [ "$BUILT_HOST" = "1" ]; then
  rm -rf "$ROOT/dist/TokenDeck.app"
  cp -R "$ROOT/build/macos-app-$HOST_ARCH/TokenDeck.app" "$ROOT/dist/TokenDeck.app"
fi

# 清理同版本旧的通用包与旧 staging，避免与拆分产物混淆
rm -f "$REL/TokenDeck-${VERSION}-macOS.zip" "$REL/TokenDeck-${VERSION}-macOS.dmg"
rm -rf "$REL/macos-stage"

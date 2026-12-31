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
# 把源码运行时拷进 bundle（内置后端缺失或回退系统 python3 时用）
rm -rf "$APP/Contents/Resources/wool"
mkdir -p "$APP/Contents/Resources/wool"
cp "$ROOT/wool" "$APP/Contents/Resources/wool/wool"
cp -R "$ROOT/wooldash" "$APP/Contents/Resources/wool/wooldash"
cp "$ROOT/assets/icons/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"

BACKEND_ROOT="$APP/Contents/Resources/wool/backend"
rm -rf "$BACKEND_ROOT"
mkdir -p "$BACKEND_ROOT"

HOST_ARCH="$(uname -m)"
[ "$HOST_ARCH" = "arm64" ] || HOST_ARCH="x86_64"
if [ "$HOST_ARCH" = "arm64" ]; then OTHER_ARCH="x86_64"; else OTHER_ARCH="arm64"; fi
BUILD_ARCH="${TARGET_ARCH:-}"
if [ -n "$BUILD_ARCH" ] && [ "$BUILD_ARCH" != "arm64" ] && [ "$BUILD_ARCH" != "x86_64" ]; then
  echo "ERROR: TARGET_ARCH 仅支持 arm64 / x86_64（当前：${BUILD_ARCH}）" >&2
  exit 1
fi
BACKEND_BUILT=0

# 检查目录内 TokenDeckBackend 是否为目标架构的可执行文件
backend_arch_ok() {  # $1=目录 $2=arm64|x86_64
  local bin="$1/TokenDeckBackend"
  [ -f "$bin" ] && [ -x "$bin" ] || return 1
  local archs
  archs="$(lipo -archs "$bin" 2>/dev/null)" || return 1
  [[ " $archs " == *" $2 "* ]]
}

prune_backend() {  # 精简未使用的 Python 扩展（保留 UTF-8/中文/SSL/SQLite/XML 等所需模块）
  local dir="$1" dyn name
  for dyn in "$dir"/_internal/python*/lib-dynload; do
    [ -d "$dyn" ] || continue
    for name in _decimal _codecs_jp _codecs_hk _codecs_tw _codecs_kr _codecs_iso2022; do
      rm -f "$dyn/"${name}.*.so 2>/dev/null || true
    done
  done
}

build_backend() {  # $1=Python 命令 $2=目标架构(arm64|x86_64)
  local py="$1" arch="$2"
  # 先把相对 PATH 的解释器解析成绝对路径：后面为兼容 Rosetta 会前置 CLT bin，
  # 若仍是 "python3" 会被 /Library/Developer/CommandLineTools/usr/bin/python3 抢走。
  if [[ "$py" != */* ]]; then
    py="$(command -v "$py" || true)"
  fi
  if [ -z "$py" ] || [ ! -x "$py" ]; then
    echo "ERROR: 找不到可用的 Python 解释器：$1" >&2
    return 1
  fi
  local dist="$ROOT/build/macos-backend-dist-$arch"
  local work="$ROOT/build/macos-backend-work-$arch"
  local dir="$BACKEND_ROOT/macos-$arch"
  rm -rf "$dist" "$work"
  # Apple Silicon 上交叉构建 x86_64 时，/usr/bin/lipo 等 xcrun shim 在 Rosetta 下无法加载
  # 仅在该次 PyInstaller 调用前置 CLT 直接二进制目录，避免影响后续 swiftc 的 SDK 查找
  local tool_path="$PATH"
  if [ -x /Library/Developer/CommandLineTools/usr/bin/lipo ]; then
    tool_path="/Library/Developer/CommandLineTools/usr/bin:$PATH"
  fi
  PATH="$tool_path" "$py" -m PyInstaller --noconfirm --clean --distpath "$dist" --workpath "$work" "$ROOT/app/TokenDeckBackend.spec" >/dev/null
  rm -rf "$dir"
  mkdir -p "$dir"
  cp -R "$dist/TokenDeckBackend/." "$dir/"
  prune_backend "$dir"
  if ! backend_arch_ok "$dir" "$arch"; then
    echo "ERROR: 内置后端架构与目标不符（期望 ${arch}）：$(file "$dir/TokenDeckBackend" 2>/dev/null || echo 缺失)" >&2
    rm -rf "$dir"
    return 1
  fi
  echo "bundled backend ($arch): $(du -sh "$dir" | cut -f1)"
}

prebuilt_fresh() {  # $1=arch：预构建后端存在且不比源码旧
  local dir="$ROOT/build/prebuilt-backends/macos-$1"
  [ -f "$dir/TokenDeckBackend" ] || return 1
  local newer
  newer="$(find "$ROOT/wooldash" "$ROOT/app/backend_entry.py" "$ROOT/app/TokenDeckBackend.spec" -type f \( -name '*.py' -o -name '*.spec' -o -name '*.sh' \) -newer "$dir/TokenDeckBackend" 2>/dev/null | head -1)"
  [ -z "$newer" ]
}

cache_prebuilt() {  # $1=arch：把刚构建的后端缓存到 build/prebuilt-backends
  local src="$BACKEND_ROOT/macos-$1"
  local dst="$ROOT/build/prebuilt-backends/macos-$1"
  [ -x "$src/TokenDeckBackend" ] || return 0
  rm -rf "$dst"
  mkdir -p "$ROOT/build/prebuilt-backends"
  cp -R "$src" "$dst"
}

use_prebuilt() {  # $1=arch
  local arch="$1"
  local src="$ROOT/build/prebuilt-backends/macos-$arch"
  if prebuilt_fresh "$arch" && backend_arch_ok "$src" "$arch"; then
    mkdir -p "$BACKEND_ROOT/macos-$arch"
    local dst="$BACKEND_ROOT/macos-$arch"
    cp -R "$src/." "$dst/"
    # 预构建缓存复用 Python 后端，静态资源始终取本次构建的源码。
    rm -rf "$dst/_internal/web"
    cp -R "$ROOT/web" "$dst/_internal/web"
    echo "bundled backend ($arch, prebuilt): $(du -sh "$BACKEND_ROOT/macos-$arch" | cut -f1)"
    return 0
  fi
  return 1
}

# 确保指定架构的内置后端存在：优先本机/专用 PyInstaller 构建，其次使用最新预构建缓存
ensure_backend() {  # $1=arch
  local arch="$1"
  local py=""
  if [ "$arch" = "$HOST_ARCH" ]; then
    py="${PYINSTALLER_PY:-python3}"
  else
    case "$arch" in
      x86_64) py="${PYINSTALLER_PY_X86_64:-}" ;;
      arm64) py="${PYINSTALLER_PY_ARM64:-}" ;;
    esac
  fi
  if [ -n "$py" ] && "$py" -m PyInstaller --version >/dev/null 2>&1; then
    build_backend "$py" "$arch"
    cache_prebuilt "$arch"
    BACKEND_BUILT=1
    return 0
  fi
  if use_prebuilt "$arch"; then
    BACKEND_BUILT=1
    return 0
  fi
  if [ "$arch" = "$HOST_ARCH" ]; then
    echo "WARN: 未安装 PyInstaller（${py:-python3}）且没有最新预构建后端，宿主架构 $HOST_ARCH 不内置后端。" >&2
  fi
  return 1
}

if [ -n "$BUILD_ARCH" ]; then
  # 单架构构建（发布包按芯片拆分）：只内置目标架构后端
  ensure_backend "$BUILD_ARCH" || true
  if ! backend_arch_ok "$BACKEND_ROOT/macos-$BUILD_ARCH" "$BUILD_ARCH"; then
    if [ "${REQUIRE_UNIVERSAL_BACKEND:-0}" = "1" ]; then
      echo "ERROR: 缺少内置后端架构：${BUILD_ARCH}（需要可用的 PyInstaller 或 build/prebuilt-backends/macos-${BUILD_ARCH}）" >&2
      exit 1
    fi
    echo "WARN: 缺少内置后端架构：${BUILD_ARCH}；对应机器的版本需要系统 python3 兜底。" >&2
  fi
else
  # 通用构建（未指定 TARGET_ARCH 时的开发构建）：宿主架构优先，其次另一架构
  ensure_backend "$HOST_ARCH" || true
  ensure_backend "$OTHER_ARCH" || true
  MISSING_ARCHS=""
  for arch in arm64 x86_64; do
    if ! backend_arch_ok "$BACKEND_ROOT/macos-$arch" "$arch"; then
      MISSING_ARCHS="$MISSING_ARCHS $arch"
    fi
  done
  if [ -n "$MISSING_ARCHS" ]; then
    if [ "${REQUIRE_UNIVERSAL_BACKEND:-0}" = "1" ]; then
      echo "ERROR: 缺少内置后端架构：${MISSING_ARCHS}（需要可用的 PyInstaller 或 build/prebuilt-backends/macos-<arch>）" >&2
      exit 1
    fi
    echo "WARN: 缺少内置后端架构：${MISSING_ARCHS}；对应机器的版本需要系统 python3 兜底。" >&2
  fi
fi

# 内置后端已带 web 资源；仅在宿主架构无内置后端时复制外层 web 供源码运行
if [ "$BACKEND_BUILT" = "0" ]; then
  cp -R "$ROOT/web" "$APP/Contents/Resources/wool/web"
fi
find "$APP/Contents/Resources/wool" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

if [ -n "$BUILD_ARCH" ]; then
  # 单架构原生壳（按芯片拆分发布包）
  swiftc -O -target "${BUILD_ARCH}-apple-macos14.0" -framework Cocoa -framework WebKit "$ROOT/app/main.swift" -o "$APP/Contents/MacOS/TokenDeck"
  SHELL_ARCHS="$(lipo -archs "$APP/Contents/MacOS/TokenDeck" 2>/dev/null || true)"
  if [ "$SHELL_ARCHS" != "$BUILD_ARCH" ]; then
    echo "ERROR: 原生壳架构与目标不符（期望 ${BUILD_ARCH}，实际 ${SHELL_ARCHS:-未知}）" >&2
    exit 1
  fi
else
  # 编译 universal2 原生壳（arm64 + x86_64），并显式指定最低系统版本
  TMPBIN="$(mktemp -d)"
  trap 'rm -rf "$TMPBIN"' EXIT
  swiftc -O -target arm64-apple-macos14.0 -framework Cocoa -framework WebKit "$ROOT/app/main.swift" -o "$TMPBIN/TokenDeck-arm64"
  swiftc -O -target x86_64-apple-macos14.0 -framework Cocoa -framework WebKit "$ROOT/app/main.swift" -o "$TMPBIN/TokenDeck-x86_64"
  lipo -create "$TMPBIN/TokenDeck-arm64" "$TMPBIN/TokenDeck-x86_64" -output "$APP/Contents/MacOS/TokenDeck"
fi
chmod +x "$APP/Contents/MacOS/TokenDeck"
# ad-hoc 签名，避免 Gatekeeper 对本机编译产物报错
codesign --force --deep --sign - "$APP" >/dev/null 2>&1 || true
echo "built: $APP (${BUILD_ARCH:-universal2})"

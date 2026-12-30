set -eu
parent=$1
backend=$2
target=$3
app=$4
result=$5
version=$6
ready=$7
stage=$(dirname "$app")
backup="$stage/previous.app"

fail() {
  reason=$1
  printf '%s\n' "$reason" >&2
  if [ -d "$backup" ]; then
    if [ -e "$target" ]; then mv "$target" "$stage/failed.app" || true; fi
    mv "$backup" "$target" || reason="$reason；旧版本保留在更新暂存目录"
  fi
  if printf '{"status":"error","version":"%s","error":"%s"}\n' "$version" "$reason" > "$result.tmp"; then
    mv -f "$result.tmp" "$result" || true
  fi
  if [ ! -d "$backup" ]; then /bin/rm -rf "$stage"; fi
  if ! kill -0 "$parent" 2>/dev/null; then /usr/bin/open "$target" || true; fi
  exit 1
}

: > "$ready"
for ((i=0; i<60; i++)); do
  if ! kill -0 "$parent" 2>/dev/null && ! kill -0 "$backend" 2>/dev/null; then break; fi
  sleep 1
done
if kill -0 "$parent" 2>/dev/null || kill -0 "$backend" 2>/dev/null; then fail '等待 TokenDeck 退出超时'; fi
# 写入结果后让新进程读取；若启动请求失败，立即恢复旧应用。
mv "$target" "$backup" || fail '无法替换应用，请检查应用目录权限'
mv "$app" "$target" || fail '无法写入新版本'
if ! printf '{"status":"installed","version":"%s"}\n' "$version" > "$result.tmp" || ! mv -f "$result.tmp" "$result"; then
  fail '无法记录更新结果，已尝试恢复旧版本'
fi
/usr/bin/open "$target" || fail '新版本启动失败，已尝试恢复旧版本'
/bin/rm -rf "$stage"

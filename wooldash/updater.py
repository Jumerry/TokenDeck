"""检查 GitHub Release、验证下载并调度桌面自动更新。"""
from __future__ import annotations

import hashlib
import html
import json
import os
import platform
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET
from pathlib import Path

from . import desktop_update, sslctx, store
from .version import GITHUB_REPO, __version__ as CURRENT_VERSION

API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
_UA = f"TokenDeck/{CURRENT_VERSION}"
_CACHE_TTL = 600
_AUTO_INTERVAL = 60 * 60
_ARTIFACT_LIMIT = 300 * 1024 * 1024
_DOWNLOAD_TIMEOUT = 30
_DOWNLOAD_ATTEMPTS = 3
_DOWNLOAD_RETRY_DELAY = 2.0
_AUTO_KEY = "desktop_auto_update"
_ACTIVE_STATES = ("checking", "downloading", "installing")
_desktop: desktop_update.Desktop | None = None
_ARCH_TOKENS = {
    "arm64": ("arm64", "aarch64"),
    "x86_64": ("x86_64", "amd64", "x64", "intel"),
}
_MAC_ARCH_MARKERS = ("arm64", "aarch64", "x86_64", "amd64", "x64", "intel")

_lock = threading.RLock()
_cache = {"at": 0.0, "release": None, "error": ""}
_state = {
    "status": "idle", "asset": "", "received": 0, "total": 0,
    "error": "", "started_at": 0.0, "finished_at": 0.0,
}
_download_thread: threading.Thread | None = None
_ssl_ctx = sslctx.default_context


def platform_info() -> tuple[str, str]:
    arch = platform.machine().lower()
    if os.name == "nt":
        return "windows", arch
    if sys.platform == "darwin":
        return "macos", arch
    return "linux", arch


def _parse_version(value: str):
    s = str(value or "").strip().lstrip("vV")
    m = re.match(r"^(\d+(?:\.\d+)*)(?:[-+].*)?$", s)
    if not m:
        return None
    return tuple(int(x) for x in m.group(1).split("."))


def is_newer(latest: str, current: str = CURRENT_VERSION) -> bool:
    a, b = _parse_version(latest), _parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def _headers(accept: str) -> dict:
    headers = {"User-Agent": _UA, "Accept": accept}
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if token and accept == "application/vnd.github+json":
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _json_get(url: str, timeout: int = 10) -> dict:
    headers = _headers("application/vnd.github+json")
    headers["X-GitHub-Api-Version"] = "2022-11-28"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
        return json.loads(r.read().decode("utf-8", errors="replace") or "{}")


def parse_release_atom(xml_text: str) -> dict | None:
    """解析 GitHub Releases Atom 源（API 限流时的只读备用源）。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entry = root.find("a:entry", ns)
    if entry is None:
        return None
    title = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
    updated = (entry.findtext("a:updated", default="", namespaces=ns) or "").strip()
    content_raw = entry.findtext("a:content", default="", namespaces=ns) or ""
    link = None
    for ln in entry.findall("a:link", ns):
        if ln.get("rel") == "alternate":
            link = ln.get("href")
            break
    href = str(link or "").strip()
    if "/releases/tag/" in href:
        tag = href.rstrip("/").split("/")[-1]
    else:
        tag = title.split(" ")[-1] if title else ""
    version = tag.lstrip("vV")
    if not version:
        return None
    notes = re.sub(r"<[^>]+>", "", html.unescape(content_raw)).strip()
    base = f"https://github.com/{GITHUB_REPO}/releases/download/{tag}"
    assets = []
    for plat_name in ("macOS-arm64.dmg", "macOS-arm64.zip",
                      "macOS-x86_64.dmg", "macOS-x86_64.zip",
                      "macOS.dmg", "macOS.zip", "Windows-Setup.exe", "Windows.zip"):
        name = f"TokenDeck-{version}-{plat_name}"
        assets.append({"name": name, "size": 0, "download_url": f"{base}/{name}", "digest": ""})
    return {
        "tag": tag,
        "version": version,
        "name": title or tag,
        "notes": notes[:8000],
        "published_at": updated,
        "release_url": href or f"https://github.com/{GITHUB_REPO}/releases/tag/{tag}",
        "prerelease": False,
        "draft": False,
        "assets": assets,
        "source": "atom",
    }


def _fetch_atom(timeout: int = 10) -> tuple[dict | None, str]:
    url = f"https://github.com/{GITHUB_REPO}/releases.atom"
    try:
        req = urllib.request.Request(url, headers=_headers("application/atom+xml"))
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            raw = r.read().decode("utf-8", errors="replace")
        rel = parse_release_atom(raw)
        if rel is None:
            return None, "GitHub Releases Atom 源解析失败"
        try:
            manifest = _checksum_manifest(rel)
        except Exception:
            manifest = {}
        if manifest:
            rel["assets"] = [
                {**asset, "digest": "sha256:" + manifest[asset["name"]]}
                for asset in rel["assets"]
                if asset["name"] in manifest
            ]
        return rel, ""
    except Exception as exc:
        return None, f"GitHub Releases Atom 源不可用：{exc}"


def _normalize_release(raw: dict) -> dict:
    assets = []
    for a in raw.get("assets") or []:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "").strip()
        if not name:
            continue
        assets.append({
            "name": name,
            "size": int(a.get("size") or 0),
            "download_url": str(a.get("browser_download_url") or ""),
            "digest": str(a.get("digest") or ""),
        })
    tag = str(raw.get("tag_name") or raw.get("name") or "").strip()
    latest = tag.lstrip("vV")
    return {
        "tag": tag,
        "version": latest,
        "name": str(raw.get("name") or tag),
        "notes": str(raw.get("body") or "")[:8000],
        "published_at": str(raw.get("published_at") or ""),
        "release_url": str(raw.get("html_url") or RELEASES_URL),
        "prerelease": bool(raw.get("prerelease")),
        "draft": bool(raw.get("draft")),
        "assets": assets,
    }


def _fetch_release(force: bool = False) -> tuple[dict | None, str]:
    now = time.time()
    with _lock:
        if not force and _cache["release"] is not None and now - _cache["at"] < _CACHE_TTL:
            return _cache["release"], ""
    api_err = ""
    try:
        rel = _normalize_release(_json_get(API_LATEST))
        with _lock:
            _cache.update(at=now, release=rel, error="")
        return rel, ""
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            empty = {"tag": "", "version": "", "name": "暂无发布版本", "notes": "",
                     "published_at": "", "release_url": RELEASES_URL, "prerelease": False,
                     "draft": False, "assets": []}
            with _lock:
                _cache.update(at=now, release=empty, error="")
            return empty, ""
        detail = ""
        try:
            detail = str(json.loads(exc.read().decode("utf-8", errors="replace")).get("message") or "").strip()
        except Exception:
            detail = ""
        api_err = f"GitHub API HTTP {exc.code}{'：' + detail if detail else ''}"
    except Exception as exc:
        api_err = str(exc)

    # API 限流（403）或不可用时，回退到不需要 API 配额的 Releases Atom 源
    rel, atom_err = _fetch_atom()
    if rel is not None:
        with _lock:
            _cache.update(at=now, release=rel, error="")
        return rel, ""
    msg = f"检查更新失败：{api_err}" + (f"；{atom_err}" if atom_err else "")
    with _lock:
        _cache["error"] = msg
    return None, msg


def _mac_arch_bucket(arch: str) -> str:
    value = str(arch or "").lower()
    if value in ("arm64", "aarch64", "apple-silicon"):
        return "arm64"
    if value in ("x86_64", "x86-64", "amd64", "x64", "intel"):
        return "x86_64"
    return value


def _is_universal_mac_asset(asset: dict) -> bool:
    name = str(asset.get("name") or "").lower()
    return "macos" in name and not any(marker in name for marker in _MAC_ARCH_MARKERS)


def _pick_macos_asset(assets: list[dict], arch: str) -> dict | None:
    def find(*needles: str):
        for asset in assets:
            name = str(asset.get("name") or "").lower()
            if all(needle in name for needle in needles):
                return asset
        return None

    tokens = _ARCH_TOKENS.get(_mac_arch_bucket(arch), ())
    if tokens:
        for extension in (".dmg", ".zip"):
            for token in tokens:
                hit = find("macos", token, extension)
                if hit:
                    return hit
            for token in tokens:
                hit = find(token, extension)
                if hit:
                    return hit
    for extension in (".dmg", ".zip"):
        hit = next((asset for asset in assets
                    if _is_universal_mac_asset(asset)
                    and extension in str(asset.get("name") or "").lower()), None)
        if hit:
            return hit
    return None


def pick_asset(assets: list[dict]) -> dict | None:
    plat, arch = platform_info()

    def find(*needles: str):
        for a in assets:
            low = str(a.get("name") or "").lower()
            if all(x in low for x in needles):
                return a
        return None

    if plat == "macos":
        hit = _pick_macos_asset(assets, arch)
        if hit:
            return hit
        if any("macos" in str(asset.get("name") or "").lower()
               and any(marker in str(asset.get("name") or "").lower() for marker in _MAC_ARCH_MARKERS)
               for asset in assets):
            return None
        return find("macos", ".dmg") or find(".dmg") or find("macos", ".zip") or (assets[0] if assets else None)
    if plat == "windows":
        return find("windows", "setup", ".exe") or find("windows", ".exe") or find("windows", ".zip") or (assets[0] if assets else None)
    return assets[0] if assets else None


def _updates_dir() -> Path:
    d = Path(store.DATA_DIR) / "updates"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_name(name: str) -> str:
    base = os.path.basename(str(name or "").strip())
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return base[:160]


def _download_size_path(path: Path) -> Path:
    return path.with_name(path.name + ".size")


def _downloaded_info(asset_name: str, expected: int = 0) -> dict | None:
    safe = _safe_name(asset_name)
    if not safe:
        return None
    path = _updates_dir() / safe
    try:
        if not path.is_file():
            return None
        # Atom 回退源不提供大小，只认本工具成功下载后记录的大小。
        expected = expected or int(_download_size_path(path).read_text(encoding="ascii"))
        if expected > 0 and path.stat().st_size == expected:
            return {"name": asset_name, "size": expected, "downloaded": True}
    except (OSError, ValueError):
        pass
    return None


def check(force: bool = False) -> dict:
    rel, err = _fetch_release(force)
    plat, arch = platform_info()
    config = {"desktop_update": _desktop is not None, "auto_enabled": auto_enabled() if _desktop else False}
    if rel is None:
        return {"ok": False, "error": err or "检查更新失败", "current_version": CURRENT_VERSION,
                "platform": plat, "arch": arch, "release_url": RELEASES_URL, **config}
    rec = _desktop_asset(rel) if _desktop else pick_asset(rel.get("assets") or [])
    latest = rel.get("version") or ""
    return {
        "ok": True,
        "current_version": CURRENT_VERSION,
        "platform": plat,
        "arch": arch,
        "latest_version": latest or CURRENT_VERSION,
        "latest_tag": rel.get("tag") or "",
        "has_update": bool(latest) and is_newer(latest, CURRENT_VERSION) and not rel.get("prerelease") and not rel.get("draft"),
        **config,
        "release_name": rel.get("name") or "",
        "notes": rel.get("notes") or "",
        "published_at": rel.get("published_at") or "",
        "release_url": rel.get("release_url") or RELEASES_URL,
        "assets": [{"name": a["name"], "size": a["size"]} for a in rel.get("assets") or []],
        "recommended_asset": {"name": rec["name"], "size": rec["size"]} if rec else None,
        "downloaded": _downloaded_info(rec["name"], rec["size"]) if rec else None,
    }


def download_status() -> dict:
    with _lock:
        if (_state.get("status") == "done" and _state.get("asset")
                and not _downloaded_info(_state["asset"], int(_state.get("total") or 0))):
            _state.update(status="idle", received=0, total=0, asset="")
        st = dict(_state)
    received = int(st.get("received") or 0)
    total = int(st.get("total") or 0)
    if st.get("status") == "done":
        progress = 100.0
    elif total > 0:
        progress = round(min(100.0, received * 100.0 / total), 1)
    else:
        progress = 0.0
    st["progress"] = progress
    return {"ok": True, "state": st}


def start_download(asset_name: str | None = None, *, force: bool = False) -> dict:
    global _download_thread
    with _lock:
        if _state.get("status") in _ACTIVE_STATES:
            return {"ok": False, "error": "更新正在进行，请稍候"}
    rel, err = _fetch_release(False)
    if rel is None:
        return {"ok": False, "error": err or "检查更新失败，暂时无法下载"}
    assets = rel.get("assets") or []
    if not assets:
        return {"ok": False, "error": "最新 Release 暂无可下载的安装包"}
    asset = None
    if asset_name:
        asset = next((a for a in assets if a.get("name") == asset_name), None)
        if asset is None:
            return {"ok": False, "error": "指定的安装包不存在于最新 Release 中"}
    else:
        asset = pick_asset(assets)
    if not asset or not asset.get("download_url"):
        return {"ok": False, "error": "未找到适用于当前系统的安装包"}
    safe = _safe_name(asset["name"])
    dest = _updates_dir() / safe
    expected = int(asset.get("size") or 0)
    with _lock:
        if _state.get("status") in _ACTIVE_STATES:
            return {"ok": False, "error": "更新正在进行，请稍候"}
        downloaded = None if force else _downloaded_info(asset["name"], expected)
        if downloaded:
            size = downloaded["size"]
            _state.update(status="done", asset=asset["name"], received=size, total=size,
                          error="", finished_at=time.time())
            return {"ok": True, "already": True, "asset": {"name": asset["name"], "size": size}}
        _state.update(status="downloading", asset=asset["name"], received=0, total=expected,
                      error="", started_at=time.time(), finished_at=0.0)
        _download_thread = threading.Thread(target=_download_worker, args=(asset, dest),
                                            daemon=True, name="TokenDeckUpdateDownload")
        _download_thread.start()
    return {"ok": True, "started": True, "asset": {"name": asset["name"], "size": expected}}


def _retryable_download_error(exc: Exception) -> bool:
    """下载失败是否值得重试：网络类错误可重试，大小 / 校验和不符等确定性失败不重试。"""
    if isinstance(exc, ValueError):
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return isinstance(exc, (urllib.error.URLError, OSError, TimeoutError))


def _download_worker(asset: dict, dest: Path, *, required_digest: str = "") -> None:
    part = dest.with_name(dest.name + ".part")
    size_path = _download_size_path(dest)
    size_part = size_path.with_name(size_path.name + ".part")
    expected = int(asset.get("size") or 0)
    # 发布资源走 GitHub CDN，弱网下握手/读取超时并不罕见：网络类错误重试几次，
    # 大小或校验和不一致属于确定性失败，不重试。
    last_error: Exception | None = None
    for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
        received = 0
        total = expected
        digest = hashlib.sha256() if required_digest else None
        try:
            req = urllib.request.Request(asset["download_url"], headers={
                "User-Agent": _UA,
                "Accept": "application/octet-stream",
            })
            with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT, context=_ssl_ctx()) as r, open(part, "wb") as f:
                if required_digest:
                    _verify_release_origin(r.geturl())
                content_length = int(r.headers.get("Content-Length") or 0)
                if expected and content_length and expected != content_length:
                    raise ValueError("安装包大小与发布记录不一致")
                total = expected or content_length
                if not total and not r.chunked:
                    raise ValueError("服务器未提供可校验的安装包大小")
                with _lock:
                    _state["total"] = total
                while True:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if digest:
                        if received > _ARTIFACT_LIMIT or (total and received > total):
                            raise ValueError("更新包大小超出限制")
                        digest.update(chunk)
                    f.write(chunk)
                    with _lock:
                        _state["received"] = received
            if not received or (total and received != total):
                raise ValueError(f"安装包下载不完整（已收 {received} 字节，预期 {total} 字节）")
            if digest and digest.hexdigest() != required_digest:
                raise ValueError("安装包 SHA-256 校验失败")
            size_part.write_text(str(received), encoding="ascii")
            os.replace(part, dest)
            os.replace(size_part, size_path)
            with _lock:
                _state.update(status="checking" if required_digest else "done", received=received, total=received,
                              error="", finished_at=time.time())
            return
        except Exception as exc:
            last_error = exc
            for temp in (part, size_part):
                try:
                    temp.unlink()
                except OSError:
                    pass
            if not _retryable_download_error(exc) or attempt >= _DOWNLOAD_ATTEMPTS:
                break
            with _lock:
                _state.update(status="downloading", error=f"下载重试中（{attempt}/{_DOWNLOAD_ATTEMPTS}）")
            time.sleep(_DOWNLOAD_RETRY_DELAY * attempt)
    with _lock:
        _state.update(status="error", error=f"下载更新失败：{last_error}", finished_at=time.time())


def _public_release(rel: dict) -> bool:
    version, tag = rel.get("version", ""), rel.get("tag", "")
    return (bool(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version))
            and tag in (version, "v" + version) and is_newer(version, CURRENT_VERSION)
            and not rel.get("draft") and not rel.get("prerelease"))


def _desktop_asset(rel: dict) -> dict | None:
    if not _desktop or not _public_release(rel):
        return None
    version = rel["version"]
    if _desktop.kind == "macos":
        arch = _mac_arch_bucket(platform_info()[1])
        candidates = []
        if arch in _ARCH_TOKENS:
            candidates.append(f"TokenDeck-{version}-macOS-{arch}.zip")
        candidates.append(f"TokenDeck-{version}-macOS.zip")
    else:
        candidates = [f"TokenDeck-{version}-{_desktop.suffix}"]
    for candidate in candidates:
        asset = next((item for item in rel.get("assets", [])
                      if item.get("name") == candidate), None)
        if asset is not None:
            return asset
    return None


def _release_asset_url(rel: dict, name: str) -> str:
    return f"https://github.com/{GITHUB_REPO}/releases/download/{quote(rel['tag'], safe='')}/{quote(name, safe='')}"


def _verify_release_origin(url: str) -> None:
    source = urlsplit(url)
    hosts = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
             "github-releases.githubusercontent.com"}
    if source.scheme != "https" or source.hostname not in hosts or source.username or source.password:
        raise ValueError("更新下载来源不受信任")


def _checksum_manifest(rel: dict) -> dict[str, str]:
    request = urllib.request.Request(
        _release_asset_url(rel, "SHA256SUMS.txt"),
        headers={"User-Agent": _UA},
    )
    with urllib.request.urlopen(request, timeout=20, context=_ssl_ctx()) as response:
        _verify_release_origin(response.geturl())
        content = response.read(256 * 1024).decode("utf-8", errors="replace")
    checksums = {}
    for line in content.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        checksum, name = parts
        name = name.lstrip("*")
        if re.fullmatch(r"[0-9a-fA-F]{64}", checksum) and name:
            checksums[name] = checksum.lower()
    return checksums


def _asset_digest(rel: dict, asset: dict) -> str:
    # GitHub exposes the digest on newer release assets; publish the same
    # checksums separately so Atom fallback can stay on the verified path.
    value = asset.get("digest", "")
    if re.fullmatch(r"sha256:[0-9a-fA-F]{64}", value):
        return value[7:].lower()
    checksum = _checksum_manifest(rel).get(asset["name"])
    if checksum:
        return checksum
    raise ValueError("发布缺少对应安装包的 SHA-256 校验值")


def _sha256(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def _result_path() -> Path:
    return _updates_dir() / "install-result.json"


def _read_result() -> dict:
    try:
        result = json.loads(_result_path().read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_result(status: str, version: str, error: str = "") -> None:
    result = _result_path()
    temp = result.with_suffix(".tmp")
    temp.write_text(json.dumps({"status": status, "version": version, "error": error}, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, result)


def auto_enabled() -> bool:
    conn = store.connect()
    try:
        return store.meta_get(conn, _AUTO_KEY, "1") == "1"
    finally:
        conn.close()


def set_auto_enabled(enabled: bool) -> dict:
    if _desktop is None:
        return {"ok": False, "error": "当前运行方式不支持自动安装"}
    conn = store.connect()
    try:
        store.meta_set(conn, _AUTO_KEY, "1" if enabled else "0")
    finally:
        conn.close()
    return {"ok": True, "enabled": enabled}


def _apply_worker(desktop: desktop_update.Desktop, rel: dict, asset: dict, automatic: bool) -> None:
    version = rel["version"]
    installing = False
    try:
        if asset["size"] > _ARTIFACT_LIMIT:
            raise ValueError("更新包大小超出限制")
        digest = _asset_digest(rel, asset)
        dest = _updates_dir() / asset["name"]
        if (not _downloaded_info(asset["name"], asset["size"])
                or dest.stat().st_size > _ARTIFACT_LIMIT or _sha256(dest) != digest):
            with _lock:
                _state.update(status="downloading")
            _download_worker({**asset, "download_url": _release_asset_url(rel, asset["name"])}, dest,
                             required_digest=digest)
            with _lock:
                if _state["status"] == "error":
                    raise ValueError(_state["error"])
        if automatic and not auto_enabled():
            with _lock:
                _state.update(status="done")
            return
        with _lock:
            _state.update(status="installing", error="")
        _write_result("installing", version)
        installing = True
        desktop_update.launch(desktop, dest, version, _result_path())
    except Exception as exc:
        error = f"更新 v{version} 失败：{exc}"
        with _lock:
            _state.update(status="error", error=error, finished_at=time.time())
        if installing:
            try:
                _write_result("error", version, error)
            except OSError:
                pass


def start_install(*, automatic: bool = False, force_check: bool = False) -> dict:
    if not _desktop:
        return {"ok": False, "error": "请在已打包的桌面应用中使用自动安装"}
    if automatic and not auto_enabled():
        return {"ok": True, "started": False}
    rel, error = _fetch_release(force_check)
    if rel is None:
        return {"ok": False, "error": error or "检查更新失败"}
    if not _public_release(rel):
        return {"ok": True, "started": False}
    asset = _desktop_asset(rel)
    if asset is None:
        return {"ok": False, "error": "最新发布没有适用于本安装方式的更新包"}
    with _lock:
        if _state["status"] in _ACTIVE_STATES:
            return {"ok": True, "started": True}
        previous = _read_result()
        if automatic and previous.get("version") == rel["version"] and previous.get("status") == "error":
            return {"ok": True, "started": False}
        _state.update(status="checking", version=rel["version"], asset=asset["name"], received=0,
                      total=asset["size"], error="", started_at=time.time(), finished_at=0.0)
        threading.Thread(target=_apply_worker, args=(_desktop, rel, asset, automatic),
                         daemon=True, name="TokenDeckAutoUpdate").start()
    return {"ok": True, "started": True}


def configure_desktop(desktop: desktop_update.Desktop | None) -> None:
    global _desktop
    if not desktop or _desktop is not None:
        return
    _desktop = desktop
    previous = _read_result()
    version = previous.get("version") or ""
    if previous.get("status") == "installing" and is_newer(version):
        error = "上次更新未完成，可重新尝试"
        _write_result("error", version, error)
        previous.update(status="error", error=error)
    if previous.get("status") == "error" and is_newer(version):
        with _lock:
            _state.update(status="error", version=version, error=previous.get("error", ""))
    elif previous.get("status") == "installed" and version == CURRENT_VERSION:
        with _lock:
            _state.update(status="installed", version=version)
    if os.environ.get("TOKENDECK_NO_BACKGROUND") != "1":
        threading.Thread(target=_auto_loop, daemon=True, name="TokenDeckUpdateCheck").start()


def check_automatic() -> None:
    try:
        result = start_install(automatic=True)
        if not result["ok"]:
            print(f"[更新] {result['error']}", flush=True)
    except Exception as exc:
        print(f"[更新] 自动检查失败：{exc}", flush=True)


def _auto_loop() -> None:
    # Give the desktop time to load before an update can close its window.
    time.sleep(15)
    while True:
        check_automatic()
        time.sleep(_AUTO_INTERVAL)

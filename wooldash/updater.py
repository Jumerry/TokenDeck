"""应用更新：检查 GitHub Release、下载安装包并打开安装包。"""
from __future__ import annotations

import html
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from pathlib import Path

from . import sslctx, store
from .version import GITHUB_REPO, __version__ as CURRENT_VERSION

API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
_UA = f"TokenDeck/{CURRENT_VERSION}"
_CACHE_TTL = 600

_lock = threading.RLock()
_cache = {"at": 0.0, "release": None, "error": ""}
_state = {
    "status": "idle", "asset": "", "received": 0, "total": 0,
    "error": "", "started_at": 0.0, "finished_at": 0.0,
}
_download_thread: threading.Thread | None = None
_ssl_ctx = sslctx.default_context

# macOS 自 0.4.5 起按芯片拆分发布包（TokenDeck-<ver>-macOS-<arch>.dmg/.zip）；
# 旧版本发布的是不含架构标记的通用包（TokenDeck-<ver>-macOS.dmg/.zip）。
_ARCH_TOKENS = {
    "arm64": ("arm64", "aarch64"),
    "x86_64": ("x86_64", "amd64", "x64", "intel"),
}
_MAC_ARCH_MARKERS = ("arm64", "aarch64", "x86_64", "amd64", "x64", "intel")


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
    if token:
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
    for plat_name in ("macOS-arm64.dmg", "macOS-arm64.zip", "macOS-x86_64.dmg", "macOS-x86_64.zip",
                      "macOS.dmg", "macOS.zip", "Windows-Setup.exe", "Windows.zip"):
        name = f"TokenDeck-{version}-{plat_name}"
        assets.append({"name": name, "size": 0, "download_url": f"{base}/{name}"})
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
    a = str(arch or "").lower()
    if a in ("arm64", "aarch64", "apple-silicon"):
        return "arm64"
    if a in ("x86_64", "x86-64", "amd64", "x64", "intel"):
        return "x86_64"
    return a


def _is_universal_mac_asset(asset: dict) -> bool:
    low = str(asset.get("name") or "").lower()
    return "macos" in low and not any(m in low for m in _MAC_ARCH_MARKERS)


def _pick_macos_asset(assets: list[dict], arch: str) -> dict | None:
    def find(*needles: str):
        for a in assets:
            low = str(a.get("name") or "").lower()
            if all(x in low for x in needles):
                return a
        return None

    tokens = _ARCH_TOKENS.get(_mac_arch_bucket(arch), ())
    if tokens:
        for ext in (".dmg", ".zip"):
            for tok in tokens:
                hit = find("macos", tok, ext)
                if hit:
                    return hit
            for tok in tokens:
                hit = find(tok, ext)
                if hit:
                    return hit
    # 兼容旧版本通用包（文件名不含架构标记）
    for ext in (".dmg", ".zip"):
        hit = next((a for a in assets
                    if _is_universal_mac_asset(a) and ext in str(a.get("name") or "").lower()), None)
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
        # 发布资产已明确标注架构但都不匹配当前设备时，不推荐错误架构的安装包
        if any("macos" in str(a.get("name") or "").lower()
               and any(m in str(a.get("name") or "").lower() for m in _MAC_ARCH_MARKERS)
               for a in assets):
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
    if rel is None:
        return {"ok": False, "error": err or "检查更新失败", "current_version": CURRENT_VERSION,
                "platform": plat, "arch": arch, "release_url": RELEASES_URL}
    rec = pick_asset(rel.get("assets") or [])
    latest = rel.get("version") or ""
    return {
        "ok": True,
        "current_version": CURRENT_VERSION,
        "platform": plat,
        "arch": arch,
        "latest_version": latest or CURRENT_VERSION,
        "latest_tag": rel.get("tag") or "",
        "has_update": bool(latest) and is_newer(latest, CURRENT_VERSION),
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
        if _state.get("status") == "downloading":
            return {"ok": False, "error": "更新包正在下载中，请稍候"}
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
        if _state.get("status") == "downloading":
            return {"ok": False, "error": "更新包正在下载中，请稍候"}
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


def _download_worker(asset: dict, dest: Path) -> None:
    part = dest.with_name(dest.name + ".part")
    size_path = _download_size_path(dest)
    size_part = size_path.with_name(size_path.name + ".part")
    received = 0
    expected = int(asset.get("size") or 0)
    try:
        req = urllib.request.Request(asset["download_url"], headers={
            "User-Agent": _UA,
            "Accept": "application/octet-stream",
        })
        with urllib.request.urlopen(req, timeout=30, context=_ssl_ctx()) as r, open(part, "wb") as f:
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
                f.write(chunk)
                received += len(chunk)
                with _lock:
                    _state["received"] = received
        if not received or (total and received != total):
            raise ValueError(f"安装包下载不完整（已收 {received} 字节，预期 {total} 字节）")
        size_part.write_text(str(received), encoding="ascii")
        os.replace(part, dest)
        os.replace(size_part, size_path)
        with _lock:
            _state.update(status="done", received=received, total=received,
                          error="", finished_at=time.time())
    except Exception as exc:
        for temp in (part, size_part):
            try:
                temp.unlink()
            except OSError:
                pass
        with _lock:
            _state.update(status="error", error=f"下载更新失败：{exc}", finished_at=time.time())


def install_downloaded(asset_name: str | None = None) -> dict:
    with _lock:
        st = dict(_state)
        release = _cache["release"]
    asset_name = asset_name or st.get("asset")
    if not asset_name:
        release, _ = _fetch_release(False)
        rec = pick_asset((release or {}).get("assets") or [])
        asset_name = (rec or {}).get("name")
    if not asset_name:
        return {"ok": False, "error": "尚未下载更新包"}
    if st.get("status") == "downloading" and st.get("asset") == asset_name:
        return {"ok": False, "error": "更新包正在下载中，请稍候"}
    asset = next((a for a in (release or {}).get("assets", []) if a["name"] == asset_name), {})
    if not _downloaded_info(asset_name, int(asset.get("size") or 0)):
        return {"ok": False, "error": "更新包尚未下载完成或大小不符，请重新下载"}
    name = _safe_name(asset_name)
    path = _updates_dir() / name
    low = name.lower()
    try:
        if os.name == "nt":
            if low.endswith(".zip"):
                subprocess.Popen(["explorer", f"/select,{path}"])
                return {"ok": True, "message": "已在资源管理器中显示更新压缩包，解压后覆盖安装即可"}
            os.startfile(str(path))  # type: ignore[attr-defined]
            return {"ok": True, "message": "已打开安装包，请按安装向导完成更新"}
        if sys.platform == "darwin":
            if low.endswith(".dmg"):
                subprocess.Popen(["open", str(path)])
                return {"ok": True, "message": "已打开 DMG 安装包，请将 TokenDeck 拖入 Applications 完成更新"}
            if low.endswith(".zip"):
                subprocess.Popen(["open", "-R", str(path)])
                return {"ok": True, "message": "已下载更新压缩包并在访达中显示，解压后覆盖旧版本即可"}
            subprocess.Popen(["open", "-R", str(path)])
            return {"ok": True, "message": "已在访达中显示下载的更新包"}
        rel, _ = _fetch_release(False)
        webbrowser.open((rel or {}).get("release_url") or RELEASES_URL)
        return {"ok": True, "message": "已打开最新版本发布页"}
    except Exception as exc:
        return {"ok": False, "error": f"打开更新包失败：{exc}"}

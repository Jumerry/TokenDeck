"""跨平台 SSL 信任库上下文（修复 PyInstaller 打包版默认 CA 路径失效问题）。

PyInstaller 打包的内置 Python 可能把 OpenSSL 编译期默认 CA 路径指向构建机的
Python 框架目录（例如 macOS 上 `/Library/Frameworks/Python.framework/Versions/3.11/etc/openssl/cert.pem`）。
目标机器未安装该 Python 框架时，`ssl.create_default_context()` 会返回一个没有任何 CA 证书的
上下文，所有 HTTPS 请求都会报：

    [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed:
    self-signed certificate in certificate chain

这里在默认上下文缺少有效 CA 时，依次回退到用户指定的 `SSL_CERT_FILE`、内置
`cacert.pem`（若存在）、各系统常见 CA 证书包路径以及 Windows 系统证书库；始终保留
证书与主机名校验，不会回退到不校验证书的不安全上下文。
"""
from __future__ import annotations

import os
import shutil
import ssl
import subprocess
import sys
import threading

SYSTEM_CA_CANDIDATES = (
    "/etc/ssl/cert.pem",                                  # macOS / Alpine
    "/private/etc/ssl/cert.pem",                          # macOS 原始路径
    "/etc/ssl/certs/ca-certificates.crt",                 # Debian / Ubuntu / Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",                   # RHEL / CentOS / Fedora
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",  # Fedora
    "/etc/ssl/ca-bundle.pem",                             # openSUSE
    "/usr/local/etc/openssl@3/cert.pem",                  # Homebrew（Intel）
    "/usr/local/etc/openssl/cert.pem",
    "/opt/homebrew/etc/openssl@3/cert.pem",               # Homebrew（Apple Silicon）
    "/opt/homebrew/etc/openssl/cert.pem",
)
BUNDLED_CA_NAMES = ("cacert.pem",)
# macOS 系统钥匙串里可能包含用户/企业安装的根证书（代理、抓包工具、内网 CA 等），
# 这些不在 /etc/ssl/cert.pem 中；x86_64 OpenSSL 构建不会自动读取，需要显式补充。
MACOS_SYSTEM_KEYCHAINS = ("/Library/Keychains/System.keychain",)

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_CTX: ssl.SSLContext | None = None


def _bundled_ca_paths() -> list[str]:
    roots: list[str] = []
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass and isinstance(meipass, str):
        roots.append(meipass)
    exe_dir = ""
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        roots.extend([exe_dir, os.path.join(exe_dir, "_internal")])
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    roots.extend([root, os.path.join(root, "assets")])
    out: list[str] = []
    seen: set[str] = set()
    for base in roots:
        if not base:
            continue
        for name in BUNDLED_CA_NAMES:
            path = os.path.join(base, name)
            if path not in seen and os.path.isfile(path):
                seen.add(path)
                out.append(path)
    return out


def ca_bundle_candidates() -> list[str]:
    """按优先级返回可用的 CA 证书包路径（不保证存在）。"""
    out: list[str] = []
    env_file = os.environ.get("SSL_CERT_FILE")
    if env_file:
        out.append(os.path.expanduser(env_file))
    out.extend(_bundled_ca_paths())
    out.extend(SYSTEM_CA_CANDIDATES)
    return out


def _has_ca(ctx: ssl.SSLContext) -> bool:
    try:
        return int(ctx.cert_store_stats().get("x509_ca", 0)) > 0
    except Exception:
        return False


def _new_client_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    if hasattr(ssl, "TLSVersion") and hasattr(ctx, "minimum_version"):
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except Exception:
            pass
    return ctx


def _load_macos_keychain(ctx: ssl.SSLContext) -> bool:
    """macOS 兜底：补充系统钥匙串中的信任根证书（不修改校验模式，不读取登录钥匙串）。"""
    if sys.platform != "darwin":
        return False
    security = shutil.which("security")
    if not security:
        return False
    loaded = False
    for keychain in MACOS_SYSTEM_KEYCHAINS:
        try:
            if not os.path.isfile(keychain):
                continue
            res = subprocess.run(
                [security, "find-certificate", "-a", "-p", keychain],
                capture_output=True, text=True, timeout=5,
            )
        except Exception:
            continue
        pem = (res.stdout or "").strip()
        if res.returncode == 0 and "BEGIN CERTIFICATE" in pem:
            try:
                ctx.load_verify_locations(cadata=pem)
                loaded = True
            except Exception:
                pass
    return loaded


def _load_windows_store(ctx: ssl.SSLContext) -> bool:
    """Windows 兜底：把系统 ROOT/CA 证书库导入当前 SSLContext。"""
    if os.name != "nt":
        return False
    try:
        for store in ("ROOT", "CA"):
            for cert, encoding, _trust in ssl.enum_certificates(store):
                if encoding == "x509_asn":
                    try:
                        ctx.load_verify_locations(cadata=cert)
                    except Exception:
                        pass
    except Exception:
        pass
    return _has_ca(ctx)


def create_default_context(purpose=ssl.Purpose.SERVER_AUTH, *, cafile=None, capath=None, cadata=None) -> ssl.SSLContext:
    """创建开启证书 / 主机名校验的 SSLContext，并在默认信任库为空时自动回退系统 CA。"""
    if cafile or capath or cadata:
        return ssl.create_default_context(purpose, cafile=cafile, capath=capath, cadata=cadata)
    ctx = None
    try:
        ctx = ssl.create_default_context(purpose)
    except Exception:
        ctx = None
    if ctx is not None and _has_ca(ctx):
        _load_macos_keychain(ctx)
        return ctx
    if ctx is None:
        ctx = _new_client_context()
    for path in ca_bundle_candidates():
        try:
            if not path or not os.path.isfile(path):
                continue
            ctx.load_verify_locations(cafile=path)
            if _has_ca(ctx):
                _load_macos_keychain(ctx)
                return ctx
        except Exception:
            continue
    if _load_windows_store(ctx):
        return ctx
    _load_macos_keychain(ctx)
    return ctx


def default_context() -> ssl.SSLContext:
    """进程内共享的默认 SSL 上下文（懒加载并缓存）。"""
    global _DEFAULT_CTX
    if _DEFAULT_CTX is None:
        with _DEFAULT_LOCK:
            if _DEFAULT_CTX is None:
                _DEFAULT_CTX = create_default_context()
    return _DEFAULT_CTX

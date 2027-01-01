"""TRAE 国内版适配器：多账号 OAuth 登录 + 每日签到。

接口细节参考 cockpit-tools（jlcodes99/cockpit-tools，src-tauri trae_oauth.rs /
trae_account_token_injection.rs）的实现，协议保持一致。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import random
import os
import platform
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler

from . import sslctx
from .local_http import LoopbackHTTPServer

PLATFORM = "trae_cn"
PLATFORMS = ("trae_cn", "trae_solo_cn", "trae", "trae_solo")
CLIENT_ID = "ono9krqynydwx5"
SOLO_CLIENT_ID = "en1oxy7wnw8j9n"
APP_VERSION = "3.5.66"
PLUGIN_VERSION = "local"
AUTH_FROM = "trae"
LOGIN_HOST_FALLBACK = "https://www.trae.cn"
UA = "Trae/1.0.0 antigravity-cockpit-tools"

GUIDANCE_PATH = "/cloudide/api/v3/trae/GetLoginGuidance"
CHECK_LOGIN_PATH = "/cloudide/api/v3/trae/CheckLogin"
GUIDANCE_URL = "https://api.trae.cn" + GUIDANCE_PATH
AUTH_CODE_EXCHANGE = "/trae/api/v3/oauth/ExchangeToken"
REFRESH_EXCHANGE = "/cloudide/api/v3/trae/oauth/ExchangeToken"
USER_INFO_PATH = "/cloudide/api/v3/trae/GetUserInfo"
CHECKIN_STATUS = "https://api.trae.cn/trae/api/v2/ug/checkin_credits/status"
CHECKIN_CLAIM = "https://api.trae.cn/trae/api/v2/ug/checkin_credits/claim"

API_ORIGINS_CN = ["https://api.trae.cn", "https://api.trae.com.cn", "https://www.trae.cn"]
API_ORIGINS_INTL = [
    "https://grow-normal.trae.ai",
    "https://growsg-normal.trae.ai",
    "https://grow-normal.traeapi.us",
]
AUTH_ORIGINS_INTL = [
    "https://api.trae.ai",
    "https://www.trae.ai",
    "https://api.marscode.com",
    "https://www.marscode.com",
]
OFFICIAL_ORIGINS = {
    *API_ORIGINS_CN,
    *API_ORIGINS_INTL,
    *AUTH_ORIGINS_INTL,
}
OFFICIAL_ACCOUNT_API_ORIGINS = {
    "https://api.trae.cn",
    "https://api.trae.com.cn",
    "https://grow-normal.trae.ai",
    "https://growsg-normal.trae.ai",
    "https://grow-normal.traeapi.us",
}

PLATFORM_INFO = {
    "trae_cn": {
        "label": "TRAE 国内版", "short": "TRAE", "color": "#2f6bf0", "icon": "trae_cn",
        "cn": True, "solo": False, "auth_from": "trae",
        "support": "Trae CN", "app_names": ["Trae CN.app", "Trae CN.exe"],
        "exe_names": ["Trae CN.exe", "Trae.exe", "Electron.exe"],
        "client_id": CLIENT_ID, "auth_domain": "www.trae.cn",
        "storage_env": "TRAE_CN_STATE_JSON",
    },
    "trae_solo_cn": {
        "label": "TRAE SOLO 国内版", "short": "TRAE SOLO", "color": "#2f6bf0", "icon": "trae_cn",
        "cn": True, "solo": True, "auth_from": "solo",
        "support": "TRAE SOLO CN", "app_names": ["TRAE SOLO CN.app", "Trae Solo CN.app"],
        "exe_names": ["TRAE SOLO CN.exe", "Trae.exe", "Electron.exe"],
        "client_id": SOLO_CLIENT_ID, "auth_domain": "www.trae.cn",
        "storage_env": "TRAE_SOLO_CN_STATE_JSON",
    },
    "trae": {
        "label": "TRAE", "short": "TRAE", "color": "#2f6bf0", "icon": "trae",
        "cn": False, "solo": False, "auth_from": "trae",
        "support": "Trae", "app_names": ["Trae.app", "Trae.exe"],
        "exe_names": ["Trae.exe"],
        "client_id": CLIENT_ID, "auth_domain": "www.trae.ai",
        "storage_env": "TRAE_STATE_JSON",
    },
    "trae_solo": {
        "label": "TRAE SOLO", "short": "TRAE SOLO", "color": "#2f6bf0", "icon": "trae",
        "cn": False, "solo": True, "auth_from": "solo",
        "support": "TRAE SOLO", "app_names": ["TRAE SOLO.app", "TRAE SOLO.exe"],
        "exe_names": ["TRAE SOLO.exe", "Trae.exe", "Electron.exe"],
        "client_id": SOLO_CLIENT_ID, "auth_domain": "www.trae.ai",
        "storage_env": "TRAE_SOLO_STATE_JSON",
    },
}
CHECKIN_PLATFORMS = ("trae_cn", "trae_solo_cn")
CN_PLATFORMS = ("trae_cn", "trae_solo_cn")

LOGIN_TTL = 600
_OAUTH_POLL_INTERVAL_MS = 250
_PRODUCT_CACHE: dict[str, tuple[float, dict]] = {}
_PRODUCT_TTL = 60.0

_sessions: dict[str, dict] = {}
_lock = threading.Lock()
_token_locks_guard = threading.Lock()
_token_locks: dict[str, threading.RLock] = {}
_metadata_locks: dict[str, threading.RLock] = {}


def platform_of(value=None) -> str:
    """把平台 ID 或账号对象归一为 TRAE 平台 ID（未知值回退到 trae_cn）。"""
    if isinstance(value, dict):
        value = value.get("platform") or PLATFORM
    raw = str(value or PLATFORM).strip().lower().replace("-", "_")
    return raw if raw in PLATFORM_INFO else PLATFORM


def platform_info(value=None) -> dict:
    return PLATFORM_INFO[platform_of(value)]


def is_cn_platform(value=None) -> bool:
    return bool(platform_info(value).get("cn"))


def is_checkin_platform(value=None) -> bool:
    return platform_of(value) in CHECKIN_PLATFORMS


def _account_token_lock(account_id: str) -> threading.RLock:
    key = str(account_id or "")
    with _token_locks_guard:
        lk = _token_locks.get(key)
        if lk is None:
            lk = threading.RLock()
            _token_locks[key] = lk
        return lk


def _account_metadata_lock(account_id: str) -> threading.RLock:
    key = str(account_id or "")
    with _token_locks_guard:
        lk = _metadata_locks.get(key)
        if lk is None:
            lk = threading.RLock()
            _metadata_locks[key] = lk
        return lk


def _jwt_exp(token: str) -> int:
    try:
        part = str(token or "").split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part.encode()))
        return int(payload.get("exp") or 0)
    except Exception:
        return 0


_ssl_ctx = sslctx.default_context


def _http_json(url: str, body: dict, headers: dict | None = None, timeout: int = 20,
               proxy: str = ""):
    data = json.dumps(body).encode()
    hdrs = {"Accept": "application/json", "Content-Type": "application/json",
            "User-Agent": UA, "Accept-Encoding": "identity"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
                urllib.request.HTTPSHandler(context=_ssl_ctx()),
            )
            response = opener.open(req, timeout=timeout)
        else:
            response = urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx())
        with response as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return status, {"_raw": raw[:500]}
    return status, data if isinstance(data, dict) else {"_raw": raw[:500]}


def _pick(obj, paths: list[list[str]]):
    for path in paths:
        cur = obj
        ok = True
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                ok = False
                break
        if ok and isinstance(cur, (str, int, float)) and str(cur) != "":
            return cur
    return None


def _routing_extra(account_or_extra) -> dict:
    if isinstance(account_or_extra, dict) and "extra" in account_or_extra:
        return _account_extra(account_or_extra)
    return account_or_extra if isinstance(account_or_extra, dict) else {}


def _origin_from_host(value: str) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return ""
    origin = f"https://{(parsed.hostname or '').lower()}"
    return origin if origin in OFFICIAL_ORIGINS else ""


def _to_store_region(value) -> str:
    normalized = str(value or "").strip().lower().replace("_", "-")
    return {
        "cn": "CN", "china-north": "CN",
        "sg": "SG", "singapore-central": "SG",
        "us": "US", "us-east": "US", "us-east-1": "US",
        "usttp": "USTTP",
    }.get(normalized, "")


def _routing_roots(extra: dict) -> list[dict]:
    roots: list[dict] = []
    for key in ("trae_auth_raw", "trae_profile_raw", "trae_server_raw",
                "trae_entitlement_raw", "trae_usage_raw"):
        value = extra.get(key)
        if isinstance(value, dict):
            roots.append(value)
            result = value.get("Result")
            if isinstance(result, dict):
                roots.append(result)
            data = value.get("data")
            if isinstance(data, dict):
                roots.append(data)
    return roots


def _route_pick(roots: list[dict], *paths: tuple[str, ...]) -> str:
    for path in paths:
        for root in roots:
            value = _pick(root, [list(path)])
            if value not in (None, ""):
                return str(value).strip()
    return ""


def _account_origin_for_region(platform_id: str, store_region: str = "",
                               ai_region: str = "", login_region: str = "") -> str:
    if is_cn_platform(platform_id):
        return "https://api.trae.cn"
    region = (_to_store_region(store_region) or _to_store_region(ai_region)
              or _to_store_region(login_region) or "CN")
    if region in ("SG", "US"):
        return "https://growsg-normal.trae.ai"
    if region == "USTTP":
        return "https://grow-normal.traeapi.us"
    return "https://grow-normal.trae.ai"


def _account_routing(acc: dict) -> dict:
    extra = _account_extra(acc)
    platform_id = platform_of(acc)
    info = platform_info(platform_id)
    roots = _routing_roots(extra)
    raw_region = _route_pick(
        roots,
        ("loginRegion",), ("callbackQuery", "userRegion"), ("userRegion", "region"),
        ("userRegion", "_aiRegion"), ("storeRegion",), ("AIRegion",),
    )
    login_region = _to_store_region(raw_region).lower()
    if not login_region:
        login_region = str(extra.get("login_region") or
                           ("cn" if info.get("cn") else "sg")).strip().lower()
    store_region = _to_store_region(_route_pick(
        roots,
        ("storeRegion",), ("account", "storeRegion"), ("userRegion", "region"),
        ("callbackQuery", "userRegion"), ("AIRegion",),
    )) or str(extra.get("store_region") or "").strip().upper()
    ai_region = _to_store_region(_route_pick(
        roots,
        ("AIRegion",), ("userRegion", "_aiRegion"), ("userRegion", "region"),
        ("callbackQuery", "userRegion"), ("loginRegion",),
    )) or store_region
    explicit_host = _route_pick(
        roots,
        ("loginHost",), ("host",), ("account", "host"), ("callbackQuery", "host"),
        ("data", "host"), ("Result", "Host"), ("Result", "AIPayHost"),
        ("Result", "AIHost"), ("result", "loginHost"), ("data", "loginHost"),
        ("exchangeResponse", "Result", "loginHost"),
    ) or str(extra.get("login_host") or extra.get("api_host") or "")
    login_host = _origin_from_host(explicit_host)
    if login_host not in OFFICIAL_ACCOUNT_API_ORIGINS:
        login_host = ""
    if not login_host:
        login_host = _account_origin_for_region(
            platform_id, store_region, ai_region, login_region)
    client_id = _route_pick(
        roots,
        ("authClientId",), ("clientId",), ("ClientID",),
        ("exchangeResponse", "ClientID"), ("exchangeResponse", "Result", "ClientID"),
    ) or str(extra.get("client_id") or "")
    return {
        "platform": platform_id,
        "login_region": login_region or ("cn" if info.get("cn") else "sg"),
        "store_region": store_region,
        "ai_region": ai_region,
        "client_id": client_id or info["client_id"],
        "login_host": login_host,
    }


def _routing_origins(acc: dict, *, auth: bool = False) -> list[str]:
    context = _account_routing(acc)
    bases = list(API_ORIGINS_CN) if is_cn_platform(acc) else list(
        AUTH_ORIGINS_INTL if auth else API_ORIGINS_INTL
    )
    if not is_cn_platform(acc) and not auth:
        bases.insert(0, context["login_host"])
    explicit = context.get("login_host")
    if explicit and (auth or is_cn_platform(acc) or explicit in OFFICIAL_ACCOUNT_API_ORIGINS):
        bases.insert(0, explicit)
    out: list[str] = []
    for base in bases:
        base = str(base or "").rstrip("/")
        if base and base not in out:
            out.append(base)
    return out


def _account_proxy(acc: dict) -> str:
    extra = _account_extra(acc)
    return str(extra.get("proxy") or extra.get("proxy_url") or "").strip()


def _account_cookie(acc: dict) -> str:
    extra = _account_extra(acc)
    raw = extra.get("trae_auth_raw") if isinstance(extra.get("trae_auth_raw"), dict) else {}
    headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
    for value in (raw.get("cookie"), raw.get("Cookie"), raw.get("cookies"),
                  headers.get("cookie"), headers.get("Cookie"),
                  extra.get("cookie"), extra.get("Cookie")):
        if isinstance(value, str) and value.strip():
            return value.strip().removeprefix("Cookie:").strip()
        if isinstance(value, dict) and value:
            return "; ".join(f"{key}={val}" for key, val in value.items() if str(val) != "")
    return ""


def _merge_auth_raw(acc: dict, response: dict) -> dict:
    extra = dict(_account_extra(acc))
    raw = extra.get("trae_auth_raw") if isinstance(extra.get("trae_auth_raw"), dict) else {}
    merged = copy.deepcopy(raw)
    merged.update({
        "token": str(acc.get("access_token") or merged.get("token") or ""),
        "accessToken": str(acc.get("access_token") or merged.get("accessToken") or ""),
        "refreshToken": str(acc.get("refresh_token") or merged.get("refreshToken") or ""),
        "userId": str(acc.get("uid") or merged.get("userId") or ""),
        "exchangeResponse": copy.deepcopy(response),
    })
    context = _account_routing({**acc, "extra": extra})
    if context.get("login_host"):
        merged["host"] = context["login_host"]
        merged["loginHost"] = context["login_host"]
    if context.get("login_region"):
        merged["loginRegion"] = context["login_region"]
    if context.get("store_region"):
        merged["storeRegion"] = context["store_region"]
    if context.get("ai_region"):
        merged["AIRegion"] = context["ai_region"]
        if isinstance(merged.get("userRegion"), dict):
            merged["userRegion"]["_aiRegion"] = context["ai_region"]
    if context.get("client_id"):
        merged["authClientId"] = context["client_id"]
    return merged


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _device_keypair() -> tuple[str, str]:
    """生成 P-256 设备密钥对（PKCS8 私钥 PEM + SPKI 公钥 PEM）。

    用系统 openssl，避免依赖第三方 Python 包。
    """
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        priv = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()
        pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        return priv, pub
    except Exception:
        pass
    try:
        from . import local_crypto
        return local_crypto.generate_p256_keypair_pem()
    except Exception:
        pass
    priv = subprocess.check_output(
        ["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256"],
        text=True, timeout=10)
    pub = subprocess.check_output(["openssl", "pkey", "-pubout"], input=priv, text=True, timeout=10)
    return priv, pub


def _mac_info() -> tuple[str, str, str, str]:
    """返回 (设备类型 mac/win/linux, 品牌, 系统版本, 设备型号)。"""
    if os.name == "nt":
        osver = f"Windows {platform.release() or platform.version()}".strip()
        model = platform.machine() or "PC"
        return "win", "Microsoft", osver, model
    if platform.system() == "Linux":
        try:
            osver = platform.platform() or "Linux"
        except Exception:
            osver = "Linux"
        return "linux", "Linux", osver, platform.machine() or "PC"
    try:
        ver = subprocess.check_output(["sw_vers", "-productVersion"], text=True, timeout=5).strip()
        osver = f"macOS {ver}"
    except Exception:
        osver = f"macOS {platform.mac_ver()[0] or ''}".strip()
    try:
        model = subprocess.check_output(["sysctl", "-n", "hw.model"], text=True, timeout=5).strip()
    except Exception:
        model = "Mac"
    return "mac", "Apple", osver or "macOS", model


def _recent_log_files(platform_id: str) -> list[str]:
    storage_dir = local_storage_dir(platform_id)
    roots = [
        os.path.join(os.path.dirname(os.path.dirname(storage_dir)), "logs"),
        os.path.join(storage_dir, "logs"),
    ]
    root = next((path for path in roots if os.path.isdir(path)), roots[0])
    try:
        dirs = sorted(
            [os.path.join(root, name) for name in os.listdir(root)
             if os.path.isdir(os.path.join(root, name))],
            reverse=True,
        )[:10]
    except OSError:
        return []
    out: list[str] = []
    for directory in dirs:
        for rel in (
            "sharedprocess.log", "main.log", "window1/renderer.log",
            "window1/exthost/trae.ai-code-completion/Trae AI Code Client.log",
            "window1/exthost/trae.ai-code-completion/Trae AI Code Completion.log",
            "window1/exthost/trae.ai-code-completion/completion.log",
        ):
            path = os.path.join(directory, *rel.split("/"))
            if os.path.isfile(path):
                out.append(path)
    return out


def _read_storage_root(platform_id: str) -> dict:
    path = local_storage_paths(platform_id)[0] if local_storage_paths(platform_id) else ""
    if not path or not os.path.isfile(path):
        return {}
    return _read_json_file(path)


def _valid_device_id_for(platform_id: str, value) -> str:
    text = str(value or "").strip()
    want = 15 if is_cn_platform(platform_id) else 19
    if text.isdigit() and len(text) == want and not text.startswith("0"):
        return text
    return ""


def _valid_machine_id_for(platform_id: str, value) -> str:
    text = str(value or "").strip().lower()
    want = 64 if is_cn_platform(platform_id) else 32
    if len(text) == want and all(ch in "0123456789abcdef" for ch in text):
        return text
    return ""


def _find_storage_field(obj, keys: tuple[str, ...], depth: int = 0):
    if depth > 4:
        return None
    if isinstance(obj, dict):
        for key in keys:
            value = obj.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()
        for value in obj.values():
            if isinstance(value, (dict, list)):
                found = _find_storage_field(value, keys, depth + 1)
                if found:
                    return found
    elif isinstance(obj, list):
        for value in obj[:40]:
            if isinstance(value, (dict, list)):
                found = _find_storage_field(value, keys, depth + 1)
                if found:
                    return found
    return None


def _device_from_storage(platform_id: str) -> str:
    root = _read_storage_root(platform_id)
    if not root:
        return ""
    value = _find_storage_field(root, (
        "device_id", "deviceId", "x_device_id", "X-Device-Id",
        "iCubeDeviceId", "iCubeDeviceID", "icube_device_id"))
    return _valid_device_id_for(platform_id, value)


def _machine_from_storage(platform_id: str) -> str:
    root = _read_storage_root(platform_id)
    if not root:
        return ""
    value = _find_storage_field(root, (
        "telemetry.machineId", "machineId", "machine_id", "x_machine_id", "X-Machine-Id"))
    return _valid_machine_id_for(platform_id, value)


def _device_from_logs(platform_id: str) -> tuple[str, str]:
    """从最近客户端日志中提取官方会话使用的设备 ID 与型号。"""
    patterns_id = (
        r"resolve device_id:\s*([0-9]{8,24})",
        r'"device_id"\s*:\s*"([0-9]{8,24})"',
        r'device_id[:=]\s*"?([0-9]{8,24})',
        r'"X-Device-Id"\s*:\s*"([0-9]{8,24})"',
    )
    patterns_brand = (
        r'"device_model"\s*:\s*"([^"]+)"',
        r'"X-Device-Brand"\s*:\s*"([^"]+)"',
        r'device_brand:\s*([A-Za-z0-9,%._+-]+)',
    )
    found_id = ""
    found_brand = ""
    for path in _recent_log_files(platform_id)[:12]:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read(2 * 1024 * 1024)
        except OSError:
            continue
        if not found_id:
            for pattern in patterns_id:
                matches = re.findall(pattern, text)
                if matches:
                    found_id = str(matches[-1])
                    break
        if not found_brand:
            for pattern in patterns_brand:
                matches = re.findall(pattern, text)
                if matches:
                    found_brand = urllib.parse.unquote(str(matches[-1])).strip()
                    break
        if found_id and found_brand:
            break
    return found_id, found_brand


def _read_json_file(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _product_candidates(base_path: str) -> list[str]:
    if not base_path:
        return []
    raw = os.path.abspath(os.path.expanduser(str(base_path)))
    app_idx = raw.find(".app")
    if app_idx >= 0:
        root = raw[:app_idx + 4]
    elif os.path.isdir(raw):
        root = raw
    else:
        root = os.path.dirname(raw) or raw
    roots = [root]
    parent = os.path.dirname(root)
    if parent and parent not in roots:
        roots.append(parent)
    out: list[str] = []
    for base in roots:
        for rel in (
            os.path.join("Contents", "Resources", "app", "product.json"),
            os.path.join("Contents", "Resources", "app", "package.json"),
            os.path.join("resources", "app", "product.json"),
            os.path.join("resources", "app", "package.json"),
            "product.json",
            "package.json",
        ):
            p = os.path.join(base, rel)
            if p not in out:
                out.append(p)
    return out


def _client_id_from_product(obj: dict, solo: bool) -> str:
    icube = obj.get("iCubeApp") if isinstance(obj.get("iCubeApp"), dict) else {}
    auth_cfg = icube.get("authConfig") if isinstance(icube.get("authConfig"), dict) else {}
    group = auth_cfg.get("SOLO" if solo else "TRAE")
    if not isinstance(group, dict):
        return ""
    entries = group.get("entries")
    quality = str(obj.get("quality") or "").strip().lower()
    if isinstance(entries, dict):
        candidates = []
        if quality:
            candidates.append(entries.get(quality))
        candidates.append(entries.get("stable"))
        candidates.extend(entries.values())
        for value in candidates:
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()
    return ""


def client_info(value=None) -> dict:
    """探测本机安装的 TRAE 客户端 product.json 中的 clientId / 版本信息。"""
    plat = platform_of(value)
    info = platform_info(plat)
    fallback = {
        "platform": plat,
        "client_id": info["client_id"],
        "app_version": APP_VERSION,
        "plugin_version": PLUGIN_VERSION,
        "app_type": "stable",
    }
    app_path = ""
    try:
        from . import apps
        app_path = apps.detect_app(plat) or ""
    except Exception:
        app_path = ""
    if not app_path:
        return fallback
    now = time.time()
    hit = _PRODUCT_CACHE.get(app_path)
    if hit and now - hit[0] < _PRODUCT_TTL:
        cached = hit[1]
        return {**fallback, **cached}
    found: dict = {}
    for path in _product_candidates(app_path):
        if not os.path.isfile(path):
            continue
        obj = _read_json_file(path)
        if not obj:
            continue
        cid = _client_id_from_product(obj, bool(info.get("solo")))
        if cid:
            found["client_id"] = cid
        version = str(
            obj.get("appVersion") or obj.get("productVersion") or obj.get("version") or ""
        ).strip()
        if version:
            found["app_version"] = version
        plugin = str(
            obj.get("tronBuildVersion") or obj.get("buildVersion")
            or obj.get("productVersion") or obj.get("version") or ""
        ).strip()
        if plugin:
            found["plugin_version"] = plugin
        app_type = str(obj.get("quality") or obj.get("appType") or "").strip().lower()
        if app_type:
            found["app_type"] = app_type
        if found:
            break
    _PRODUCT_CACHE[app_path] = (now, found)
    return {**fallback, **found}


def _generate_device_id(cn: bool) -> str:
    if cn:
        return str(random.randint(1, 9)) + "".join(str(random.randint(0, 9)) for _ in range(14))
    return str(random.randint(1, 9)) + "".join(str(random.randint(0, 9)) for _ in range(18))


def _generate_machine_id(cn: bool) -> str:
    return secrets.token_hex(32 if cn else 16)


def _p256_sign_der(private_pem: str, message: bytes) -> str:
    """用 P-256 私钥对消息做 SHA256 ECDSA 签名，返回 base64 DER 签名。"""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
        der = key.sign(message, ec.ECDSA(hashes.SHA256()))
        return base64.b64encode(der).decode("ascii")
    except Exception:
        pass
    from . import local_crypto
    der = local_crypto.p256_sign_der_from_private_pem(private_pem, message)
    return base64.b64encode(der).decode("ascii")


def _guidance_host(trace: str, platform_id: str = PLATFORM) -> str:
    plat = platform_of(platform_id)
    info = platform_info(plat)
    origins = list(API_ORIGINS_CN) if is_cn_platform(plat) else list(AUTH_ORIGINS_INTL)
    body = {"loginTraceID": trace, "login_trace_id": trace}
    headers = {"User-Agent": UA}
    for origin in origins:
        try:
            status, data = _http_json(origin + GUIDANCE_PATH, body, headers)
        except Exception:
            continue
        if status >= 300:
            continue
        host = _pick(data, [
            ["Result", "LoginHost"], ["Result", "LoginURL"], ["Result", "loginUrl"],
            ["result", "LoginHost"], ["result", "loginHost"], ["data", "Result", "LoginHost"],
            ["data", "LoginHost"], ["LoginHost"], ["loginHost"], ["loginUrl"],
        ])
        if host:
            origin = _origin_from_host(str(host))
            if origin:
                return origin
    return f"https://{info['auth_domain']}"


def _build_auth_url(login_host: str, trace: str, callback_url: str, challenge: str,
                    device_id: str, machine_id: str, brand: str, osver: str,
                    device_type: str = "mac", *, platform_id: str = PLATFORM,
                    client: dict | None = None) -> str:
    plat = platform_of(platform_id)
    info = platform_info(plat)
    cli = client or client_info(plat)
    params = [
        ("login_version", "1"), ("auth_from", info.get("auth_from") or AUTH_FROM),
        ("login_channel", "native_ide"),
        ("plugin_version", cli.get("plugin_version") or PLUGIN_VERSION),
        ("auth_type", "local"),
        ("client_id", cli.get("client_id") or info["client_id"]),
        ("redirect", "0"),
        ("login_trace_id", trace), ("auth_callback_url", callback_url),
        ("machine_id", machine_id), ("device_id", device_id),
        ("x_device_id", device_id), ("x_machine_id", machine_id),
        ("x_device_brand", brand), ("x_device_type", device_type), ("x_os_version", osver),
        ("x_env", ""), ("x_app_version", cli.get("app_version") or APP_VERSION),
        ("x_app_type", cli.get("app_type") or "stable"),
        ("code_challenge", challenge), ("code_challenge_method", "S256"),
    ]
    if info.get("solo"):
        params.append(("hide_saas_login", "true"))
    query = "&".join(f"{k}={urllib.parse.quote(str(v), safe='')}" for k, v in params)
    return f"{login_host.rstrip('/')}/authorization?{query}"


def _platform_auth_origins(value=None) -> list[str]:
    return list(API_ORIGINS_CN) if is_cn_platform(value) else list(AUTH_ORIGINS_INTL)


def _platform_api_origins(value=None) -> list[str]:
    return list(API_ORIGINS_CN) if is_cn_platform(value) else list(API_ORIGINS_INTL)


def _exchange_by_auth_code(auth_code: str, verifier: str, public_pem: str,
                           device_id: str, machine_id: str, brand: str, osver: str, model: str,
                           device_type: str = "mac", *, platform_id: str = PLATFORM,
                           client: dict | None = None):
    plat = platform_of(platform_id)
    info = platform_info(plat)
    cli = client or client_info(plat)
    device_name = os.environ.get("USER") or os.environ.get("USERNAME") or "PC"
    device_info = {
        "DeviceID": device_id, "MachineID": machine_id,
        "PlatformCode": "SOLO_PC" if info.get("solo") else "IDE_PC",
        "DeviceType": "PC", "DeviceName": device_name,
        "DeviceModel": model or brand,
        "ClientVersion": cli.get("app_version") or APP_VERSION,
        "DevicePublicKey": public_pem,
        "DeviceBrand": brand, "DeviceCPU": "", "OSInfo": device_type, "OSVersion": osver,
    }
    body = {
        "ClientID": cli.get("client_id") or info["client_id"],
        "AuthCode": auth_code, "CodeVerifier": verifier,
        "DeviceInfo": device_info, "IDEVersion": cli.get("app_version") or APP_VERSION,
    }
    errors = []
    for origin in _platform_auth_origins(plat):
        url = origin + AUTH_CODE_EXCHANGE
        status, data = _http_json(url, body, {"x-cloudide-token": ""})
        token = _pick(data, [["Result", "AccessToken"], ["Result", "accessToken"], ["Result", "Token"],
                             ["result", "accessToken"], ["result", "access_token"], ["data", "accessToken"],
                             ["accessToken"], ["access_token"], ["token"]])
        if status < 300 and token:
            return data, origin
        errors.append(f"{origin} HTTP {status} {json.dumps(data, ensure_ascii=False)[:160]}")
    raise RuntimeError("ExchangeToken 失败：" + " | ".join(errors))


def _get_user_info(access_token: str, origin: str = "", platform_id: str = PLATFORM) -> dict:
    origins = []
    if origin:
        origins.append(origin)
    origins.extend(o for o in _platform_auth_origins(platform_id) if o not in origins)
    headers = {"x-cloudide-token": access_token, "User-Agent": UA}
    for base in origins:
        status, data = _http_json(base + USER_INFO_PATH, {}, headers)
        if status < 300 and isinstance(data, dict) and data:
            return data
    return {}


def _extract_account_fields(exchange: dict, user_info: dict, callback_params: dict) -> dict:
    token = _pick(exchange, [["Result", "AccessToken"], ["Result", "accessToken"], ["Result", "Token"],
                             ["result", "accessToken"], ["result", "access_token"], ["data", "accessToken"],
                             ["data", "access_token"], ["accessToken"], ["access_token"], ["token"]])
    refresh = _pick(exchange, [["Result", "RefreshToken"], ["Result", "refreshToken"],
                               ["result", "refreshToken"], ["result", "refresh_token"],
                               ["data", "refreshToken"], ["refreshToken"], ["refresh_token"]]) \
        or callback_params.get("refreshToken") or callback_params.get("refresh_token")
    email = _pick(user_info, [["Result", "NonPlainTextEmail"], ["Result", "Email"], ["Result", "email"],
                              ["NonPlainTextEmail"], ["result", "email"], ["data", "email"],
                              ["data", "user", "email"], ["email"]]) or ""
    uid = _pick(user_info, [["Result", "UserID"], ["Result", "userId"], ["Result", "UID"],
                            ["result", "userId"], ["result", "uid"], ["data", "userId"],
                            ["data", "uid"], ["userId"], ["uid"]]) or ""
    nick = _pick(user_info, [["Result", "ScreenName"], ["Result", "Nickname"], ["Result", "nickname"],
                             ["Result", "Name"], ["result", "nickname"], ["result", "name"],
                             ["data", "nickname"], ["data", "name"], ["nickname"], ["name"]]) or ""
    if not uid and token:
        try:
            part = str(token).split(".")[1]
            part += "=" * (-len(part) % 4)
            payload = json.loads(base64.urlsafe_b64decode(part.encode()).decode("utf-8"))
            if isinstance(payload, dict):
                data_claims = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                uid = str(data_claims.get("id") or payload.get("userId") or payload.get("sub") or "")
        except Exception:
            uid = ""
    if not uid:
        uid = str(email) or str(nick)
    if not uid and token:
        uid = "token-" + hashlib.sha1(str(token).encode("utf-8")).hexdigest()[:16]
    return {"access_token": str(token), "refresh_token": str(refresh) if refresh else None,
            "email": str(email), "uid": str(uid), "name": str(nick or email or "TRAE 账号")}


def _pending_dir() -> str:
    try:
        from . import store
        d = os.path.join(store.DATA_DIR, "oauth_pending")
    except Exception:
        d = os.path.join(os.path.expanduser("~"), ".wooldash", "oauth_pending")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def _pending_path(platform_id: str) -> str:
    return os.path.join(
        _pending_dir(), f"trae_oauth_pending_{platform_of(platform_id)}.json"
    )


def _legacy_pending_paths(platform_id: str) -> list[str]:
    if platform_of(platform_id) != "trae":
        return []
    return [os.path.join(_pending_dir(), "trae_oauth_pending.json")]


def _pending_files_for_platform(platform_id: str) -> list[str]:
    return [_pending_path(platform_id), *_legacy_pending_paths(platform_id)]


def _persist_pending(session: dict) -> None:
    plat = platform_of(session.get("platform") or PLATFORM)
    path = _pending_path(plat)
    if session.get("status") not in ("pending",):
        for old_path in _pending_files_for_platform(plat):
            try:
                os.remove(old_path)
            except OSError:
                pass
        return
    data = {}
    for key in ("id", "platform", "trace", "verifier", "private_pem", "public_pem",
                "device_id", "machine_id", "brand", "model", "device_type", "osver",
                "login_host", "client", "created", "port", "verification_uri",
                "status", "error", "callback_url"):
        if key in session:
            data[key] = session[key]
    try:
        tmp = f"{path}.tmp-{os.getpid()}-{time.time_ns()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        for legacy in _legacy_pending_paths(plat):
            try:
                os.remove(legacy)
            except OSError:
                pass
    except Exception:
        pass


def _load_pending_for_platform(platform_id: str) -> dict | None:
    plat = platform_of(platform_id)
    candidates: list[dict] = []
    for path in _pending_files_for_platform(plat):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("status") != "pending":
            continue
        state_platform = str(data.get("platform") or plat)
        if path in _legacy_pending_paths(plat) and not data.get("platform"):
            state_platform = "trae"
        if platform_of(state_platform) != plat:
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        if time.time() - float(data.get("created") or 0) > LOGIN_TTL:
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        data.setdefault("error", None)
        data.setdefault("account", None)
        candidates.append(data)
    return max(candidates, key=lambda item: float(item.get("created") or 0), default=None)


def _find_pending_by_id(login_id: str) -> dict | None:
    for plat in PLATFORMS:
        data = _load_pending_for_platform(plat)
        if data and data.get("id") == login_id:
            return data
    return None


def _merge_query_params(url: str) -> dict:
    parsed = urllib.parse.urlsplit(url)
    params: dict[str, str] = {}
    for part in (parsed.query, parsed.fragment):
        for k, vals in urllib.parse.parse_qs(part, keep_blank_values=True).items():
            if k not in params and vals:
                params[k] = vals[0]
            elif k not in params:
                params[k] = ""
    return params


def _start_callback_server(session: dict, port: int = 0,
                           allow_fallback: bool = True) -> int:
    class Callback(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/authorize":
                self.send_response(404)
                self.end_headers()
                return
            params = _merge_query_params(self.path)
            try:
                _finish_login(session, params)
            except Exception as exc:  # 登录失败也要把页面回给用户
                session["status"] = "error"
                session["error"] = str(exc)
                _persist_pending(session)
            ok = session["status"] == "done"
            html = _page("登录成功" if ok else "登录失败",
                         "账号已托管，可以关闭此页面回到 TokenDeck。" if ok
                         else f"失败：{session.get('error') or '未知错误'}")
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            if session.get("status") in ("done", "error"):
                _stop_session_server(session)

    last_exc = None
    ports = [port] if port else []
    if allow_fallback or not ports:
        ports.append(0)
    for attempt_port in ports:
        try:
            httpd = LoopbackHTTPServer(("127.0.0.1", attempt_port), Callback)
        except Exception as exc:
            last_exc = exc
            continue
        bound = httpd.server_address[1]
        session["port"] = bound
        session["httpd"] = httpd
        session["callback_url"] = f"http://127.0.0.1:{bound}/authorize"
        threading.Thread(target=httpd.serve_forever, daemon=True,
                         name="trae-login-callback").start()
        timer = threading.Timer(LOGIN_TTL + 1, lambda: _stop_session_server(session))
        timer.daemon = True
        session["expiry_timer"] = timer
        timer.start()
        return bound
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("无法启动登录回调服务")


def start_login(platform_id: str = PLATFORM) -> dict:
    cleanup_sessions()
    plat = platform_of(platform_id)
    info = platform_info(plat)
    client = client_info(plat)
    with _lock:
        existing = next((session for session in _sessions.values()
                         if platform_of(session.get("platform") or PLATFORM) == plat
                         and session.get("status") == "pending"
                         and session.get("verifier") and session.get("private_pem")),
                        None)
    if existing is None:
        disk = _load_pending_for_platform(plat)
        if disk and disk.get("verifier") and disk.get("private_pem"):
            try:
                if not disk.get("httpd"):
                    _start_callback_server(
                        disk, port=int(disk.get("port") or 0), allow_fallback=False)
                with _lock:
                    _sessions[str(disk["id"])] = disk
                existing = disk
            except Exception:
                existing = None
    if existing is not None:
        if not existing.get("httpd"):
            try:
                _start_callback_server(
                    existing, port=int(existing.get("port") or 0), allow_fallback=False)
            except Exception:
                pass
        remaining = max(1, int(LOGIN_TTL - (time.time() - float(existing.get("created") or 0))))
        return {
            "login_id": existing["id"],
            "url": existing.get("verification_uri") or "",
            "expires_in": remaining,
            "interval_seconds": 1,
            "callback_url": existing.get("callback_url") or "",
            "platform": plat,
            "resumed": True,
        }

    stale_sessions = []
    with _lock:
        for key, session in list(_sessions.items()):
            if (platform_of(session.get("platform") or PLATFORM) == plat
                    and session.get("status") == "pending"):
                stale_sessions.append(_sessions.pop(key))
    for session in stale_sessions:
        _stop_session_server(session)
    for old_path in _pending_files_for_platform(plat):
        try:
            os.remove(old_path)
        except OSError:
            pass

    login_id = uuid.uuid4().hex
    trace = str(uuid.uuid4())
    verifier, challenge = _pkce()
    priv_pem, pub_pem = _device_keypair()
    log_device_id, log_device_model = _device_from_logs(plat)
    log_device_id = _valid_device_id_for(plat, log_device_id)
    device_id = (_device_from_storage(plat) or log_device_id
                 or _generate_device_id(bool(info.get("cn"))))
    machine_id = _machine_from_storage(plat) or _generate_machine_id(bool(info.get("cn")))
    device_type, brand, osver, model = _mac_info()
    login_host = _guidance_host(trace, plat)
    session: dict = {
        "id": login_id, "platform": plat, "trace": trace,
        "verifier": verifier, "private_pem": priv_pem, "public_pem": pub_pem,
        "device_id": device_id, "machine_id": machine_id,
        "brand": brand, "model": log_device_model or model,
        "device_type": device_type, "osver": osver,
        "login_host": login_host, "client": client,
        "created": time.time(), "status": "pending", "error": None, "account": None,
    }
    try:
        _start_callback_server(session, port=0)
    except Exception:
        raise
    callback_url = session["callback_url"]
    try:
        verification_uri = _build_auth_url(
            login_host, trace, callback_url, challenge, device_id, machine_id,
            brand, osver, device_type, platform_id=plat, client=client)
    except Exception:
        _stop_session_server(session)
        raise
    session["verification_uri"] = verification_uri
    with _lock:
        _sessions[login_id] = session
    _persist_pending(session)
    return {"login_id": login_id, "url": session["verification_uri"],
            "expires_in": LOGIN_TTL, "callback_url": callback_url,
            "interval_seconds": 1, "platform": plat}


def _stop_session_server(session: dict):
    """幂等关闭登录回调 HTTP server（成功/失败/过期/清理均调用），避免端口与线程泄漏。"""
    httpd = session.pop("httpd", None)
    timer = session.pop("expiry_timer", None)
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass
    if session.get("status") in ("done", "error", "expired"):
        for secret_key in ("verifier", "private_pem", "public_pem"):
            session.pop(secret_key, None)
        _persist_pending(session)
    if httpd is None:
        return

    def _close():
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass

    threading.Thread(target=_close, daemon=True, name="trae-login-close").start()


def _auth_code_from_params(params: dict) -> str:
    code = (params.get("authCode") or params.get("auth_code") or params.get("AuthCode")
            or params.get("authorization_code") or params.get("code") or "")
    if code:
        return str(code)
    raw_info = params.get("authCodeInfo") or params.get("auth_code_info") or params.get("AuthCodeInfo")
    if not raw_info:
        return ""
    info = raw_info
    if isinstance(raw_info, str):
        try:
            info = json.loads(raw_info)
        except Exception:
            try:
                raw_b = base64.urlsafe_b64decode(raw_info.strip() + "=" * (-len(raw_info.strip()) % 4))
                info = json.loads(raw_b.decode("utf-8"))
            except Exception:
                return ""
    if not isinstance(info, dict):
        return ""
    for expire_key in ("ExpireAt", "expireAt", "expire_at", "expiresAt"):
        expire_raw = info.get(expire_key)
        if expire_raw in (None, ""):
            continue
        try:
            exp = float(expire_raw)
            if exp > 1e12:
                exp = exp / 1000.0
            if exp > 0 and exp < time.time():
                raise RuntimeError("授权码已过期，请重新发起登录")
        except (TypeError, ValueError):
            pass
    result = info.get("Result") if isinstance(info.get("Result"), dict) else {}
    for key in ("AuthCode", "authCode", "auth_code", "code"):
        val = info.get(key)
        if not val and isinstance(result, dict):
            val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _callback_origin_error(session: dict, params: dict) -> str:
    trace_param = str(params.get("loginTraceID") or params.get("loginTraceId")
                      or params.get("login_trace_id") or params.get("trace") or "").strip()
    if trace_param and session.get("trace") and trace_param != str(session.get("trace")):
        return "登录回调 trace 与本次登录不匹配"
    host_param = str(params.get("loginHost") or params.get("login_host")
                     or params.get("LoginHost") or params.get("host") or "").strip()
    if host_param:
        origin = _origin_from_host(host_param)
        if not origin:
            return "登录回调域名不在 TRAE 官方域名范围内"
        session_host = _origin_from_host(str(session.get("login_host") or ""))
        if session_host and origin != session_host:
            return "登录回调域名与本次登录不匹配"
    return ""


def _exchange_refresh_callback(platform_id: str, refresh_token: str,
                               cloudide_token: str, login_host: str,
                               client: dict | None = None) -> tuple[dict, str]:
    plat = platform_of(platform_id)
    info = platform_info(plat)
    cli = client or client_info(plat)
    body = {
        "ClientID": cli.get("client_id") or info["client_id"],
        "RefreshToken": refresh_token,
        "ClientSecret": "-",
        "UserID": "",
        "refreshToken": refresh_token,
        "refresh_token": refresh_token,
        "token": cloudide_token or "",
    }
    origins: list[str] = []
    explicit = _origin_from_host(login_host)
    if explicit:
        origins.append(explicit)
    origins.extend(_platform_auth_origins(plat))
    errors = []
    for origin in origins:
        headers = {"x-cloudide-token": cloudide_token or ""}
        for path in (REFRESH_EXCHANGE, AUTH_CODE_EXCHANGE):
            try:
                status, data = _http_json(origin + path, body, headers)
            except Exception as exc:
                errors.append(str(exc)[:120])
                continue
            token = _pick(data, [["Result", "AccessToken"], ["Result", "accessToken"],
                                 ["Result", "Token"], ["result", "accessToken"],
                                 ["data", "accessToken"], ["accessToken"], ["access_token"], ["token"]])
            if status < 300 and token:
                return data, origin
            errors.append(f"{origin}{path} HTTP {status}")
    raise RuntimeError("TRAE 回调刷新令牌失败：" + " | ".join(errors or ["未返回 access token"]))


def _finish_login(session: dict, params: dict):
    from . import accounts, store

    for err_key in ("error", "error_code", "errorCode", "err"):
        if params.get(err_key):
            msg = str(params.get(err_key) or "").strip()
            desc = str(params.get("error_description") or params.get("errorDescription") or "").strip()
            raise RuntimeError(f"登录被取消或失败：{msg}{(' ' + desc) if desc else ''}".strip())
    redirect_flag = params.get("isRedirect")
    if isinstance(redirect_flag, str) and redirect_flag.strip().lower() in ("false", "0", "no"):
        raise RuntimeError("登录回调被拒绝，请重试")
    origin_error = _callback_origin_error(session, params)
    if origin_error:
        raise RuntimeError(origin_error)

    auth_code = _auth_code_from_params(params)
    callback_refresh = str(params.get("refreshToken") or params.get("refresh_token") or "").strip()
    if not auth_code and not callback_refresh:
        if any(k not in ("loginTraceId", "loginTraceID", "login_trace_id", "trace") for k in params):
            raise RuntimeError("登录回调缺少授权码")
        session["status"] = "pending"
        return

    plat = platform_of(session.get("platform") or PLATFORM)
    info = platform_info(plat)
    client = session.get("client") or client_info(plat)
    login_region = (params.get("loginRegion") or params.get("login_region")
                    or params.get("region") or params.get("Region")
                    or params.get("userRegion") or params.get("AIRegion") or "")
    if not login_region:
        host_text = str(params.get("host") or session.get("login_host") or "").lower()
        login_region = "cn" if (".cn" in host_text or "trae.com.cn" in host_text) else "sg"
    if auth_code:
        exchange, origin = _exchange_by_auth_code(
            auth_code, session["verifier"], session["public_pem"],
            session["device_id"], session["machine_id"], session["brand"], session["osver"],
            session.get("model") or session["brand"], session.get("device_type") or "mac",
            platform_id=plat, client=client)
    else:
        cloudide_token = str(params.get("x-cloudide-token") or params.get("xCloudideToken")
                             or params.get("accessToken") or params.get("access_token")
                             or params.get("token") or "")
        user_jwt = params.get("userJwt") or params.get("user_jwt")
        if not cloudide_token and isinstance(user_jwt, str):
            try:
                parsed_jwt = json.loads(user_jwt)
                cloudide_token = str(_pick(parsed_jwt, [["Token"], ["token"], ["AccessToken"],
                                                        ["accessToken"], ["access_token"]]) or "")
            except Exception:
                pass
        exchange, origin = _exchange_refresh_callback(
            plat, callback_refresh, cloudide_token,
            str(params.get("loginHost") or session.get("login_host") or ""), client)
    fields = _extract_account_fields(exchange, {}, params)
    user_info = _get_user_info(fields["access_token"], origin, plat)
    fields = _extract_account_fields(exchange, user_info, params)
    usertag = str(params.get("userTag") or params.get("user_tag") or params.get("UserTag")
                  or ("cn" if info.get("cn") else "")).strip().lower()
    login_host = str(params.get("loginHost") or params.get("login_host")
                     or params.get("LoginHost") or session.get("login_host") or "").strip()
    raw_auth = {
        "token": fields["access_token"],
        "accessToken": fields["access_token"],
        "refreshToken": fields.get("refresh_token") or "",
        "userId": fields["uid"],
        "expiredAt": _iso_from_ts(_extract_ts(exchange, ("Result", "TokenExpireAt"),
                                              ("expiredAt",), ("expiresAt",), ("TokenExpireAt",))),
        "refreshExpiredAt": _iso_from_ts(_extract_ts(
            exchange, ("Result", "RefreshExpireAt"), ("refreshExpiredAt",), ("refreshExpiresAt",))),
        "host": origin,
        "loginHost": login_host or f"https://{info['auth_domain']}",
        "loginRegion": str(login_region).strip().lower() or ("cn" if info.get("cn") else "sg"),
        "platformId": plat,
        "account": {
            "uid": fields["uid"], "username": fields["name"] or fields["email"] or fields["uid"],
            "email": fields["email"], "userTag": usertag,
        },
        "exchangeResponse": exchange,
        "callbackQuery": copy.deepcopy(params),
    }
    extra_fields = {
        "api_host": origin,
        "login_host": login_host or f"https://{info['auth_domain']}",
        "login_region": str(login_region).strip().lower() or ("cn" if info.get("cn") else "sg"),
        "device_model": session.get("model") or session["brand"],
        "device_brand": session["brand"],
        "device_type": session.get("device_type") or "mac",
        "os_version": session["osver"],
        "client_id": client.get("client_id") or info["client_id"],
        "app_version": client.get("app_version") or APP_VERSION,
        "usertag": usertag,
        "refresh_expires_at": _extract_ts(exchange, ("Result", "RefreshExpireAt"),
                                          ("refreshExpiredAt",), ("refreshExpiresAt",)),
        "expires_at": _extract_ts(exchange, ("Result", "TokenExpireAt"),
                                  ("expiredAt",), ("expiresAt",), ("TokenExpireAt",)),
        "plan_reset_at": 0,
        "trae_auth_raw": raw_auth,
        "trae_profile_raw": user_info,
        "trae_usertag_raw": usertag,
    }
    extra_fields = {k: v for k, v in extra_fields.items() if v not in (None, "")}
    conn = store.connect()
    try:
        acc = accounts.upsert_account(conn, {
            "platform": plat, "uid": fields["uid"], "name": fields["name"] or fields["email"],
            "email": fields["email"], "access_token": fields["access_token"],
            "refresh_token": fields["refresh_token"], "device_id": session["device_id"],
            "machine_id": session["machine_id"], "device_key": session["private_pem"],
            "extra": extra_fields,
        })
        try:
            detail = refresh_account_credits(conn, acc["id"], acc)
            if detail.get("checked_in"):
                accounts.mark_checked_in(conn, acc["id"])
        except TraeAuthError as exc:
            accounts.update_account(conn, acc["id"], status="invalid",
                                    last_error=str(exc)[:300])
        except Exception:
            pass
        try:
            from . import report
            report.sync_platform(conn, plat)
        except Exception:
            pass
        public = dict(acc)
        for k in ("access_token", "refresh_token", "device_key"):
            public.pop(k, None)
        session["account"] = {k: v for k, v in public.items() if k != "extra"}
    finally:
        conn.close()
    session["status"] = "done"
    _persist_pending(session)


def _extract_ts(data, *paths) -> int:
    val = _pick(data, [list(p) for p in paths])
    if val in (None, ""):
        return 0
    try:
        num = float(val)
        if num > 1e12:
            num = num / 1000.0
        return int(num)
    except (TypeError, ValueError):
        return _parse_iso_ts(val)


def _iso_from_ts(ts) -> str:
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    if value > 1e12:
        value /= 1000.0
    return datetime.utcfromtimestamp(value).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def poll_login(login_id: str) -> dict:
    with _lock:
        session = _sessions.get(login_id)
    if not session:
        session = _find_pending_by_id(login_id)
        if session:
            try:
                _start_callback_server(
                    session, port=int(session.get("port") or 0), allow_fallback=False)
            except Exception:
                pass
            with _lock:
                _sessions[login_id] = session
    if not session:
        return {"status": "expired", "error": "登录会话不存在或已过期，请重新发起"}
    if time.time() - session["created"] > LOGIN_TTL:
        session["status"] = "expired"
        _stop_session_server(session)
        with _lock:
            if _sessions.get(login_id) is session:
                _sessions.pop(login_id, None)
    return {"status": session.get("status"), "error": session.get("error"),
            "account": session.get("account"), "platform": session.get("platform")}


def submit_callback_url(login_id: str, callback_url: str, platform_id: str = "") -> dict:
    """手动提交完整回调地址（支持完整 URL、/authorize?... 或 ?query）。"""
    login_id = str(login_id or "").strip()
    raw = str(callback_url or "").strip()
    if not login_id:
        return {"ok": False, "error": "缺少登录会话 ID"}
    if not raw:
        return {"ok": False, "error": "缺少回调地址"}
    with _lock:
        session = _sessions.get(login_id)
    if not session:
        session = _find_pending_by_id(login_id)
        if session:
            with _lock:
                _sessions[login_id] = session
    if not session:
        return {"ok": False, "status": "expired", "error": "登录会话不存在或已过期，请重新发起"}
    if platform_id and platform_of(platform_id) != platform_of(session.get("platform")):
        return {"ok": False, "error": "登录平台不匹配"}
    if raw.startswith("?"):
        raw = "http://127.0.0.1/authorize" + raw
    elif raw.startswith("/authorize"):
        raw = "http://127.0.0.1" + raw
    elif raw.startswith("#"):
        raw = "http://127.0.0.1/authorize" + raw
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.path.endswith("/authorize"):
        return {"ok": False, "error": "回调地址格式无效，需包含 /authorize 与授权参数"}
    params = _merge_query_params(raw)
    try:
        _finish_login(session, params)
    except Exception as exc:
        session["status"] = "error"
        session["error"] = str(exc)
        _persist_pending(session)
        _stop_session_server(session)
        return {"ok": False, "status": "error", "error": str(exc)}
    if session.get("status") in ("done", "error"):
        _stop_session_server(session)
    return {"ok": session.get("status") == "done", "status": session.get("status"),
            "error": session.get("error"), "account": session.get("account")}


def cleanup_sessions():
    now = time.time()
    cutoff = now - LOGIN_TTL * 2
    done_grace = now - 300
    removed = []
    with _lock:
        for k, s in list(_sessions.items()):
            st = s.get("status")
            stale_done = st in ("done", "error") and s.get("created", 0) < done_grace
            if st == "expired" or s.get("created", 0) < cutoff or stale_done:
                removed.append(_sessions.pop(k))
    for s in removed:
        _stop_session_server(s)


def _page(title: str, desc: str) -> str:
    safe_title = html.escape(str(title or ""))
    safe_desc = html.escape(str(desc or ""))
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{safe_title}</title>
<style>body{{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#f6f5f2;font-family:-apple-system,"PingFang SC",sans-serif;color:#1e1d1a}}
.box{{background:#fff;border:1px solid #e4e0d8;border-radius:16px;padding:36px 44px;text-align:center;max-width:420px}}
h1{{font-size:20px;margin:0 0 8px}}p{{color:#77736a;margin:0;font-size:14px}}</style></head>
<body><div class="box"><h1>{safe_title}</h1><p>{safe_desc}</p></div></body></html>"""


# ---------- 签到 ----------

# ---------- 本机 TRAE CN 客户端登录态（用于「从本机导入」） ----------

_ICUBE_AES_VEC = bytes([
    82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
    124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233, 203,
    84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250, 195, 78,
    8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109, 139, 209, 37,
])
_ICUBE_AES_XOR = bytes([
    31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
    96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156, 239,
    160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83, 153, 97,
    23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33, 12, 125,
])
_ICUBE_AES_PRIVATE_VEC = bytes([
    191, 192, 216, 250, 122, 246, 220, 97, 31, 254, 98, 27, 8, 72, 71, 176,
    135, 99, 96, 18, 127, 101, 203, 104, 211, 102, 191, 125, 37, 72, 150, 156,
    51, 229, 121, 35, 17, 153, 141, 177, 110, 131, 150, 128, 172, 255, 254, 6,
    18, 140, 55, 62, 236, 249, 135, 64, 135, 12, 117, 4, 89, 149, 168, 209,
])
_ICUBE_AES_PRIVATE_XOR = bytes([
    246, 204, 26, 232, 232, 70, 129, 109, 223, 146, 169, 242, 23, 241, 105, 145,
    50, 196, 165, 42, 254, 120, 3, 54, 244, 207, 209, 85, 53, 6, 138, 106,
    175, 148, 31, 204, 186, 186, 165, 182, 87, 142, 49, 10, 39, 110, 26, 154,
    86, 56, 173, 125, 18, 64, 198, 225, 99, 99, 83, 82, 191, 134, 76, 170,
])
_ICUBE_HEADER_AES = b"tc" + bytes([5, 16, 0, 0])
_ICUBE_HEADER_PRIVATE = bytes([18, 57, 32, 32, 2, 3])
_LOCAL_CACHE: dict[str, tuple] = {}


def local_storage_paths(platform_id: str = PLATFORM) -> list[str]:
    plat = platform_of(platform_id)
    info = platform_info(plat)
    env_names = [info.get("storage_env") or "", "TRAE_STATE_JSON"]
    if plat != "trae_cn":
        env_names.append("TRAE_STATE_JSON")
    for name in env_names:
        if not name:
            continue
        env = os.environ.get(name)
        if env:
            return [os.path.expanduser(env)]
    from . import ospaths
    home = os.path.expanduser("~")
    base = ospaths.app_support_base(home)
    return [os.path.join(base, info["support"], "User", "globalStorage", "storage.json")]


def local_storage_dir(platform_id: str = PLATFORM) -> str:
    paths = local_storage_paths(platform_id)
    return os.path.dirname(paths[0]) if paths else ""


def _icube_decrypt_text(text: str) -> bytes | None:
    """解开 TRAE 客户端 iCubeAuthInfo 的 `tc` 信封（AES-128-CBC + SHA-512 校验）。

    支持 AES v1（``tc 05 10 00 00``）与 AES Private（``12 39 20 20 02 03``）两种版本头。
    """
    try:
        from . import local_crypto as _cc
        raw = base64.b64decode(str(text or "").strip() + "=" * (-len(str(text or "").strip()) % 4))
        if len(raw) < 38 + 16:
            return None
        header = raw[:6]
        if header == _ICUBE_HEADER_AES:
            vec, xor = _ICUBE_AES_VEC, _ICUBE_AES_XOR
        elif header == _ICUBE_HEADER_PRIVATE:
            vec, xor = _ICUBE_AES_PRIVATE_VEC, _ICUBE_AES_PRIVATE_XOR
        else:
            return None
        seed = raw[6:38]
        first = hashlib.sha512(seed).digest()
        block = bytearray(128)
        block[:64] = first
        block[64:] = bytes(a ^ b for a, b in zip(vec, xor))
        derived = hashlib.sha512(bytes(block)).digest()
        aes_key, iv = derived[:16], derived[16:32]
        plain = _cc.aes128_cbc_decrypt(aes_key, iv, raw[38:])
        pad = plain[-1]
        if pad < 1 or pad > 16 or plain[-pad:] != bytes([pad]) * pad:
            return None
        plain = plain[:-pad]
        if len(plain) < 64:
            return None
        digest, payload = plain[:64], plain[64:]
        if hashlib.sha512(payload).digest() != digest:
            return None
        return payload
    except Exception:
        return None


def _icube_encrypt_text(payload: bytes) -> str:
    """按 TRAE 客户端 iCubeAuthInfo 的 `tc` 信封加密（与 ``_icube_decrypt_text`` 对称）。

    用于写入本机客户端 storage.json：6 字节头 ``tc 05 10 00 00`` + 32 字节随机种子
    + AES-128-CBC(PKCS7, sha512(payload) || payload)，整体 base64。
    """
    from . import local_crypto as _cc
    seed = os.urandom(32)
    first = hashlib.sha512(seed).digest()
    block = bytearray(128)
    block[:64] = first
    block[64:] = bytes(a ^ b for a, b in zip(_ICUBE_AES_VEC, _ICUBE_AES_XOR))
    derived = hashlib.sha512(bytes(block)).digest()
    aes_key, iv = derived[:16], derived[16:32]
    body = hashlib.sha512(payload).digest() + bytes(payload)
    cipher = _cc.aes128_cbc_encrypt(aes_key, iv, body)
    raw = b"tc" + bytes([5, 16, 0, 0]) + seed + cipher
    return base64.b64encode(raw).decode("ascii")


def _storage_object_value(value):
    """把 storage.json 中可能以 JSON 字符串保存的对象快照还原为 dict。"""
    if isinstance(value, dict):
        return value
    if not isinstance(value, (str, bytes, bytearray)) or not value:
        return None
    text = (bytes(value).decode("utf-8", errors="replace")
            if isinstance(value, (bytes, bytearray)) else str(value)).strip()
    if not text:
        return None
    candidates = [text]
    plain = _icube_decrypt_text(text)
    if plain:
        candidates.append(plain.decode("utf-8", errors="replace"))
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except Exception:
            continue
        if isinstance(obj, str):
            try:
                obj = json.loads(obj)
            except Exception:
                continue
        if isinstance(obj, dict):
            return obj
    return None


def _parse_iso_ts(value) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        v = float(value)
        try:
            return int(v / 1000 if v > 1e12 else v)
        except (ValueError, OverflowError):
            return 0
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return int(dt.timestamp())
    except Exception:
        return 0


def _account_from_icube(obj: dict, path: str) -> dict | None:
    if not isinstance(obj, dict):
        return None
    access = str(obj.get("token") or obj.get("accessToken") or obj.get("access_token") or "")
    refresh = str(obj.get("refreshToken") or obj.get("refresh_token") or "")
    if not access and not refresh:
        return None
    acct = obj.get("account") if isinstance(obj.get("account"), dict) else {}
    uid = str(obj.get("userId") or obj.get("user_id") or obj.get("uid")
              or acct.get("uid") or acct.get("id") or "")
    if not uid and access:
        try:
            parts = access.split(".")
            if len(parts) >= 2:
                payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
                if isinstance(payload, dict):
                    data_claims = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                    uid = str(data_claims.get("id") or data_claims.get("uid")
                              or payload.get("userId") or payload.get("sub")
                              or payload.get("uid") or "")
        except Exception:
            uid = ""
    if not uid:
        return None
    email = str(acct.get("email") or obj.get("email") or "")
    if email.lower() in ("unknown", "none", "null"):
        email = ""
    nickname = str(acct.get("username") or acct.get("name") or acct.get("nickname") or email or uid)
    exp = _parse_iso_ts(obj.get("expiredAt") or obj.get("expiresAt")) or _jwt_exp(access)
    rexp = _parse_iso_ts(obj.get("refreshExpiredAt") or obj.get("refreshExpiresAt")) or _jwt_exp(refresh)
    return {
        "cockpit_id": uid,
        "source_file": path,
        "uid": uid,
        "name": nickname,
        "email": email,
        "plan": str(obj.get("plan") or ""),
        "access_token": access,
        "refresh_token": refresh or None,
        "token_type": str(obj.get("tokenType") or obj.get("token_type") or "Bearer"),
        "device_id": "",
        "machine_id": "",
        "device_key": "",
        "expires_at": int(exp or 0),
        "refresh_expires_at": int(rexp or 0),
        "last_used": 0,
        "created_at": 0,
        "host": str(obj.get("host") or ""),
        "platform": PLATFORM,
        "extra": {
            "api_host": str(obj.get("host") or obj.get("loginHost") or ""),
            "login_host": str(obj.get("loginHost") or obj.get("host") or ""),
            "login_region": str(obj.get("loginRegion") or ((obj.get("userRegion") or {}).get("region")
                                                           if isinstance(obj.get("userRegion"), dict) else "") or "").lower(),
            "trae_auth_raw": copy.deepcopy(obj),
            "trae_profile_raw": copy.deepcopy(acct),
        },
    }


def read_local_accounts(force: bool = False, platform_id: str = PLATFORM) -> list[dict]:
    """只读读取本机 TRAE 客户端（指定平台）当前登录的账号（iCubeAuthInfo://icube.cloudide）。"""
    plat = platform_of(platform_id)
    out: list[dict] = []
    seen: set[str] = set()
    for path in local_storage_paths(plat):
        if not path or not os.path.isfile(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size)
        hit = _LOCAL_CACHE.get(path)
        if not force and hit and hit[0] == stamp:
            items = hit[1]
        else:
            items = []
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                data = {}
            if isinstance(data, dict):
                keys = ["iCubeAuthInfo://icube.cloudide"] + [
                    k for k in data.keys()
                    if isinstance(k, str) and k.startswith("iCubeAuthInfo://")
                    and k not in ("iCubeAuthInfo://icube.cloudide", "iCubeAuthInfo://usertag")
                    and not k.startswith("iCubeAuthInfo://icube-dc")
                ]
                for key in keys:
                    val = data.get(key)
                    if isinstance(val, dict):
                        obj = val
                    else:
                        plain = _icube_decrypt_text(str(val or ""))
                        if not plain:
                            continue
                        try:
                            obj = json.loads(plain.decode("utf-8"))
                        except Exception:
                            continue
                    acc = _account_from_icube(obj, path)
                    if acc and isinstance(data, dict):
                        extra = dict(acc.get("extra") or {})
                        server_value = data.get("iCubeServerData://icube.cloudide")
                        if server_value not in (None, ""):
                            server_raw = _storage_object_value(server_value)
                            extra["trae_server_raw"] = (
                                server_raw if server_raw is not None else server_value)
                        entitlement_value = data.get("iCubeEntitlementInfo://icube.cloudide")
                        if entitlement_value not in (None, ""):
                            entitlement_raw = _storage_object_value(entitlement_value)
                            extra["trae_entitlement_raw"] = (
                                entitlement_raw if entitlement_raw is not None else entitlement_value)
                        usertag_raw = data.get("iCubeAuthInfo://usertag")
                        if usertag_raw not in (None, ""):
                            extra["trae_usertag_raw"] = usertag_raw
                        for key, value in data.items():
                            if not (isinstance(key, str) and key.startswith("iCubeAuthInfo://icube-dc:")):
                                continue
                            device_id = key.split(":", 3)[-1]
                            raw_device = value
                            if not isinstance(raw_device, dict):
                                plain_device = _icube_decrypt_text(str(raw_device or ""))
                                try:
                                    raw_device = json.loads(plain_device.decode("utf-8")) if plain_device else {}
                                except Exception:
                                    raw_device = {}
                            private_key = str((raw_device or {}).get("privateKeyPEM") or "")
                            if private_key:
                                acc["device_id"] = device_id
                                acc["device_key"] = private_key
                                break
                        auth_obj = extra.get("trae_auth_raw") if isinstance(extra.get("trae_auth_raw"), dict) else {}
                        di = auth_obj.get("deviceInfo") if isinstance(auth_obj.get("deviceInfo"), dict) else {}
                        acc["machine_id"] = str(di.get("MachineID") or auth_obj.get("machine_id") or "")
                        extra["device_type"] = str(di.get("OSInfo") or "")
                        extra["os_version"] = str(di.get("OSVersion") or "")
                        extra["device_brand"] = str(di.get("DeviceBrand") or "")
                        extra["device_model"] = str(di.get("DeviceModel") or "")
                        if auth_obj.get("authClientId"):
                            extra["client_id"] = str(auth_obj.get("authClientId") or "")
                        acc["extra"] = extra
                    if acc and all(x.get("uid") != acc["uid"] for x in items):
                        items.append(acc)
            _LOCAL_CACHE[path] = (stamp, items)
        for a in items:
            if a["uid"] not in seen:
                seen.add(a["uid"])
                out.append({**a, "platform": plat})
    return out


def current_local_uids(platform_id: str = PLATFORM) -> set[str]:
    """读取本机 TRAE 客户端（指定平台）当前登录账号 UID（最多返回一个）。

    优先读取客户端登录缓存（`iCubeAuthInfo://icube.cloudide` 等），没有时回退
    `iCubeAuthInfo://usertag` 中与当前客户端区域匹配的 UID。
    """
    plat = platform_of(platform_id)
    info = platform_info(plat)
    is_cn = bool(info.get("cn"))
    paths = local_storage_paths(plat)
    target = paths[0] if paths else ""

    def _norm(p: str) -> str:
        v = os.path.normcase(os.path.normpath(os.path.expanduser(str(p or ""))))
        return v

    if target:
        want = _norm(target)
        try:
            for a in read_local_accounts(platform_id=plat):
                if _norm(a.get("source_file") or "") == want:
                    uid = str(a.get("uid") or "").strip()
                    if uid:
                        return {uid}
        except Exception:
            pass

    if not target or not os.path.isfile(target):
        return set()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return set()
    if not isinstance(data, dict):
        return set()
    val = data.get("iCubeAuthInfo://usertag")
    if isinstance(val, str) and val.strip():
        plain = _icube_decrypt_text(val.strip())
        if plain:
            try:
                val = json.loads(plain.decode("utf-8"))
            except Exception:
                val = None
    if not isinstance(val, dict):
        return set()
    digits: list[tuple[str, str]] = []
    for key, tag in val.items():
        uid = str(key or "").strip()
        if uid.isdigit():
            digits.append((uid, str(tag or "").strip().lower()))
    if not digits:
        return set()
    if is_cn:
        matched = [uid for uid, tag in digits if tag in ("", "cn", "china")]
    else:
        matched = [uid for uid, tag in digits if tag not in ("cn", "china")]
    if not matched and len(digits) == 1:
        matched = [digits[0][0]]
    return {matched[-1]} if matched else set()


def add_with_token(conn, platform_id: str, access_token: str) -> dict:
    """粘贴 access token 新增 TRAE 账号，语义对齐 Cockpit add_trae_account_with_token。"""
    from . import accounts, store

    plat = platform_of(platform_id)
    token = str(access_token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return {"status": "error", "ok": False, "error": "请输入 access token"}
    claims = {}
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(part.encode()).decode("utf-8"))
    except Exception:
        claims = {}
    data_claims = claims.get("data") if isinstance(claims.get("data"), dict) else {}
    uid = str(data_claims.get("id") or claims.get("sub") or claims.get("userId") or "").strip()
    if not uid:
        uid = "token-" + hashlib.sha1(token.encode("utf-8")).hexdigest()[:16]
    exp = _jwt_exp(token)
    origin = _routing_origins({"platform": plat})[0]
    profile_origin = _platform_auth_origins(plat)[0]
    profile: dict = {}
    try:
        profile = _get_user_info(token, profile_origin, plat)
    except Exception:
        profile = {}
    email = str(_pick(profile, [["Result", "NonPlainTextEmail"], ["Result", "Email"],
                                ["Result", "email"], ["data", "email"], ["email"]]) or "")
    name = str(_pick(profile, [["Result", "ScreenName"], ["Result", "Nickname"],
                               ["Result", "Name"], ["data", "nickname"], ["nickname"], ["name"]]) or "")
    auth_raw = {
        "token": token, "accessToken": token, "refreshToken": "", "userId": uid,
        "expiredAt": _iso_from_ts(exp), "host": origin, "loginHost": origin, "platformId": plat,
        "account": {"uid": uid, "username": name or email or uid, "email": email},
    }
    extra = {
        "source": "token", "api_host": origin, "login_host": origin, "usertag": "",
        "trae_auth_raw": auth_raw, "trae_profile_raw": profile,
        "expires_at": exp, "plan_type": "", "plan_reset_at": 0,
    }
    acc = accounts.upsert_account(conn, {
        "platform": plat, "uid": uid, "name": name or email or uid, "email": email,
        "access_token": token, "refresh_token": "", "device_id": "", "machine_id": "",
        "device_key": "", "extra": extra,
    })
    try:
        detail = refresh_account_credits(conn, acc["id"], acc)
        mark_checked = bool(detail.get("checked_in"))
        if mark_checked:
            accounts.mark_checked_in(conn, acc["id"])
    except Exception as exc:
        accounts.update_account(conn, acc["id"], last_error=str(exc)[:300])
    store.touch_account_recency(conn, plat, acc["id"]) if hasattr(store, "touch_account_recency") else None
    latest = accounts.get_account(conn, acc["id"]) or acc
    public = {k: v for k, v in latest.items()
              if k not in ("access_token", "refresh_token", "device_key", "extra")}
    return {"status": "done", "ok": True, "account": public}


def _checkin_headers(acc: dict) -> dict:
    plat = platform_of(acc)
    cn = is_cn_platform(plat)
    region = _account_routing(acc).get("login_region") or ("cn" if cn else "sg")
    origin = "https://www.trae.cn" if cn else "https://www.trae.ai"
    h = {
        "Accept": "application/json, text/plain, */*", "Content-Type": "application/json",
        "Origin": origin, "Referer": origin + "/",
        "User-Agent": UA, "x-app-type": "trae", "x-user-region": region,
        "Authorization": f"Cloud-IDE-JWT {acc['access_token']}",
    }
    h["x-device-id"] = _checkin_device_id(acc)
    cookie = _account_cookie(acc)
    if cookie:
        h["Cookie"] = cookie
    return h


def _valid_checkin_did(value) -> bool:
    text = str(value or "")
    return len(text) == 16 and text.isdigit()


def _checkin_device_id(acc: dict) -> str:
    """签到接口专用的 16 位纯数字 x-device-id（对齐 Cockpit 持久化 did）。

    独立于登录设备号：优先取账号 extra 中已持久化的 checkin_device_id，
    否则按账号稳定派生（同一账号跨进程一致，不会因重启变化）。
    """
    extra = _account_extra(acc)
    stored = str(extra.get("checkin_device_id") or "")
    if _valid_checkin_did(stored):
        return stored
    seed = f"{platform_of(acc)}:{acc.get('uid') or ''}:{acc.get('id') or ''}:trae-checkin-did"
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    num = int.from_bytes(digest[:8], "big")
    return str(1 + num % 9) + str(num % 10**15).zfill(15)


def ensure_checkin_device_id(conn, acc: dict) -> str:
    """生成/复用并持久化签到设备标识（account extra.checkin_device_id）。"""
    did = _checkin_device_id(acc)
    extra = dict(_account_extra(acc))
    if _valid_checkin_did(extra.get("checkin_device_id")):
        return did
    extra["checkin_device_id"] = did
    acc["extra"] = json.dumps(extra, ensure_ascii=False)
    aid = str(acc.get("id") or "")
    if conn is not None and aid:
        try:
            from . import accounts
            accounts.update_account(conn, aid, extra=acc["extra"])
        except Exception:
            pass
    return did


def _code_message(code: int, message: str) -> str:
    if code == 1001:
        return "会话失效，请重新登录"
    if code == 9074:
        return "签到被拒绝（账号风控限制）"
    return f"签到接口返回异常 (code={code}): {message}" if message else f"签到接口返回异常 (code={code})"


class TraeAuthError(RuntimeError):
    """TRAE 登录态已失效（refresh token 无法续期）。"""


def is_auth_error_status(st: dict | None) -> bool:
    st = st or {}
    if st.get("ok"):
        return False
    code = st.get("code")
    msg = str(st.get("message") or "")
    if code in (1001, 4014, "1001", "4014"):
        return True
    from . import cockpit
    if cockpit.is_auth_error(msg):
        return True
    return any(k in msg.lower() for k in ("会话失效", "登录已过期", "登录已失效", "未授权"))


def _account_extra(acc: dict) -> dict:
    raw = (acc or {}).get("extra")
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _is_cockpit_account(acc: dict) -> bool:
    extra = _account_extra(acc)
    return extra.get("source") in ("cockpit", "cockpit_import") or bool(extra.get("cockpit_id"))


def _is_auth_code(value) -> bool:
    return value in (1001, 4014, "1001", "4014")


def _cockpit_record(base: dict) -> dict | None:
    """只读查找与当前账号对应的 Cockpit TRAE 记录。"""
    uid = str(base.get("uid") or "")
    extra = _account_extra(base)
    cockpit_id = str(extra.get("cockpit_id") or "")
    try:
        from . import transfer
        records = transfer.read_cockpit_trae_accounts(force=True)
    except Exception:
        return None
    rec = None
    if cockpit_id:
        rec = next((x for x in records if str(x.get("cockpit_id") or "") == cockpit_id), None)
    if rec is None and uid:
        rec = next((x for x in records if str(x.get("uid") or "") == uid), None)
    return rec if isinstance(rec, dict) else None


def _adopt_cockpit_credentials(acc: dict, base: dict, rec: dict) -> bool:
    """从 Cockpit 导入的 TRAE 账号：采用 Cockpit 里更新的登录态。

    TRAE 的 refresh token 每次轮换后会令旧凭据失效；Cockpit 继续使用同一账号时
    会定期刷新并写回自己的目录。这里只读 Cockpit 已显式导入过的同账号记录，
    不改写 Cockpit 文件，也不用于本地/独立 OAuth 账号。
    """
    if not _is_cockpit_account(base) or not isinstance(rec, dict):
        return False
    from . import accounts, store

    new_access = str(rec.get("access_token") or "")
    new_refresh = str(rec.get("refresh_token") or "")
    old_access = str(base.get("access_token") or "")
    if not new_access or new_access == old_access:
        return False
    old_exp = _jwt_exp(old_access) or int(base.get("expires_at") or 0)
    new_exp = _jwt_exp(new_access) or int(rec.get("expires_at") or 0)
    if new_exp and new_exp <= time.time() + 30:
        return False
    if old_exp and new_exp and new_exp < old_exp:
        return False

    fields = {"access_token": new_access}
    if new_refresh:
        fields["refresh_token"] = new_refresh
    for key in ("device_id", "machine_id", "device_key"):
        if rec.get(key):
            fields[key] = rec.get(key)
    extra = dict(_account_extra(base))
    if isinstance(rec.get("extra"), dict):
        for key in ("trae_auth_raw", "trae_profile_raw", "trae_entitlement_raw",
                    "trae_usage_raw", "trae_server_raw", "trae_usertag_raw"):
            if rec["extra"].get(key) is not None:
                extra[key] = rec["extra"][key]
    fields["extra"] = json.dumps(extra, ensure_ascii=False)
    if new_exp:
        fields["expires_at"] = int(new_exp)
    if rec.get("expires_at"):
        fields["expires_at"] = int(rec["expires_at"])
    if rec.get("refresh_expires_at"):
        fields["refresh_expires_at"] = int(rec["refresh_expires_at"])
    if rec.get("token_type"):
        fields["token_type"] = str(rec["token_type"])
    fields["last_used"] = int(time.time())
    conn = store.connect()
    try:
        accounts.update_account(conn, base["id"], **fields)
    finally:
        conn.close()
    acc.update(fields)
    return True


def _dig_first(obj, keys):
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] not in (None, ""):
                return obj[key]
        for sub in ("Result", "result", "data", "payload"):
            val = obj.get(sub)
            if isinstance(val, dict):
                found = _dig_first(val, keys)
                if found not in (None, ""):
                    return found
        if isinstance(obj.get("Result"), list) and obj["Result"]:
            found = _dig_first(obj["Result"][0], keys)
            if found not in (None, ""):
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _dig_first(item, keys)
            if found not in (None, ""):
                return found
    return None


def _dig_ts(data, keys) -> int:
    raw = _dig_first(data, keys)
    if raw in (None, ""):
        return 0
    try:
        num = float(raw)
        if num > 1e12:
            num = num / 1000.0
        return int(num)
    except (TypeError, ValueError):
        return _parse_iso_ts(raw)


def _runtime_account_record(acc: dict) -> dict | None:
    """从本机客户端 storage.json 读取同 UID 的当前登录态（只读）。"""
    plat = platform_of(acc)
    uid = str(acc.get("uid") or "").strip()
    if not uid:
        return None
    try:
        recs = read_local_accounts(force=True, platform_id=plat)
    except Exception:
        return None
    return next((r for r in recs if str(r.get("uid") or "").strip() == uid), None)


def _apply_runtime_record(acc: dict, base: dict, rec: dict) -> bool:
    new_access = str(rec.get("access_token") or "")
    if not new_access or new_access == str(acc.get("access_token") or ""):
        return False
    new_exp = _jwt_exp(new_access) or int(rec.get("expires_at") or 0)
    if new_exp and new_exp <= time.time() + 30:
        return False
    old_exp = _jwt_exp(str(acc.get("access_token") or "")) or _parse_iso_ts(_account_extra(base).get("expires_at"))
    if old_exp and new_exp and new_exp < old_exp:
        return False
    fields: dict = {"access_token": new_access}
    if rec.get("refresh_token"):
        fields["refresh_token"] = str(rec["refresh_token"])
    extra = dict(_account_extra(base))
    if isinstance(rec.get("extra"), dict):
        for key in ("trae_auth_raw", "trae_profile_raw", "trae_entitlement_raw",
                    "trae_usage_raw", "trae_server_raw", "trae_usertag_raw"):
            if rec["extra"].get(key) is not None:
                extra[key] = rec["extra"][key]
    for key in ("device_id", "machine_id", "device_key"):
        if rec.get(key):
            fields[key] = str(rec[key])
    if rec.get("token_type"):
        fields["token_type"] = str(rec["token_type"])
    rexp = _parse_iso_ts(rec.get("refresh_expires_at")) or _jwt_exp(str(rec.get("refresh_token") or ""))
    if rexp:
        extra["refresh_expires_at"] = int(rexp)
    if new_exp:
        extra["expires_at"] = int(new_exp)
    extra["last_refresh_time"] = int(time.time())
    fields["extra"] = json.dumps(extra, ensure_ascii=False)
    fields["last_used"] = int(time.time())
    fields["expires_at"] = int(new_exp or extra.get("expires_at") or 0)
    if rexp:
        fields["refresh_expires_at"] = int(rexp)
    from . import accounts, store
    conn = store.connect()
    try:
        accounts.update_account(conn, acc["id"], **fields)
    finally:
        conn.close()
    acc.update(fields)
    return True


def _official_exchange_body(acc: dict, refresh_token: str) -> dict | None:
    plat = platform_of(acc)
    info = platform_info(plat)
    extra = _account_extra(acc)
    priv = str(acc.get("device_key") or "").strip()
    if "BEGIN PRIVATE KEY" not in priv and "BEGIN EC PRIVATE KEY" not in priv:
        return None
    try:
        from . import local_crypto
        pub = local_crypto.p256_public_pem_from_private_pem(priv)
    except Exception:
        return None
    client_id = str(_account_routing(acc).get("client_id") or
                    extra.get("client_id") or info["client_id"])
    version = str(extra.get("app_version") or client_info(plat).get("app_version") or APP_VERSION)
    device_type, brand, osver, model = _mac_info()
    device_info = {
        "DeviceID": str(acc.get("device_id") or ""),
        "MachineID": str(acc.get("machine_id") or ""),
        "PlatformCode": "SOLO_PC" if info.get("solo") else "IDE_PC",
        "DeviceType": "PC",
        "DeviceName": os.environ.get("USER") or os.environ.get("USERNAME") or "PC",
        "DeviceModel": str(extra.get("device_model") or model),
        "ClientVersion": version,
        "DevicePublicKey": pub,
        "DeviceBrand": str(extra.get("device_brand") or brand),
        "DeviceCPU": "",
        "OSInfo": str(extra.get("device_type") or device_type),
        "OSVersion": str(extra.get("os_version") or osver),
    }
    nonce = secrets.token_hex(16)
    timestamp = int(time.time())
    message = "\n".join([
        "POST", AUTH_CODE_EXCHANGE, client_id, refresh_token, str(timestamp), nonce,
    ]).encode("utf-8")
    try:
        signature = _p256_sign_der(priv, message)
    except Exception:
        return None
    return {
        "ClientID": client_id,
        "ClientSecret": "",
        "RefreshToken": refresh_token,
        "DeviceInfo": device_info,
        "DeviceProof": {"Signature": signature, "Timestamp": timestamp, "Nonce": nonce},
        "IDEVersion": version,
    }


def _refresh_token(acc: dict, force: bool = False) -> bool:
    """用 refresh_token 换新的 access_token，成功写回数据库。

    对齐 Cockpit 最新实现：优先走带 DeviceProof（P-256 ECDSA）签名的官方
    ExchangeToken，失败后回退旧版 ExchangeToken；运行中客户端同账号凭据优先
    采纳本机最新登录态，避免重复轮换 refresh token。
    """
    if acc.get("_no_token_rotate") or not acc.get("id"):
        return False
    from . import accounts, store

    with _account_token_lock(str(acc["id"])):
        conn = store.connect()
        try:
            latest = accounts.get_account(conn, acc["id"])
        finally:
            conn.close()
        if latest:
            latest_access = str(latest.get("access_token") or "")
            latest_refresh = str(latest.get("refresh_token") or "")
            if not force and latest_access and latest_access != str(acc.get("access_token") or ""):
                exp = _jwt_exp(latest_access)
                if not exp or exp > time.time() + 30:
                    acc["access_token"] = latest_access
                    if latest_refresh:
                        acc["refresh_token"] = latest_refresh
                    if isinstance(latest.get("extra"), str):
                        acc["extra"] = latest["extra"]
                    return True
            if latest_refresh:
                acc["refresh_token"] = latest_refresh

        base = latest or acc
        plat = platform_of(base)
        # 从 Cockpit 显式导入的账号先跟随 Cockpit 的最新登录态；
        # 不自行轮换共享的 refresh token，避免把仍在使用的 Cockpit 登录态顶掉。
        if _is_cockpit_account(base):
            rec = _cockpit_record(base)
            if rec is not None:
                if _adopt_cockpit_credentials(acc, base, rec):
                    return True
                return False

        # 运行中客户端（含本机导入/独立 OAuth 账号）：若本机 storage.json 中同 UID
        # 的登录态更新且仍有效，直接采纳，避免与官方客户端并发轮换 refresh token。
        rec = _runtime_account_record(base)
        if not force and rec is not None and _apply_runtime_record(acc, base, rec):
            return True

        refresh_token = str(acc.get("refresh_token") or "")
        if not refresh_token:
            return False
        info = platform_info(plat)
        extra = _account_extra(base)
        client_id = str(_account_routing(base).get("client_id") or
                        extra.get("client_id") or info["client_id"])
        errors: list[str] = []
        official_body = _official_exchange_body(acc, refresh_token)
        candidates: list[tuple[str, dict]] = []
        if official_body is not None:
            candidates.append((AUTH_CODE_EXCHANGE, official_body))
        legacy_body = {
            "ClientID": client_id,
            "RefreshToken": refresh_token,
            "ClientSecret": "-",
            "UserID": "",
            "refreshToken": refresh_token,
            "refresh_token": refresh_token,
            "token": str(acc.get("access_token") or ""),
        }
        candidates.append((REFRESH_EXCHANGE, legacy_body))
        origins = _routing_origins(base, auth=True)
        cookie = _account_cookie(base)
        proxy = _account_proxy(base)
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        for path, body in candidates:
                for origin in origins:
                    try:
                        if proxy:
                            status, data = _http_json(origin + path, body, headers, proxy=proxy)
                        elif headers:
                            status, data = _http_json(origin + path, body, headers)
                        else:
                            status, data = _http_json(origin + path, body)
                    except Exception as exc:
                        errors.append(str(exc)[:120])
                        continue
                    token = _dig_first(data, ["AccessToken", "accessToken", "access_token", "Token", "token"])
                    if status < 300 and token:
                        new_refresh = _dig_first(data, ["RefreshToken", "refreshToken", "refresh_token"])
                        saved_refresh = str(new_refresh) if new_refresh else refresh_token
                        expires_at = _dig_ts(data, ["TokenExpireAt", "expiresAt", "expiredAt", "expires_at"])
                        refresh_exp = _dig_ts(data, ["RefreshExpireAt", "refreshExpiredAt", "refreshExpiresAt"])
                        extra_new = dict(extra)
                        if expires_at:
                            extra_new["expires_at"] = expires_at
                        if refresh_exp:
                            extra_new["refresh_expires_at"] = refresh_exp
                        else:
                            rexp = (_jwt_exp(saved_refresh) or int(expires_at or 0)
                                    or int(extra_new.get("expires_at") or 0))
                            if rexp:
                                extra_new["refresh_expires_at"] = int(rexp)
                        if not expires_at:
                            exp = _jwt_exp(str(token))
                            if exp:
                                extra_new["expires_at"] = exp
                        extra_new["last_refresh_time"] = int(time.time())
                        exchanged = {
                            **acc, "access_token": str(token),
                            "refresh_token": saved_refresh, "extra": extra_new,
                        }
                        extra_new["trae_auth_raw"] = _merge_auth_raw(exchanged, data)
                        token_type = str(_dig_first(data, ["TokenType", "tokenType", "token_type"]) or "")
                        fields = {
                            "access_token": str(token),
                            "refresh_token": saved_refresh,
                            "extra": json.dumps(extra_new, ensure_ascii=False),
                            "last_used": int(time.time()),
                        }
                        if token_type:
                            fields["token_type"] = token_type
                        if extra_new.get("expires_at"):
                            fields["expires_at"] = int(extra_new["expires_at"])
                        if extra_new.get("refresh_expires_at"):
                            fields["refresh_expires_at"] = int(extra_new["refresh_expires_at"])
                        conn = store.connect()
                        try:
                            accounts.update_account(conn, acc["id"], **fields)
                        finally:
                            conn.close()
                        acc.update(fields)
                        return True
                    errors.append(f"{origin}{path} HTTP {status}")
        return False


def _call_checkin(acc: dict, url: str, retry: bool = True) -> dict:
    if not is_checkin_platform(acc):
        return {"http": 400, "data": {"code": -1, "message": "该 TRAE 平台暂不支持每日签到（仅国内版支持）"}}
    if not acc.get("access_token"):
        if not retry or not _refresh_token(acc):
            return {"http": 401, "data": {}}
        retry = False
    proxy = _account_proxy(acc)
    if proxy:
        status, data = _http_json(url, {"req_source": 1}, _checkin_headers(acc), timeout=30, proxy=proxy)
    else:
        status, data = _http_json(url, {"req_source": 1}, _checkin_headers(acc), timeout=30)
    if status == 401 or data.get("code") == 1001 or data.get("code") == 4014:
        if retry and _refresh_token(acc):
            return _call_checkin(acc, url, retry=False)
    return {"http": status, "data": data if isinstance(data, dict) else {}}


def _checkin_meta(data: dict) -> dict:
    """解析签到详情里与连续签到/奖励相关的补充字段。"""
    out: dict = {}
    raw_time = _dig_first(data, ["last_checkin_time", "lastCheckinTime", "lastCheckinAt"])
    if raw_time not in (None, ""):
        if isinstance(raw_time, str) and not raw_time.strip().isdigit():
            ts = _parse_iso_ts(raw_time)
        else:
            ts = _dig_ts(data, ["last_checkin_time", "lastCheckinTime", "lastCheckinAt"])
            if ts > 10**11:
                ts //= 1000
        if ts:
            out["last_checkin_time"] = int(ts)
    for key, aliases in (
        ("checkin_streak", ("checkin_streak", "checkinStreak", "streak_days", "streakDays")),
        ("streak_bonus_days", ("streak_bonus_days", "streakBonusDays")),
        ("streak_bonus_credit", ("streak_bonus_credit", "streakBonusCredit")),
    ):
        value = _dig_first(data, list(aliases))
        number = _number_or_none(value)
        if number is not None:
            out[key] = int(number)
    reward = _dig_first(data, ["checkin_rewards", "checkinRewards", "rewards"])
    if reward not in (None, "") and not isinstance(reward, bool):
        out["checkin_rewards"] = copy.deepcopy(reward)
    dates = _dig_first(data, ["checkin_dates", "checkinDates"])
    if isinstance(dates, str):
        try:
            dates = json.loads(dates)
        except Exception:
            dates = []
    if isinstance(dates, list):
        out["checkin_dates"] = [str(item) for item in dates if str(item).strip()]
    return out


def get_status(acc: dict) -> dict:
    if not is_checkin_platform(acc):
        return {"ok": False, "code": -1, "unsupported": True, "message": "该 TRAE 平台暂不支持每日签到"}
    res = _call_checkin(acc, CHECKIN_STATUS)
    d = res["data"]
    code = d.get("code", 0)
    if res["http"] >= 300 or code != 0:
        message = (_code_message(code, d.get("message", "")) if code
                   else f"HTTP {res['http']} {d}")
        auth_bad = (res["http"] in (401, 403) or _is_auth_code(code)
                    or is_auth_error_status({"code": code, "message": message}))
        return {"ok": False, "code": code, "auth": auth_bad,
                "status": "invalid" if auth_bad else "failed", "message": message}
    checked_raw = d.get("checked_in") if d.get("checked_in") is not None else d.get("checkedIn", False)
    active_raw = d.get("active") if d.get("active") is not None else d.get("enable", True)
    checked_in = _truthy(checked_raw)
    active = _truthy(active_raw) if active_raw is not None else True
    result = {"ok": True, "checked_in": checked_in,
              "credits": int(d.get("credits") or 0),
              "extra_credits": int(d.get("extra_credits") or 0),
              "active": active,
              "enable": _truthy(d.get("enable")) if d.get("enable") is not None else active}
    result.update(_checkin_meta(d))
    return result


def claim(acc: dict) -> dict:
    """返回 {status: success|already_checked|inactive|invalid|failed, message, credits}"""
    if not is_checkin_platform(acc):
        return {"status": "failed", "message": "该 TRAE 平台暂不支持每日签到（仅国内版支持）",
                "unsupported": True}
    initial = get_status(acc)
    if not initial.get("ok"):
        return {"status": "invalid" if initial.get("auth") else "failed",
                "auth": bool(initial.get("auth")),
                "message": initial.get("message") or "签到状态检查失败"}
    initial_detail = {key: value for key, value in initial.items() if key not in ("ok", "checked_in")}
    if initial.get("checked_in"):
        return {**initial_detail, "status": "already_checked",
                "message": "今日已签到", "credits": initial.get("credits")}
    if initial.get("active") is False:
        return {**initial_detail, "status": "inactive", "active": False,
                "message": "签到活动不可用", "credits": initial.get("credits")}
    res = _call_checkin(acc, CHECKIN_CLAIM)
    d = res["data"]
    code = d.get("code", 0)
    message = _code_message(code, d.get("message", "")) if code else str(d.get("message") or "")
    auth_bad = res["http"] in (401, 403) or code in (1001, 4014) or is_auth_error_status(
        {"code": code, "message": message}
    )
    if res["http"] >= 300:
        return {"status": "invalid" if auth_bad else "failed", "auth": auth_bad,
                "message": message or f"HTTP {res['http']}: {str(d)[:160]}"}
    if code == 9095:
        st = get_status(acc)
        result = {"status": "already_checked", "message": "今日已签到",
                  "credits": st.get("credits") if st.get("ok") else None}
        if st.get("ok"):
            result.update({key: value for key, value in st.items() if key not in ("ok", "checked_in")})
        return result
    if code != 0:
        # 对齐 Cockpit：领取报错但服务端可能已入账，复查一次状态兜底。
        if not auth_bad:
            st = get_status(acc)
            if st.get("ok") and st.get("checked_in"):
                result = {"status": "already_checked", "message": "今日已签到",
                          "credits": st.get("credits")}
                result.update({key: value for key, value in st.items()
                               if key not in ("ok", "checked_in")})
                return result
        return {"status": "invalid" if auth_bad else "failed", "auth": auth_bad,
                "message": message or "签到失败"}
    st = get_status(acc)
    credits = st.get("credits") if st.get("ok") else None
    msg = f"签到成功 · 共 {credits} 积分" if credits is not None else "签到成功"
    result = {"status": "success", "active": True, "message": msg, "credits": credits}
    result.update(_checkin_meta(d))
    if st.get("ok"):
        result.update({key: value for key, value in st.items() if key not in ("ok", "checked_in")})
    return result

# ---------- 积分余额 / 明细 ----------

PAY_STATUS = "https://api.trae.cn/trae/api/v1/pay/ide_user_pay_status"
ENT_USAGE = "https://api.trae.cn/trae/api/v1/pay/ide_user_ent_usage"

PLAN_LABEL = {
    "free": "免费版", "免费": "免费版", "免费版": "免费版",
    "pro": "Pro", "pro+": "Pro+", "lite": "Lite", "ultra": "Ultra",
    "trial": "Pro", "cnexpress": "CNExpress", "enterprise": "企业版", "team": "团队版",
}
# 对齐 Cockpit src/types/trae.ts 的 TRAE_PRODUCT_TYPE
TRAE_PRODUCT_TYPE = {
    "FREE": 0, "PRO": 1, "PACKAGE": 2, "PROMO_CODE": 3, "PRO_PLUS": 4,
    "PRO_PLUS_PACK": 5, "ULTRA": 6, "PAY_GO": 7, "LITE": 8, "TRIAL": 9,
    "CN_EXPRESS": 100,
}
TRAE_PLAN_ORDER_CN = (100, 6, 5, 4, 1, 9, 8, 0)
TRAE_PLAN_ORDER = (6, 4, 1, 9, 8, 0)


def _trae_pack_product_type(pack: dict) -> int | None:
    if not isinstance(pack, dict):
        return None
    base = pack.get("entitlement_base_info") if isinstance(pack.get("entitlement_base_info"), dict) else {}
    raw = base.get("product_type") if base.get("product_type") is not None else pack.get("product_type")
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def _trae_identity_from_product_type(pt: int | None) -> str:
    return {
        TRAE_PRODUCT_TYPE["CN_EXPRESS"]: "CNExpress",
        TRAE_PRODUCT_TYPE["ULTRA"]: "Ultra",
        TRAE_PRODUCT_TYPE["PRO_PLUS"]: "Pro+",
        TRAE_PRODUCT_TYPE["PRO_PLUS_PACK"]: "Pro+",
        TRAE_PRODUCT_TYPE["PRO"]: "Pro",
        TRAE_PRODUCT_TYPE["TRIAL"]: "Pro",
        TRAE_PRODUCT_TYPE["LITE"]: "Lite",
        TRAE_PRODUCT_TYPE["FREE"]: "Free",
    }.get(pt)


def _trae_plan_from_usage(usage: dict, prefer_cn: bool = True) -> str:
    """参考 Cockpit getUsageStatusFromPackList：按有效权益包 product_type 选套餐标识。"""
    packs = _usage_packs(usage) if isinstance(usage, dict) else None
    if not isinstance(packs, list) or not packs:
        return ""
    by_type: dict[int, dict] = {}
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        pt = _trae_pack_product_type(pack)
        if pt == TRAE_PRODUCT_TYPE["PROMO_CODE"]:
            continue
        if pt is not None and pt not in by_type:
            by_type[pt] = pack
    order = TRAE_PLAN_ORDER_CN if prefer_cn else TRAE_PLAN_ORDER
    selected_type = None
    selected_pack = None
    for pt in order:
        if pt in by_type:
            selected_type, selected_pack = pt, by_type[pt]
            break
    if selected_pack is not None:
        if prefer_cn:
            desc = str(selected_pack.get("display_desc") or "").strip()
            if desc:
                return desc
        ident = _trae_identity_from_product_type(selected_type)
        if ident:
            return ident
    return "Free"


ENT_USAGE_V2 = "https://api.trae.cn/trae/api/v2/pay/ide_user_ent_usage"
PAY_STATUS_V2 = "https://api.trae.cn/trae/api/v2/pay/ide_user_pay_status"
ENT_USAGE_V1 = "https://api.trae.cn/trae/api/v1/pay/ide_user_ent_usage"
PAY_STATUS_V1 = "https://api.trae.cn/trae/api/v1/pay/ide_user_pay_status"


def _pay_urls(acc: dict, kind: str) -> tuple[str, str]:
    """返回 (v1 URL, v2 URL)。CN 走 api.trae.cn；国际走对应区域 API 域名。"""
    plat = platform_of(acc)
    origins = _routing_origins(acc)
    base = origins[0] if origins else (
        "https://api.trae.cn" if is_cn_platform(plat) else "https://grow-normal.trae.ai"
    )
    name = "ide_user_ent_usage" if kind == "usage" else "ide_user_pay_status"
    return f"{base}/trae/api/v1/pay/{name}", f"{base}/trae/api/v2/pay/{name}"


def _pay_call(acc: dict, kind: str, *, body_v1: dict, body_v2: dict) -> dict:
    """优先调用 Cockpit 当前使用的 v1 接口，404/405 时兼容回退 v2；按区域候选域名依次尝试。"""
    name = "ide_user_ent_usage" if kind == "usage" else "ide_user_pay_status"
    bases: list[str] = []
    for origin in _routing_origins(acc):
        base = str(origin or "").rstrip("/")
        if base and base not in bases:
            bases.append(base)
    if not bases:
        url_v1, url_v2 = _pay_urls(acc, kind)
        bases = [url_v1.split("/trae/api/")[0]]
    last: dict = {"__error__": "http", "__status__": 0, "__message__": "额度接口请求失败"}
    auth_result: dict | None = None
    refresh_allowed = True

    def _try(url: str, body: dict) -> dict:
        nonlocal refresh_allowed
        tokens_before = (acc.get("access_token"), acc.get("refresh_token"))
        try:
            res = _v2_pay(acc, url, body, retry=refresh_allowed)
        except Exception as exc:
            res = {"__error__": "network", "__status__": 0,
                   "__message__": f"额度接口请求失败：{str(exc)[:120]}"}
        tokens_after = (acc.get("access_token"), acc.get("refresh_token"))
        if tokens_after != tokens_before or (
                isinstance(res, dict) and res.get("__error__") == "auth"):
            refresh_allowed = False
        return res

    for base in bases:
        res = _try(f"{base}/trae/api/v1/pay/{name}", body_v1)
        if not (isinstance(res, dict) and res.get("__error__")):
            return res
        if res.get("__error__") == "auth":
            auth_result = auth_result or res
        last = res
    for base in bases:
        res = _try(f"{base}/trae/api/v2/pay/{name}", body_v2)
        if not (isinstance(res, dict) and res.get("__error__")):
            return res
        if res.get("__error__") == "auth":
            auth_result = auth_result or res
        last = res
    return auth_result or last


def _v2_pay(acc: dict, url: str, body: dict, retry: bool = True) -> dict:
    """v2 支付接口：POST JSON，401 / 1001 时刷新 token 重试一次。

    失败时返回带 __error__ 的内部结果，方便上层把账号标记为登录失效，
    避免把空响应误当成「0 积分」写回额度缓存。
    """
    if not acc.get("access_token"):
        if not retry or not _refresh_token(acc):
            return {"__error__": "auth", "__message__": "登录已失效，请重新登录"}
        retry = False
    proxy = _account_proxy(acc)
    try:
        if proxy:
            status, data = _http_json(url, body, _checkin_headers(acc), timeout=25, proxy=proxy)
        else:
            status, data = _http_json(url, body, _checkin_headers(acc), timeout=25)
    except Exception as exc:
        return {"__error__": "network", "__status__": 0,
                "__message__": f"额度接口请求失败：{str(exc)[:120]}"}
    if not isinstance(data, dict):
        data = {}
    if status < 300 and set(data.keys()) == {"_raw"}:
        return {"__error__": "http", "__status__": status,
                "__message__": "响应不是有效 JSON"}
    auth_code = _is_auth_code(data.get("code"))
    auth_status = status == 401 or (status == 403 and auth_code)
    if auth_status or auth_code:
        if retry and _refresh_token(acc):
            return _v2_pay(acc, url, body, retry=False)
    if auth_status or auth_code:
        return {"__error__": "auth", "__status__": status,
                "__message__": str(data.get("message") or "登录已失效，请重新登录")[:200]}
    if status >= 300:
        return {"__error__": "http", "__status__": status,
                "__message__": str(data.get("message") or data.get("_raw")
                                    or f"HTTP {status}")[:200]}
    return data


def _auth_get_json(acc: dict, url: str, retry: bool = True) -> dict:
    h = _checkin_headers(acc)
    h.pop("Content-Type", None)
    req = urllib.request.Request(url, headers=h, method="GET")
    status, raw = 0, ""
    try:
        proxy = _account_proxy(acc)
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
                urllib.request.HTTPSHandler(context=_ssl_ctx()),
            )
            response = opener.open(req, timeout=20)
        else:
            response = urllib.request.urlopen(req, timeout=20, context=_ssl_ctx())
        with response as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {}
    if (status == 401 or (isinstance(data, dict) and _is_auth_code(data.get("code")))) and retry and _refresh_token(acc):
        return _auth_get_json(acc, url, retry=False)
    return data if isinstance(data, dict) else {}


def _fmt_ts(ts, fmt: str = "%Y-%m-%d") -> str | None:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts).strftime(fmt)


def _num(v):
    """JSON 数字归一：整数值输出 int，小数保留两位。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    if f != f:  # NaN
        return 0
    return int(f) if f == int(f) else round(f, 2)


# 套餐类（会员积分）包类型，与 cockpit TRAE_CN_CREDIT_PLAN_PRODUCT_TYPES 对齐；
# 其余（签到奖励 / 每月赠送 / 活动赠送等，product_type=2）统一归到「奖励积分」。
_PLAN_PRODUCT_TYPES = {0, 1, 4, 6, 8, 9, 100}


def _pack_quota(pack: dict) -> dict:
    base = pack.get("entitlement_base_info") or {}
    extra = base.get("product_extra") or {}
    sub = (extra.get("subscription_extra") or {}).get("quota") or {}
    pkg = (extra.get("package_extra") or {}).get("quota") or {}
    q = base.get("quota") or {}
    return q or sub or pkg or pack.get("quota") or {}


def _aggregate(items: list[dict]) -> dict:
    unlimited = any(i.get("unlimited") for i in items)
    total = sum(i["total"] for i in items if not i.get("unlimited"))
    remain = sum(i["remaining"] for i in items if not i.get("unlimited"))
    used = sum(i["used"] for i in items if not i.get("unlimited"))
    pct = round(min(100, max(0, used / total * 100)), 1) if total > 0 and not unlimited else 0
    return {"total": total, "remaining": remain, "used": _num(used), "used_percent": pct,
            "unlimited": unlimited}


def earliest_expiry(detail: dict) -> str | None:
    """返回仍有余量且未过期的最早到期日期（YYYY-MM-DD），与前端「最近到期」口径一致。"""
    today = date.today()
    best_d = None
    best_s = None
    for group in (detail or {}).get("groups") or []:
        for item in group.get("items") or []:
            if not isinstance(item, dict) or item.get("unlimited"):
                continue
            try:
                rem = float(item.get("remaining") or 0)
            except (TypeError, ValueError):
                continue
            if rem <= 0:
                continue
            raw = str(item.get("expire_at") or "").strip()
            if len(raw) < 10:
                continue
            try:
                d = date.fromisoformat(raw[:10])
            except ValueError:
                continue
            if d < today:
                continue
            if best_d is None or d < best_d:
                best_d, best_s = d, raw[:10]
    return best_s


def _usage_root_records(raw) -> list[dict]:
    root = raw if isinstance(raw, dict) else {}
    if not root:
        return []
    out = []
    for value in (root, root.get("data"), root.get("Result"), root.get("result"),
                  root.get("payload"), root.get("user_current_entitlement_list"),
                  root.get("ide_user_ent_usage")):
        if isinstance(value, dict) and value not in out:
            out.append(value)
    return out


def _usage_packs(raw) -> list[dict]:
    for root in _usage_root_records(raw):
        value = root.get("user_entitlement_pack_list")
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _visible_active_pack(pack: dict) -> bool:
    if _truthy(pack.get("is_hide")):
        return False
    status = _number_or_none(pack.get("status"))
    if status is None:
        status = _number_or_none(pack.get("entitlement_status"))
    return status is None or status == 1


def _number_or_none(value):
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number == int(number) else number


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def _unix_seconds(value) -> int | None:
    number = _number_or_none(value)
    if number is None or number <= 0:
        return None
    if number > 10_000_000_000:
        number /= 1000
    return int(round(number))


def _pack_product_type(pack: dict) -> int | None:
    return _trae_pack_product_type(pack)


def _trae_usage_model(usage: dict, pay: dict, prefer_cn: bool, *,
                      extra: dict | None = None, plan_reset_at: int = 0) -> dict:
    """对齐 Cockpit getTraeUsage：USD / fast request / credits 与套餐细节。"""
    usage_roots = _usage_root_records(usage)
    api_codes = [_number_or_none(root.get("code")) for root in usage_roots]
    usage_valid = not any(code is not None and code != 0 for code in api_codes)
    all_packs = _usage_packs(usage) if usage_valid else []
    packs = [pack for pack in all_packs
             if _pack_product_type(pack) != TRAE_PRODUCT_TYPE["PROMO_CODE"]]
    usage_from_packs = bool(packs)
    by_type = {}
    for pack in packs:
        product_type = _pack_product_type(pack)
        if product_type is not None and product_type not in by_type:
            by_type[product_type] = pack
    order = (TRAE_PRODUCT_TYPE["CN_EXPRESS"], TRAE_PRODUCT_TYPE["ULTRA"],
             TRAE_PRODUCT_TYPE["PRO_PLUS_PACK"], TRAE_PRODUCT_TYPE["PRO_PLUS"],
             TRAE_PRODUCT_TYPE["PRO"], TRAE_PRODUCT_TYPE["TRIAL"],
             TRAE_PRODUCT_TYPE["LITE"], TRAE_PRODUCT_TYPE["FREE"]) if prefer_cn else (
             TRAE_PRODUCT_TYPE["ULTRA"], TRAE_PRODUCT_TYPE["PRO_PLUS"],
             TRAE_PRODUCT_TYPE["PRO"], TRAE_PRODUCT_TYPE["TRIAL"],
             TRAE_PRODUCT_TYPE["LITE"], TRAE_PRODUCT_TYPE["FREE"])
    selected = next((by_type[item] for item in order if item in by_type), None)
    selected_type = (_pack_product_type(selected) if selected
                     else TRAE_PRODUCT_TYPE["FREE"] if usage_from_packs else None)
    quota = _pack_quota(selected or {})
    pack_usage = (selected or {}).get("usage")
    pack_usage = pack_usage if isinstance(pack_usage, dict) else {}
    basic_quota = _number_or_none(quota.get("basic_usage_limit"))
    if basic_quota is not None and basic_quota < 0:
        basic_quota = None
    bonus_quota = _number_or_none(quota.get("bonus_usage_limit"))
    if bonus_quota is not None and bonus_quota < 0:
        bonus_quota = None
    basic_usage = _number_or_none(pack_usage.get("basic_usage_amount")) or 0
    bonus_usage = _number_or_none(pack_usage.get("bonus_usage_amount")) or 0
    base = (selected or {}).get("entitlement_base_info")
    base = base if isinstance(base, dict) else {}
    product_extra = base.get("product_extra") if isinstance(base.get("product_extra"), dict) else {}
    sub_extra = product_extra.get("subscription_extra") or {}
    sub_extra = sub_extra if isinstance(sub_extra, dict) else {}
    end_time = _number_or_none(base.get("end_time"))
    reset_at = (_unix_seconds(end_time + 1)
                if end_time is not None and end_time > 0 else None)
    next_reset_days = None
    if end_time and end_time > 0:
        next_reset_days = max(0, int((end_time - time.time()) // 86400))

    # 参考 Cockpit getFastRequestUsage：快请求统计基于全部可见活动包，不排除 promo 包
    fast_request_packs = [pack for pack in all_packs if _visible_active_pack(pack)]
    fast_limits = []
    fast_used = 0.0
    fast_evidence = False
    for pack in fast_request_packs:
        pquota = _pack_quota(pack)
        pusage = pack.get("usage") if isinstance(pack.get("usage"), dict) else {}
        if "premium_model_fast_request_limit" in pquota:
            value = _number_or_none(pquota.get("premium_model_fast_request_limit"))
            if value is not None:
                fast_limits.append(value)
            fast_evidence = True
        if "premium_model_fast_amount" in pusage:
            fast_used += _number_or_none(pusage.get("premium_model_fast_amount")) or 0
            fast_evidence = True
    dashboard_payload = any(
        str(root.get("_cockpit_source") or "") == "user_current_entitlement_list"
        and isinstance(root.get("user_entitlement_pack_list"), list)
        for root in usage_roots
    ) or (
        isinstance(usage.get("user_current_entitlement_list"), dict)
        and isinstance(
            usage["user_current_entitlement_list"].get("user_entitlement_pack_list"),
            list,
        )
    )
    has_fast_usage = (prefer_cn and usage_from_packs and bool(fast_request_packs)
                      and (dashboard_payload or fast_evidence))
    fast_limit = -1 if -1 in fast_limits else int(sum(fast_limits))
    fast_available = (-1 if fast_limit == -1 else
                      max(0, int(fast_limit - fast_used)))
    fast_used_num = (int(fast_used) if float(fast_used).is_integer()
                     else round(fast_used, 2))

    credits_evidence = usage_valid and any(
        _truthy(root.get("is_credits_billing")) for root in usage_roots)
    credits_used = credits_limit = credits_remaining = None
    credits_unlimited = False
    if credits_evidence:
        used_total = 0
        limit_total = 0
        remaining_total = 0
        known = False
        for pack in all_packs:
            cap = _number_or_none(_pack_quota(pack).get("credits_limit"))
            spent = _number_or_none(
                (pack.get("usage") or {}).get("credits_amount")) or 0
            if cap == -1:
                known = True
                credits_unlimited = True
            elif cap is not None and cap > 0:
                known = True
                limit_total += cap
                remaining_total += max(cap - spent, 0)
            if cap is not None and cap != 0:
                used_total += spent
        credits_used = _num(used_total) if known else None
        if known and not credits_unlimited:
            credits_limit = _num(limit_total)
            credits_remaining = _num(remaining_total)

    if credits_evidence:
        usage_model = "credits"
        used_percent = (max(0.0, min(100.0,
            (credits_used or 0) / credits_limit * 100))
            if credits_limit and credits_limit > 0 and credits_used is not None else None)
    elif has_fast_usage:
        usage_model = "fast_request"
        used_percent = (0 if fast_limit == -1 else
                        max(0, min(100, round(fast_used / fast_limit * 100)))
                        if fast_limit and fast_limit > 0 else None)
    elif prefer_cn and (not usage_from_packs
                        or basic_quota is None or basic_quota <= 0):
        usage_model = "unknown"
        used_percent = None
    elif usage_from_packs and basic_quota is not None and basic_quota > 0:
        usage_model = "usd"
        used_percent = max(0, min(100, round(basic_usage / basic_quota * 100)))
    elif usage_from_packs and not prefer_cn:
        usage_model = "usd"
        used_percent = 0
    else:
        usage_model = "usd"
        used_percent = None

    consuming = TRAE_PRODUCT_TYPE["FREE"]
    for pack in packs:
        pack_usage_obj = pack.get("usage") if isinstance(pack.get("usage"), dict) else {}
        if _truthy(pack_usage_obj.get("is_flash_consuming")):
            consuming = _pack_product_type(pack) or consuming
            break

    def _pack_exhausted(pack: dict, with_bonus: bool) -> bool:
        pquota = _pack_quota(pack)
        pusage = pack.get("usage") if isinstance(pack.get("usage"), dict) else {}
        limit = _number_or_none(pquota.get("basic_usage_limit"))
        used = _number_or_none(pusage.get("basic_usage_amount"))
        if limit is None or limit < 0 or used is None or used < limit:
            return False
        if not with_bonus:
            return True
        bonus_limit = _number_or_none(pquota.get("bonus_usage_limit"))
        if bonus_limit is None or bonus_limit < 0:
            return False
        return (_number_or_none(pusage.get("bonus_usage_amount")) or 0) >= bonus_limit

    exhausted_types = {0, 1, 2, 4, 6, 8, 9}
    bonus_types = {0, 1, 4, 6, 8, 9}
    exhausted_packs = [pack for pack in packs if _pack_product_type(pack) in exhausted_types]
    usage_exhausted = usage_from_packs and bool(exhausted_packs) and all(
        _pack_exhausted(pack, _pack_product_type(pack) in bonus_types)
        for pack in exhausted_packs
    )
    if usage_model == "fast_request":
        usage_exhausted = has_fast_usage and fast_limit != -1 and fast_available == 0
    elif usage_model == "credits":
        usage_exhausted = (not credits_unlimited and credits_remaining == 0)
    elif not usage_from_packs:
        usage_exhausted = False

    extra = extra or {}
    entitlement_raw = (extra.get("trae_entitlement_raw")
                       if isinstance(extra.get("trae_entitlement_raw"), dict) else {})
    server_raw = (extra.get("trae_server_raw")
                  if isinstance(extra.get("trae_server_raw"), dict) else {})
    sources = [entitlement_raw, server_raw, pay]
    fast_per = _number_or_none(_dig_first(sources, ["fast_request_per", "fastRequestPer"]))
    can_express = _number_or_none(
        _dig_first(sources, ["can_get_express_status", "canGetExpressStatus"]))
    solo_limit = _number_or_none(_dig_first(sources, ["solo_agent_parallel_limit"]))
    has_solo = any(_truthy(_dig_first(sources, [key])) for key in (
        "enable_solo_agent", "enable_solo_builder", "enable_solo_coder",
        "enable_solo_lite", "enable_solo_web",
    ))
    if not prefer_cn:
        fast_per = can_express = solo_limit = None
        has_solo = False
    if usage_model == "credits":
        fast_per = can_express = solo_limit = None
        has_solo = False

    identity = (_trae_identity_from_product_type(selected_type)
                or str((selected or {}).get("display_desc") or "").strip()
                or ("" if usage_from_packs else str(
                    _dig_first([entitlement_raw, server_raw, pay],
                               ["user_pay_identity_str", "identityStr"]) or ""
                ) or str(extra.get("plan_type") or "").strip()
                or "Free"))
    if prefer_cn and selected and selected.get("display_desc"):
        identity = str(selected.get("display_desc")).strip() or identity
    pay_go = by_type.get(TRAE_PRODUCT_TYPE["PAY_GO"])
    status = _number_or_none(selected.get("status")) if selected else None
    period_type = (_number_or_none(sub_extra.get("period_type"))
                   if selected else None)
    has_package = (TRAE_PRODUCT_TYPE["PACKAGE"] in by_type
                   or TRAE_PRODUCT_TYPE["PRO_PLUS_PACK"] in by_type)
    reset_at = reset_at or _unix_seconds(plan_reset_at)
    return {
        "usage_model": usage_model,
        "used_percent": used_percent,
        "spent_usd": (None if not usage_from_packs
                      or usage_model in ("fast_request", "credits")
                      else basic_usage),
        "total_usd": (None if not usage_from_packs
                      or usage_model in ("fast_request", "credits")
                      else basic_quota),
        "hourly_percentage": _number_or_none(_dig_first(usage_roots, ["hourly_percentage"])) or 0,
        "weekly_percentage": _number_or_none(_dig_first(usage_roots, ["weekly_percentage"])) or 0,
        "hourly_reset_time": _dig_ts(usage, ["hourly_reset_time", "hourlyResetTime"]),
        "weekly_reset_time": _dig_ts(usage, ["weekly_reset_time", "weeklyResetTime"]),
        "reset_at": reset_at,
        "basic_quota": basic_quota if usage_from_packs else None,
        "basic_usage": basic_usage if usage_from_packs else None,
        "bonus_quota": bonus_quota if usage_from_packs else None,
        "bonus_usage": bonus_usage if usage_from_packs else None,
        "next_billing_at": _unix_seconds(
            _dig_first(selected or {}, ["next_billing_time"])),
        "next_reset_days": next_reset_days,
        "is_active": None if selected is None else status == 1,
        "is_canceled": None if selected is None else status == 3,
        "is_billed_yearly": None if selected is None else period_type == 2,
        "identity_str": identity,
        "consuming_product_type": consuming,
        "has_package": has_package if usage_from_packs else has_solo,
        "pay_as_you_go_open": (None if usage_model == "credits"
                               else (pay_go is not None) if usage_from_packs
                               else False),
        "pay_as_you_go_usd": (None if usage_model == "credits" else
                              (_number_or_none(((pay_go or {}).get("usage") or {})
                                               .get("pay_go_amount")) or 0)
                              if usage_from_packs else None),
        "usage_exhausted": usage_exhausted,
        "fast_request_available": fast_available if has_fast_usage else None,
        "fast_request_limit": fast_limit if has_fast_usage else None,
        "fast_request_used": fast_used_num if has_fast_usage else None,
        "fast_request_per_month": fast_per,
        "can_get_express_status": can_express,
        "solo_parallel_limit": solo_limit,
        "has_solo_package": (False if usage_model == "credits" else
                             has_solo or (has_package if usage_from_packs else False)),
        "credits_used": credits_used,
        "credits_limit": credits_limit,
        "credits_remaining": credits_remaining,
        "credits_unlimited": credits_unlimited if credits_evidence else None,
    }


def _check_login_verdict(data: dict) -> bool | None:
    if not isinstance(data, dict) or not data:
        return None
    result = data.get("Result") if isinstance(data.get("Result"), dict) else {}
    is_login = result.get("IsLogin", result.get("isLogin"))
    if is_login is not None and not _truthy(is_login):
        return False
    error = data.get("ResponseMetadata", {}).get("Error") if isinstance(data.get("ResponseMetadata"), dict) else {}
    code = str((error or {}).get("Code") or data.get("code") or "")
    if code in ("20324", "20101", "20315", "20125", "20126"):
        return False
    if is_login is not None:
        return True
    return None


def _post_refresh_profile(acc: dict) -> dict:
    """补拉 GetUserInfo / CheckLogin，并按账号快照合并，避免覆盖并发新凭据和新额度。"""
    from . import accounts, store
    plat = platform_of(acc)
    extra = _account_extra(acc)
    access = str(acc.get("access_token") or "")
    if not access:
        return {}
    version = str(extra.get("app_version") or client_info(plat).get("app_version") or APP_VERSION)
    headers = {
        "Authorization": f"Bearer {access}",
        "x-cloudide-token": access,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": UA,
    }
    cookie = _account_cookie(acc)
    if cookie:
        headers["Cookie"] = cookie
    proxy = _account_proxy(acc)
    patch_extra: dict = {}
    name = email = ""
    origins = _routing_origins(acc, auth=True)
    for origin in origins:
        try:
            if proxy:
                status, data = _http_json(origin + USER_INFO_PATH, {}, headers, timeout=12, proxy=proxy)
            else:
                status, data = _http_json(origin + USER_INFO_PATH, {}, headers, timeout=12)
        except Exception:
            continue
        if status < 300 and isinstance(data, dict) and data:
            patch_extra["trae_profile_raw"] = data
            name = str(_pick(data, [["Result", "ScreenName"], ["Result", "Nickname"], ["Result", "nickname"],
                                    ["Result", "Name"], ["result", "nickname"], ["result", "name"],
                                    ["data", "nickname"], ["data", "name"], ["nickname"], ["name"]]) or "").strip()
            email = str(_pick(data, [["Result", "NonPlainTextEmail"], ["Result", "Email"], ["Result", "email"],
                                     ["NonPlainTextEmail"], ["result", "email"], ["data", "email"],
                                     ["data", "user", "email"], ["email"]]) or "").strip()
            break
    for origin in origins:
        try:
            if proxy:
                status, data = _http_json(origin + CHECK_LOGIN_PATH, {"IDEVersion": version},
                                          headers, timeout=12, proxy=proxy)
            else:
                status, data = _http_json(origin + CHECK_LOGIN_PATH, {"IDEVersion": version},
                                          headers, timeout=12)
        except Exception:
            continue
        if status < 300 and isinstance(data, dict) and data:
            patch_extra["trae_server_raw"] = data
            login_status = str(_pick(data, [["Result", "status"], ["status"], ["loginStatus"],
                                            ["authStatus"], ["result"]]) or "").strip()
            if login_status:
                patch_extra["login_status"] = login_status
            reason = str(_pick(data, [["Result", "statusReason"], ["statusReason"],
                                      ["status_reason"], ["message"]]) or "").strip()
            if reason:
                patch_extra["status_reason"] = reason
            patch_extra["_login_valid"] = _check_login_verdict(data)
            break
    fields: dict = {}
    if name and name != acc.get("name"):
        fields["name"] = name
    if email and email.lower() not in ("unknown", "none", "null") and email != acc.get("email"):
        fields["email"] = email
    if "status_reason" in patch_extra:
        fields["status_reason"] = patch_extra["status_reason"]
    if patch_extra.get("_login_valid") is False:
        fields["status"] = "invalid"
        fields.setdefault("status_reason", "登录状态校验失败，请重新登录")
    has_snapshot = any(not str(key).startswith("_") for key in patch_extra)
    if (fields or has_snapshot) and acc.get("id"):
        with _account_metadata_lock(str(acc["id"])):
            conn = store.connect()
            try:
                current = accounts.get_account(conn, acc["id"])
                if current and current.get("access_token") == acc.get("access_token") and current.get("uid") == acc.get("uid"):
                    current_extra = dict(_account_extra(current))
                    current_extra.update({key: value for key, value in patch_extra.items()
                                          if not str(key).startswith("_")})
                    fields["extra"] = json.dumps(current_extra, ensure_ascii=False)
                    fields["last_used"] = int(time.time())
                    accounts.update_account(conn, acc["id"], **fields)
                    acc.update(fields)
                elif current:
                    patch_extra["_merge_skipped"] = True
            finally:
                conn.close()
    if patch_extra.get("_merge_skipped"):
        return {"_merge_skipped": True}
    return patch_extra


def should_refresh_for_launch(acc: dict) -> bool:
    """Cockpit 官方刷新窗口：24 小时内到期，或已过 token 生命周期的后 2/3。"""
    access = str(acc.get("access_token") or "")
    if not access:
        return False
    extra = _account_extra(acc)
    roots = _routing_roots(extra)
    exp = (int(acc.get("expires_at") or 0)
           or _parse_iso_ts(_dig_first(roots, ["expiredAt", "expiresAt", "TokenExpireAt"]))
           or _jwt_exp(access))
    if not exp:
        return True
    now = time.time()
    remaining = exp - now
    if remaining <= 24 * 3600:
        return True
    released = _parse_iso_ts(_dig_first(
        roots, ["tokenReleaseAt", "TokenReleaseAt"]))
    if released and exp > released:
        return (exp - released) / 3 > remaining
    return False


def prepare_credentials_for_launch(acc: dict) -> bool:
    """只在实际需要时轮换凭据；资料和额度留给启动后异步刷新。"""
    if not should_refresh_for_launch(acc):
        return False
    try:
        from . import instances
        if str(acc.get("id") or "") in instances.trae_running_bound_accounts():
            return False
    except Exception:
        pass
    return bool(_refresh_token(acc))


def _idle_bound_storage(acc_id: str, storage_path: str) -> bool:
    try:
        from . import instances
        contexts = instances.trae_bound_account_contexts()
    except Exception:
        return False
    want = os.path.normcase(os.path.abspath(os.path.expanduser(storage_path)))
    for item in contexts:
        path = os.path.normcase(os.path.abspath(os.path.expanduser(item.get("storage_path") or "")))
        if item.get("account_id") == acc_id and path == want:
            return not bool(item.get("running"))
    return False


def _repair_idle_storage(acc: dict, storage_path: str) -> bool:
    if not acc.get("id") or not storage_path or not _idle_bound_storage(str(acc["id"]), storage_path):
        return False
    try:
        plat = platform_of(acc)
        default_storage = os.path.normcase(os.path.abspath(local_storage_paths(plat)[0]))
        if os.path.normcase(os.path.abspath(storage_path)) == default_storage:
            from . import trae_switch
            if trae_switch._running_pids(None, plat):
                return False
    except Exception:
        pass
    try:
        with open(storage_path, "rb") as fh:
            storage_hash = hashlib.sha256(fh.read()).digest()
    except OSError:
        return False
    if not _refresh_token(acc, force=True):
        return False
    latest = None
    try:
        from . import accounts, store, trae_switch
        conn = store.connect()
        try:
            latest = accounts.get_account(conn, acc["id"]) or acc
        finally:
            conn.close()
        if not _idle_bound_storage(str(acc["id"]), storage_path):
            return False
        try:
            with open(storage_path, "rb") as fh:
                if hashlib.sha256(fh.read()).digest() != storage_hash:
                    return False
        except OSError:
            return False
        config_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(storage_path))))
        trae_switch.inject_account(latest, config_dir, platform_of(latest))
        return True
    except Exception:
        return False


def refresh_account_metadata(acc_id: str, repair_storage_path: str = "") -> dict:
    """启动后资料刷新；仅明确的 CheckLogin 失效才尝试修复空闲绑定实例。"""
    from . import accounts, store
    with _account_metadata_lock(str(acc_id)):
        conn = store.connect()
        try:
            acc = accounts.get_account(conn, acc_id)
        finally:
            conn.close()
        if not acc:
            return {"ok": False, "error": "账号不存在"}
        patch = {}
        try:
            patch = _post_refresh_profile(acc)
        except Exception:
            patch = {}
        repaired = False
        if patch.get("_login_valid") is False and repair_storage_path:
            repaired = _repair_idle_storage(acc, repair_storage_path)
            if repaired:
                conn = store.connect()
                try:
                    acc = accounts.get_account(conn, acc_id) or acc
                finally:
                    conn.close()
        try:
            conn = store.connect()
            try:
                detail = refresh_account_credits(conn, acc_id, acc)
            finally:
                conn.close()
        except Exception as exc:
            return {"ok": False, "account_id": acc_id, "error": str(exc)[:200],
                    "repaired": repaired}
        if patch.get("_login_valid") is False and not repaired:
            conn = store.connect()
            try:
                accounts.update_account(
                    conn, acc_id, status="invalid",
                    status_reason=str(patch.get("status_reason") or "登录状态校验失败，请重新登录")[:300],
                )
            finally:
                conn.close()
        return {"ok": True, "account_id": acc_id, "repaired": repaired,
                "plan": detail.get("plan"), "remaining": detail.get("total")}


def schedule_metadata_refresh(acc_id: str, storage_path: str = "") -> None:
    """启动客户端后异步刷新，不阻塞切号或启动流程。"""
    aid = str(acc_id or "")
    if not aid:
        return

    def _run():
        try:
            refresh_account_metadata(aid, storage_path)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="trae-metadata-refresh").start()


def refresh_account_token(conn, acc_id: str) -> dict:
    """手动刷新单个 TRAE 账号凭据（对齐 Cockpit refresh_account_async / 运行中实例仅额度刷新）。"""
    from . import accounts
    acc = accounts.get_account(conn, acc_id)
    if not acc:
        return {"ok": False, "account_id": acc_id, "error": "账号不存在"}
    plat = platform_of(acc)
    protected = False
    try:
        from . import instances
        protected = str(acc["id"]) in instances.trae_running_bound_accounts()
    except Exception:
        protected = False
    if protected:
        detail = refresh_account_credits(conn, acc_id, acc, allow_refresh=False)
        return {"ok": True, "platform": plat, "account_id": acc_id, "protected": True,
                "refreshed": False, "token_adopted": False,
                "remaining": detail.get("total"), "total": detail.get("total_amount"),
                "plan": detail.get("plan"), "message": "实例运行中，仅刷新额度"}
    runtime_rec = _runtime_account_record(acc)
    adopted = False
    if runtime_rec is not None:
        adopted = _apply_runtime_record(acc, acc, runtime_rec)
    refreshed = False
    if not adopted:
        account_access = str(acc.get("access_token") or "")
        account_exp = _jwt_exp(account_access) or int(acc.get("expires_at") or 0)
        access_usable = bool(account_access and account_exp and account_exp > time.time() + 30)
        if runtime_rec is None or not access_usable:
            cockpit_managed = _is_cockpit_account(acc) and _cockpit_record(acc) is not None
            try:
                refreshed = bool(_refresh_token(acc, force=runtime_rec is None))
            except Exception:
                refreshed = False
            if not refreshed and not cockpit_managed:
                return {"ok": False, "platform": plat, "account_id": acc_id,
                        "error": "刷新登录凭据失败：请确认 refresh token 有效"}
    with _account_metadata_lock(str(acc_id)):
        login_acc = accounts.get_account(conn, acc_id) or acc
        tokens_before = (login_acc.get("access_token"), login_acc.get("refresh_token"))
        login_patch: dict = {}
        try:
            login_patch = _post_refresh_profile(login_acc)
        except Exception:
            pass
        try:
            detail = refresh_account_credits(conn, acc_id, login_acc)
        except Exception as exc:
            return {"ok": False, "platform": plat, "account_id": acc_id, "error": str(exc)[:200]}
        latest = accounts.get_account(conn, acc_id) or acc
        if (latest.get("access_token"), latest.get("refresh_token")) != tokens_before:
            refreshed = True
            try:
                login_patch = _post_refresh_profile(latest)
            except Exception:
                login_patch = {}
        if login_patch.get("_login_valid") is False:
            reason = str(login_patch.get("status_reason") or "登录状态校验失败，请重新登录")[:300]
            accounts.update_account(conn, acc_id, status="invalid", status_reason=reason,
                                    last_error=reason)
            return {"ok": False, "platform": plat, "account_id": acc_id,
                    "refreshed": bool(refreshed), "token_adopted": bool(adopted),
                    "error": reason}
    return {"ok": True, "platform": plat, "account_id": acc_id,
            "refreshed": bool(refreshed), "token_adopted": bool(adopted),
            "remaining": detail.get("total"), "total": detail.get("total_amount"),
            "plan": detail.get("plan"), "message": "登录凭据已刷新" if refreshed else "登录凭据有效"}


def refresh_all_tokens(conn, platform: str) -> dict:
    from . import accounts
    plat = platform_of(platform)
    ids = [a["id"] for a in accounts.list_accounts(conn) if a.get("platform") == plat]
    items = []
    for aid in ids:
        try:
            items.append(refresh_account_token(conn, aid))
        except Exception as exc:
            items.append({"ok": False, "platform": plat, "account_id": aid, "error": str(exc)[:200]})
    refreshed = sum(1 for r in items if r.get("ok"))
    return {"ok": True, "platform": plat, "total": len(items),
            "refreshed": refreshed, "failed": len(items) - refreshed, "items": items}


def refresh_account_credits(conn, acc_id: str, acc: dict | None = None,
                            *, allow_refresh: bool = True) -> dict:
    """拉取 TRAE 额度并同步账号状态（失效时写回 status=invalid）。"""
    from . import accounts
    with _account_metadata_lock(str(acc_id)):
        full = accounts.get_account(conn, acc_id) or acc
        if not full:
            raise RuntimeError("账号不存在")
        if not allow_refresh:
            full["_no_token_rotate"] = True
        extra = dict(_account_extra(full))
        extra_changed = False
        if is_checkin_platform(full) and not _valid_checkin_did(extra.get("checkin_device_id")):
            extra["checkin_device_id"] = _checkin_device_id(full)
            extra_changed = True
        try:
            detail = fetch_credits(full)
        except TraeAuthError as exc:
            now_ms = int(time.time() * 1000)
            fields = {
                "status": "invalid", "last_error": str(exc)[:300],
                "status_reason": str(exc)[:300], "quota_query_last_error": str(exc)[:300],
                "quota_query_last_error_at": now_ms,
            }
            if extra_changed:
                fields["extra"] = json.dumps(extra, ensure_ascii=False)
            accounts.update_account(conn, acc_id, **fields)
            raise
        except Exception as exc:
            now_ms = int(time.time() * 1000)
            accounts.update_account(conn, acc_id, quota_query_last_error=str(exc)[:300],
                                    quota_query_last_error_at=now_ms)
            if extra_changed:
                accounts.update_account(conn, acc_id, extra=json.dumps(extra, ensure_ascii=False))
            raise
        latest = accounts.get_account(conn, acc_id) or full
        full_tokens = (full.get("access_token"), full.get("refresh_token"))
        latest_tokens = (latest.get("access_token"), latest.get("refresh_token"))
        latest_extra = dict(_account_extra(latest))
        if latest_tokens != full_tokens:
            raise RuntimeError("刷新期间登录凭据已更新，已放弃旧额度结果")
        latest_extra.update({key: value for key, value in extra.items()
                             if key == "checkin_device_id"})
        raw_usage = detail.pop("_raw_usage", None)
        raw_entitlement = detail.pop("_raw_entitlement", None)
        if raw_usage is not None:
            latest_extra["trae_usage_raw"] = raw_usage
        if raw_entitlement is not None:
            latest_extra["trae_entitlement_raw"] = raw_entitlement
        latest_extra["usage_updated_at"] = detail.get("updated_at") or datetime.now().isoformat(timespec="seconds")
        latest_extra.pop("quota_query_last_error", None)
        latest_extra.pop("quota_query_last_error_at", None)
        if detail.get("plan"):
            latest_extra["plan_type"] = detail.get("plan")
        detail["plan_reset_at"] = int(detail.get("plan_reset_at") or 0)
        accounts.set_credit_detail(conn, acc_id, detail)
        accounts.update_account(
            conn, acc_id, status="ok", last_error=None, status_reason=None,
            quota_query_last_error=None, quota_query_last_error_at=0,
            plan_type=detail.get("plan"), plan_reset_at=int(detail.get("plan_reset_at") or 0),
            usage_updated_at=int(time.time()), last_used=int(time.time()),
            extra=json.dumps(latest_extra, ensure_ascii=False))
        return detail


def fetch_credits(acc: dict) -> dict:
    """获取 TRAE 积分余额与明细。

    口径与 cockpit 对齐，走 v2 支付接口（POST）：
    - ide_user_ent_usage  body {"require_usage": true, "req_source": 1}
      返回 usage_summary.total_amount / consumed_amount、total_balance、
      expiring_soon_credits 以及 user_entitlement_pack_list（每个积分包一条）。
    - ide_user_pay_status  body {"req_source": 1}  取套餐标识 user_pay_identity_str。
    - checkin_credits/status 只用于判断今天是否已签到，它返回的 credits 只是当日签到奖励，不是总余额。
    """
    now = datetime.now().isoformat(timespec="seconds")
    usage = _pay_call(acc, "usage", body_v1={"require_usage": True},
                      body_v2={"require_usage": True, "req_source": 1})
    if usage.get("__error__") == "auth":
        raise TraeAuthError(usage.get("__message__") or "登录已失效，请重新登录")
    if usage.get("__error__"):
        raise RuntimeError(usage.get("__message__") or "额度接口请求失败")
    usage_code = usage.get("code")
    if usage_code not in (None, "", 0, "0"):
        if _is_auth_code(usage_code):
            raise TraeAuthError(usage.get("message") or "登录已失效，请重新登录")
        raise RuntimeError(usage.get("message") or f"额度接口返回错误码 {usage_code}")
    pay = _pay_call(acc, "pay", body_v1={}, body_v2={"req_source": 1})
    if pay.get("__error__") == "auth":
        raise TraeAuthError(pay.get("__message__") or "登录已失效，请重新登录")
    if pay.get("__error__"):
        pay = {}
    if pay.get("code") not in (None, "", 0, "0"):
        pay = {}

    checked_in = None
    if is_checkin_platform(acc):
        st = get_status(acc)
        if st.get("ok"):
            checked_in = bool(st.get("checked_in"))
        elif is_auth_error_status(st):
            raise TraeAuthError(st.get("message") or "登录已失效，请重新登录")

    # 参考 Cockpit getTraePlanBadge：优先 usage 权益包 product_type，其次 pay_status/entitlement 标识。
    prefer_cn = is_cn_platform(acc)
    usage_plan_raw = _trae_plan_from_usage(usage, prefer_cn=prefer_cn)
    pay_plan_raw = str(pay.get("user_pay_identity_str") or "").strip()
    ent_plan_raw = ""
    if isinstance(pay.get("entitlementInfo"), dict):
        ent_plan_raw = str(pay["entitlementInfo"].get("identityStr") or "").strip()
    if not ent_plan_raw:
        ent_plan_raw = str(pay.get("identityStr") or usage.get("identityStr") or "").strip()
    extra_for_plan = _account_extra(acc)
    saved_plan_raw = str(_dig_first([
        extra_for_plan.get("trae_entitlement_raw"),
        extra_for_plan.get("trae_server_raw"),
    ], ["user_pay_identity_str", "identityStr"]) or "").strip()
    plan_raw = usage_plan_raw or pay_plan_raw or ent_plan_raw or saved_plan_raw
    plan = PLAN_LABEL.get(plan_raw.lower(), plan_raw or None) if plan_raw else None

    base_items: list[dict] = []
    bonus_items: list[dict] = []
    monthly_items: list[dict] = []
    for pack in _usage_packs(usage):
        base = pack.get("entitlement_base_info") or {}
        quota = _pack_quota(pack)
        u = pack.get("usage") or {}
        # 与 cockpit 一致：只要求存在 credits_limit / credits_amount 任一字段，不按 status / is_hide 过滤
        if "credits_limit" not in quota and "credits_amount" not in u:
            continue
        limit_raw = quota.get("credits_limit")
        try:
            limit = int(limit_raw) if limit_raw is not None else 0
        except (TypeError, ValueError):
            limit = 0
        used = _num(u.get("credits_amount") or 0)
        if limit == -1:
            item = {"name": pack.get("display_desc") or pack.get("group_name") or "积分包",
                    "group": pack.get("group_name") or "", "total": None, "used": used,
                    "remaining": None, "unlimited": True,
                    "expire_at": _fmt_ts(base.get("end_time") or pack.get("expire_time")),
                    "claimed_at": _fmt_ts(base.get("start_time"))}
        elif limit > 0:
            item = {"name": pack.get("display_desc") or pack.get("group_name") or "积分包",
                    "group": pack.get("group_name") or "", "total": limit, "used": used,
                    "remaining": _num(max(limit - used, 0)), "unlimited": False,
                    "expire_at": _fmt_ts(base.get("end_time") or pack.get("expire_time")),
                    "claimed_at": _fmt_ts(base.get("start_time"))}
        else:
            continue
        prod_type = base.get("product_type")
        if prod_type is None:
            prod_type = pack.get("product_type")
        label_blob = f"{item.get('name') or ''} {item.get('group') or ''}"
        item["monthly"] = "每月" in label_blob
        if item["monthly"]:
            item["name"] = "基础体验包"
            item["group"] = "基础体验包"
            monthly_items.append(item)
        else:
            (base_items if prod_type in _PLAN_PRODUCT_TYPES else bonus_items).append(item)

    def _sorted(items):
        return sorted(items, key=lambda i: (i.get("expire_at") or "9999", i.get("name") or ""))

    groups = []
    for key, label, items in (("monthly", "基础体验包", monthly_items),
                              ("base", "会员积分", base_items), ("activity", "奖励积分", bonus_items)):
        agg = _aggregate(items)
        agg.update({"key": key, "label": label, "items": _sorted(items)})
        if agg["unlimited"] or agg["total"] > 0:
            groups.append(agg)
    monthly_summary = None
    if monthly_items:
        m_agg = _aggregate(monthly_items)
        m_exp = min([i.get("expire_at") for i in monthly_items if i.get("expire_at")], default=None)
        monthly_summary = {"label": "基础体验包", "remaining": m_agg["remaining"],
                           "total": m_agg["total"] if m_agg["total"] else None}
        if m_exp:
            monthly_summary["expire_at"] = m_exp

    usage_roots = _usage_root_records(usage)
    us = next((root.get("usage_summary") for root in usage_roots
               if isinstance(root.get("usage_summary"), dict)), {}) or {}

    def _usage_val(*names):
        for root in usage_roots:
            for name in names:
                if root.get(name) not in (None, ""):
                    return root.get(name)
        for name in names:
            if us.get(name) not in (None, ""):
                return us.get(name)
        return None

    total_amount = _usage_val("total_amount")
    consumed = _usage_val("consumed_amount")
    remaining = _usage_val("total_balance", "total_quota")
    if remaining is None:
        remaining = sum(g["remaining"] for g in groups if not g["unlimited"])
    if total_amount is None:
        total_amount = sum(g["total"] for g in groups if not g["unlimited"])
    if consumed is None:
        consumed = max((total_amount or 0) - (remaining or 0), 0)
    usage_model = _trae_usage_model(
        usage, pay, prefer_cn=prefer_cn, extra=extra_for_plan,
        plan_reset_at=int(acc.get("plan_reset_at") or
                          extra_for_plan.get("plan_reset_at") or 0),
    )
    plan_reset_at = (usage_model.get("reset_at")
                     or acc.get("plan_reset_at")
                     or extra_for_plan.get("plan_reset_at")
                     or _dig_ts(pay, ["detail", "subscription_renew_time"]))
    detail = {
        "total": _num(remaining),
        "total_amount": _num(total_amount),
        "consumed": _num(consumed),
        "plan": plan, "plan_raw": plan_raw,
        "checked_in": checked_in,
        "expiring_soon": _num(_usage_val("expiring_soon_credits") or 0),
        "monthly": monthly_summary,
        "groups": groups,
        "updated_at": now,
        "plan_reset_at": int(plan_reset_at or 0),
        "quota": usage_model,
        "_raw_usage": copy.deepcopy(usage),
        "_raw_entitlement": copy.deepcopy(pay),
    }
    detail.update(usage_model)
    return detail

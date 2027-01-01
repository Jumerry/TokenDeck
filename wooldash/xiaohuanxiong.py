"""商汤小浣熊（RaccoonWork，xiaohuanxiong.com）积分余额与每日积分状态。

接入方式与 WorkBuddy / TRAE 一致：只读读取本机小浣熊客户端登录态，
导入后保存在本工具自己的 `imported_accounts` 副本中，不修改客户端文件。

- 本机登录态：`~/.office-raccoon/agent/config/auth.json` 或 `~/.box-agent/config/auth.json`
  （Electron 客户端落盘的明文 JWT，字段 `access_token`）。
- 积分余额：`GET /api/web/points/v1/balance`
- 每日积分状态：`GET /api/web/office/v3/setting_info` 的 `daily_point_claim`
  （2026-12-09 起每日 300 积分改为手动领取，需要在官方客户端/网页完成验证码；
  本工具只查询状态并发送登录心跳延长期限，不伪造领取）
- 登录心跳：`POST /api/web/auth/v1/devices_current_heartbeat`
- 流水兜底：`GET /api/web/points/v1/bills`（或 v2）核对今日 `daily_grant`
- 积分时效：同一份 bills 流水中 `daily_grant`/`reward_grant` 等发放记录的
  `expire_at` 与 `subtitle`（如「有效期 7 天」「有效期 1 年」）用于解析每笔
  积分包的到期时间，按余额构成（每日/每月/奖励/充值/企业）分配并展示
"""
from __future__ import annotations

import base64
import glob
import hashlib
import html
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
from http.server import BaseHTTPRequestHandler
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from . import sslctx
from .local_http import LoopbackHTTPServer

PLATFORM = "xiaohuanxiong"
ORIGIN = "https://xiaohuanxiong.com"
BALANCE_PATH = "/api/web/points/v1/balance"
SETTING_PATH = "/api/web/office/v3/setting_info"
HEARTBEAT_PATH = "/api/web/auth/v1/devices_current_heartbeat"
BILLS_PATHS = (
    "/api/web/points/v1/bills?paging.limit=50&paging.offset=0",
    "/api/web/points/v2/bills?paging.limit=50&type=all",
)
ENTITLEMENT_PATH = "/api/web/auth/v1/entitlement_info"
REFRESH_PATH = "/api/web/auth/v1/refresh"
# 领取页只允许转发这两个官方接口，避免本机服务变成任意代理。
CLAIM_API_PATHS = (
    "/api/web/points/v2/daily-claim/prepare",
    "/api/web/points/v2/daily-claim",
)
TZ = "Asia/Shanghai"
FREE_DAILY_POINTS = 300
CLIENT_VERSION = os.environ.get("XIAOHUANXIONG_CLIENT_VERSION") or "v1.3.7"
_UA_DESKTOP = "AsyncOpenAI/Python 2.8.0"
_UA_WEB = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
AUTH_TOKEN_RE = re.compile(r"(?:^|;\s*)(?:\*?raccoon_token|xhx_token)=([^;]+)")
MANUAL_CLAIM_MSG = "今日每日积分需在小浣熊客户端或网页版手动领取（需完成验证）"

_LOCK = threading.Lock()
_REFRESH_LOCKS: dict[str, threading.Lock] = {}
_REFRESH_LOCKS_GUARD = threading.Lock()
_LAST_REFRESH: dict[str, dict] = {}
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_LOCAL_CACHE: dict[str, tuple] = {}
_TTL = 20.0
_ssl_ctx = sslctx.default_context
_BROWSER_COOKIE_CACHE: tuple[float, list[dict]] | None = None
_BROWSER_COOKIE_TTL = 5.0
_BROWSER_KEY_PW: dict[str, str] = {}
_BROWSER_KEY_RETRY: dict[str, float] = {}
_BROWSER_LOCK = threading.Lock()


def local_auth_paths() -> list[str]:
    env = os.environ.get("XIAOHUANXIONG_AUTH_JSON")
    if env:
        return [os.path.expanduser(env)]
    home = os.path.expanduser("~")
    paths = [
        os.path.join(home, ".office-raccoon", "agent", "config", "auth.json"),
        os.path.join(home, ".box-agent", "config", "auth.json"),
    ]
    if os.name == "nt":
        # Windows 端为 Electron 应用时登录态可能落在 userData（%APPDATA% / %LOCALAPPDATA%）。
        from . import ospaths
        for base in (ospaths.app_support_base(), ospaths.local_app_data()):
            for name in ("office-raccoon", "box-agent", "OfficeRaccoon", "BoxAgent"):
                paths.append(os.path.join(base, name, "agent", "config", "auth.json"))
                paths.append(os.path.join(base, name, "config", "auth.json"))
    return paths


def local_auth_dir() -> str:
    for p in local_auth_paths():
        if p and os.path.isdir(os.path.dirname(p)):
            return os.path.dirname(p)
    paths = local_auth_paths()
    return os.path.dirname(paths[0]) if paths else ""


def _jwt_payload(token: str) -> dict:
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        obj = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _jwt_subject(token: str) -> str:
    claims = _jwt_payload(token)
    sub = claims.get("sub")
    if isinstance(sub, dict):
        sub = sub.get("id") or sub.get("uid")
    return str(sub or "").strip()


def subject_of(acc: dict) -> str:
    """账号在官方令牌中的稳定主体标识（JWT sub），用于跨登录来源合并同一账号。"""
    if not isinstance(acc, dict):
        return ""
    return (_jwt_subject(acc.get("access_token") or "")
            or _jwt_subject(acc.get("refresh_token") or "")
            or str(acc.get("subject") or "").strip())


def _clean_token(value) -> str:
    token = str(value or "").strip()
    if not token:
        return ""
    # 兼容直接粘贴浏览器/开发者工具里的完整 Cookie 头 "Cookie: xhx_token=..."。
    token = re.sub(r"^\s*cookie\s*:\s*", "", token, flags=re.I)
    m = AUTH_TOKEN_RE.search(token)
    if m:
        token = m.group(1).strip()
    token = token.strip().strip('"').strip("'")
    token = re.sub(r"^Bearer\s+", "", token, flags=re.I).strip()
    return token


def _parse_ts(value) -> int:
    if value is None or value == "":
        return 0
    try:
        v = float(value)
        if v > 1e12:
            v /= 1000.0
        return int(v)
    except (TypeError, ValueError):
        pass
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _clean_name(value) -> str:
    s = str(value or "").strip()
    if s.lower() in ("unknown", "none", "null", "undefined"):
        return ""
    return s


def _extract_from_dict(doc: dict) -> dict:
    """从 auth.json / JSON 导入对象里提取 access_token、refresh_token 与用户信息。"""
    out: dict = {}
    if not isinstance(doc, dict):
        return out
    layers = [doc]
    for key in ("auth", "tokens", "token", "data", "credentials", "extra", "user", "account"):
        v = doc.get(key)
        if isinstance(v, dict):
            layers.append(v)
    for layer in layers:
        if not out.get("access_token"):
            for k in ("access_token", "accessToken", "xhx_token", "token"):
                tok = _clean_token(layer.get(k))
                if tok:
                    out["access_token"] = tok
                    break
        if not out.get("refresh_token"):
            for k in ("refresh_token", "refreshToken"):
                tok = _clean_token(layer.get(k))
                if tok:
                    out["refresh_token"] = tok
                    break
        if not out.get("cookie") and isinstance(layer.get("cookie"), str):
            out["cookie"] = layer["cookie"]
    if not out.get("access_token"):
        for k in ("cookie", "cookies"):
            v = doc.get(k)
            if isinstance(v, str):
                tok = _clean_token(v)
                if tok:
                    out["access_token"] = tok
                    break
    for layer in layers:
        for k in ("uid", "user_id", "userId", "realUserID"):
            if not out.get("uid") and layer.get(k) is not None and str(layer.get(k)).strip():
                out["uid"] = str(layer.get(k)).strip()
        for k in ("name", "nickname", "user_name", "userName", "subUserName", "username"):
            if not out.get("name") and _clean_name(layer.get(k)):
                out["name"] = _clean_name(layer.get(k))
        if not out.get("email") and _clean_name(layer.get("email")):
            out["email"] = _clean_name(layer.get("email"))
        for k in ("expires_at", "expiresAt", "expiredAt", "exp"):
            if not out.get("expires_at") and layer.get(k) not in (None, ""):
                out["expires_at"] = _parse_ts(layer.get(k))
        for k in ("refresh_expires_at", "refreshExpiresAt", "refreshExpiredAt"):
            if not out.get("refresh_expires_at") and layer.get(k) not in (None, ""):
                out["refresh_expires_at"] = _parse_ts(layer.get(k))
        for k in ("source", "client_type"):
            if not out.get("source") and isinstance(layer.get(k), str) and layer.get(k).strip():
                out["source"] = layer.get(k).strip()
    return out


def _account_from_payload(payload, path: str = "", source: str = "") -> dict | None:
    if isinstance(payload, str):
        token = _clean_token(payload)
        data = {"access_token": token} if token else {}
    elif isinstance(payload, dict):
        data = _extract_from_dict(payload)
    else:
        return None
    token = data.get("access_token") or ""
    if not token:
        return None
    claims = _jwt_payload(token)
    subject = _jwt_subject(token)
    provided_uid = str(data.get("uid") or "").strip()
    uid = str(provided_uid or claims.get("sub") or claims.get("uid") or claims.get("user_id")
              or claims.get("id") or "").strip()
    if not uid:
        uid = "xhx_" + hashlib.sha1(token.encode("utf-8")).hexdigest()[:16]
    if isinstance(claims.get("sub"), dict):
        uid = str(claims["sub"].get("id") or claims["sub"].get("uid") or uid)
    name = _clean_name(data.get("name") or claims.get("name") or claims.get("nickname")
                       or claims.get("user_name") or claims.get("username") or claims.get("email")) or uid
    email = _clean_name(data.get("email") or claims.get("email"))
    exp = int(data.get("expires_at") or 0) or _parse_ts(claims.get("exp"))
    rexp = int(data.get("refresh_expires_at") or 0)
    refresh = data.get("refresh_token") or ""
    if refresh and not rexp:
        rp = _jwt_payload(refresh)
        rexp = _parse_ts(rp.get("exp"))
    default_src = "local" if path else "web"
    if not path and isinstance(payload, dict):
        has_desktop_field = any(k in payload for k in ("access_token", "accessToken")) and not any(
            k in payload for k in ("xhx_token", "cookie", "cookies"))
        if has_desktop_field:
            default_src = "local"
    src = source or data.get("source") or default_src
    if src not in ("local", "web", "json", "imported", "cockpit"):
        src = "web"
    return {
        "id": uid,
        "account_id": uid,
        "dedupe_key": uid,
        "name": name,
        "uid": uid,
        "email": email,
        "access_token": token,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_at": exp,
        "refresh_expires_at": rexp,
        "region": "cn",
        "source": src,
        "source_file": path,
        "subject": subject,
    }


def parse_token_input(text_or_obj) -> dict | None:
    """解析 JSON 导入里的 token / cookie 文本或对象。"""
    if isinstance(text_or_obj, str):
        token = _clean_token(text_or_obj)
        if not token:
            return None
        return _account_from_payload(token, source="web")
    if isinstance(text_or_obj, dict):
        return _account_from_payload(text_or_obj)
    return None


def _read_auth_file_accounts(force: bool = False) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for path in local_auth_paths():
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
                    doc = json.load(fh)
            except Exception:
                doc = None
            acc = _account_from_payload(doc, path, source="local") if doc is not None else None
            if acc:
                items.append(acc)
            _LOCAL_CACHE[path] = (stamp, items)
        for a in items:
            if a["uid"] not in seen:
                seen.add(a["uid"])
                out.append(a)
    return out


def current_local_account(force: bool = False) -> dict | None:
    """本机商汤小浣熊客户端当前使用的账号（最多返回一个）。

    `local_auth_paths()` 可能同时存在新旧两份 `auth.json`（office-raccoon / box-agent）；
    按文件修改时间取最新的一份（时间相同时优先 `local_auth_paths()` 中靠前的路径），
    避免历史残留文件导致多个账号同时显示「当前使用」。
    """
    rows = [a for a in _read_auth_file_accounts(force=force)
            if str(a.get("source") or "") == "local" and a.get("access_token")]
    if not rows:
        return None
    order_paths = [_norm_path(p) for p in local_auth_paths()]

    def _rank(item: tuple[int, dict]) -> tuple:
        idx, a = item
        try:
            mt = os.path.getmtime(a.get("source_file") or "")
        except OSError:
            mt = 0.0
        src = _norm_path(a.get("source_file") or "")
        try:
            order = order_paths.index(src)
        except ValueError:
            order = len(order_paths) + idx
        return (mt, -order)

    _, best = max(enumerate(rows), key=_rank)
    return dict(best)


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(str(path or ""))))


def _chromium_cookie_dbs() -> list[tuple[str, str, str]]:
    """返回 [(Cookies 数据库路径, 钥匙串服务名, Chromium 用户数据根目录)]（macOS / Windows）。"""
    from . import ospaths
    home = os.path.expanduser("~")
    if os.name == "nt":
        local = ospaths.local_app_data(home)
        roots = [
            (os.path.join(local, "Google", "Chrome", "User Data"), ""),
            (os.path.join(local, "Google", "Chrome Beta", "User Data"), ""),
            (os.path.join(local, "Chromium", "User Data"), ""),
            (os.path.join(local, "Microsoft", "Edge", "User Data"), ""),
            (os.path.join(local, "BraveSoftware", "Brave-Browser", "User Data"), ""),
            (os.path.join(local, "Vivaldi", "User Data"), ""),
        ]
    else:
        support = ospaths.app_support_base(home)
        roots = [
            (os.path.join(support, "Google", "Chrome"), "Chrome Safe Storage"),
            (os.path.join(support, "Google", "Chrome Beta"), "Chrome Safe Storage"),
            (os.path.join(support, "Chromium"), "Chromium Safe Storage"),
            (os.path.join(support, "Microsoft Edge"), "Microsoft Edge Safe Storage"),
            (os.path.join(support, "BraveSoftware", "Brave-Browser"), "Brave Safe Storage"),
            (os.path.join(support, "Vivaldi"), "Vivaldi Safe Storage"),
            (os.path.join(support, "Arc", "User Data"), "Arc Safe Storage"),
        ]
    out: list[tuple[str, str, str]] = []
    for base, service in roots:
        if not os.path.isdir(base):
            continue
        try:
            profiles = sorted(os.listdir(base))
        except OSError:
            continue
        for prof in profiles:
            if not (prof == "Default" or prof.startswith("Profile ")):
                continue
            pdir = os.path.join(base, prof)
            for cand in (os.path.join(pdir, "Network", "Cookies"), os.path.join(pdir, "Cookies")):
                if os.path.isfile(cand):
                    out.append((cand, service, base))
                    break
    return out


def _browser_keychain_password(service: str) -> str:
    with _BROWSER_LOCK:
        if service in _BROWSER_KEY_PW:
            return _BROWSER_KEY_PW[service]
        now = time.time()
        if now - _BROWSER_KEY_RETRY.get(service, 0) < 30:
            return ""
        try:
            r = subprocess.run(
                ["security", "find-generic-password", "-s", service, "-w"],
                capture_output=True, text=True, timeout=5,
            )
            pw = (r.stdout or "").strip()
            if r.returncode == 0 and pw:
                _BROWSER_KEY_PW[service] = pw
                return pw
        except Exception:
            pass
        _BROWSER_KEY_RETRY[service] = now
        return ""


def _strip_cookie_host_hash(plain: bytes, host_key: str) -> bytes:
    """Chrome 130+ 会在明文前拼 32 字节 host_key 的 SHA-256，用于绑定域名。"""
    try:
        host_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
        if plain[:32] == host_hash:
            return plain[32:]
    except Exception:
        pass
    return plain


def _dpapi_unprotect(blob: bytes) -> bytes | None:
    """Windows DPAPI 解密（CryptUnprotectData）；非 Windows 或失败返回 None。"""
    from . import winapi
    return winapi.dpapi_unprotect(blob)


def _windows_cookie_key(user_data_dir: str) -> bytes | None:
    """读取 Chrome/Edge 的 Local State（os_crypt.encrypted_key → DPAPI）得到 Cookie 密钥。"""
    if not user_data_dir:
        return None
    cache_key = f"win-key::{user_data_dir}"
    with _BROWSER_LOCK:
        cached = _BROWSER_KEY_PW.get(cache_key)
    if cached:
        try:
            return base64.b64decode(cached)
        except Exception:
            return None
    now = time.time()
    if now - _BROWSER_KEY_RETRY.get(cache_key, 0) < 30:
        return None
    try:
        with open(os.path.join(user_data_dir, "Local State"), "r", encoding="utf-8") as fh:
            state = json.load(fh)
        enc_key = str(((state.get("os_crypt") or {}).get("encrypted_key")) or "")
        raw = base64.b64decode(enc_key)
        if raw[:5] == b"DPAPI":
            key = _dpapi_unprotect(raw[5:]) or b""
            if len(key) == 32:
                with _BROWSER_LOCK:
                    _BROWSER_KEY_PW[cache_key] = base64.b64encode(key).decode("ascii")
                return key
    except Exception:
        pass
    _BROWSER_KEY_RETRY[cache_key] = now
    return None


def _decrypt_chromium_cookie_windows(blob: bytes, host_key: str, user_data_dir: str) -> str:
    """Windows Chromium Cookie：v10/v11（AES-256-GCM + Local State 密钥）或旧版 DPAPI。"""
    from . import aesgcm
    if blob[:3] == b"v20":
        return ""  # Chrome 127+ App-Bound Encryption，无法离线解密
    payload = blob
    if blob[:3] in (b"v10", b"v11"):
        payload = blob[3:]
        key = _windows_cookie_key(user_data_dir)
        if key and len(payload) > 28:
            try:
                plain = aesgcm.decrypt(key, payload[:12], payload[12:])
                return _strip_cookie_host_hash(plain, host_key).decode("utf-8", errors="replace")
            except Exception:
                pass
    plain = _dpapi_unprotect(payload)
    if plain is None and payload is not blob:
        plain = _dpapi_unprotect(blob)
    if plain is None:
        try:
            return blob.decode("utf-8")
        except Exception:
            return ""
    return _strip_cookie_host_hash(plain, host_key).decode("utf-8", errors="replace")


def _decrypt_chromium_cookie(blob: bytes, host_key: str, service: str, user_data_dir: str = "") -> str:
    if not blob:
        return ""
    if os.name == "nt":
        return _decrypt_chromium_cookie_windows(blob, host_key, user_data_dir)
    if blob[:3] not in (b"v10", b"v11"):
        try:
            return blob.decode("utf-8")
        except Exception:
            return ""
    pw = _browser_keychain_password(service)
    if not pw:
        return ""
    from . import local_crypto as _cc
    candidates = [pw.encode("utf-8")]
    try:
        raw_pw = base64.b64decode(pw.strip(), validate=True)
        if raw_pw and raw_pw not in candidates:
            candidates.append(raw_pw)
    except Exception:
        pass
    payload = blob[3:]
    for cand in candidates:
        key = hashlib.pbkdf2_hmac("sha1", cand, b"saltysalt", 1003, 16)
        try:
            plain = _cc.aes128_cbc_decrypt(key, b" " * 16, payload)
            pad = plain[-1]
            if pad < 1 or pad > 16 or plain[-pad:] != bytes([pad]) * pad:
                continue
            plain = plain[:-pad]
            plain = _strip_cookie_host_hash(plain, host_key)
            return plain.decode("utf-8", errors="replace")
        except Exception:
            continue
    return ""


def _read_chromium_xhx_cookies() -> list[dict]:
    out: list[dict] = []
    now = time.time()
    for db, service, user_data_dir in _chromium_cookie_dbs():
        con = None
        tmpdir = ""
        try:
            try:
                from . import ospaths
                con = ospaths.sqlite_connect_ro(db, timeout=2)
                rows = con.execute(
                    "SELECT host_key, name, value, encrypted_value, expires_utc FROM cookies "
                    "WHERE host_key LIKE '%xiaohuanxiong%' AND (name = 'xhx_token' OR name LIKE '%raccoon_token') "
                    "ORDER BY last_access_utc DESC LIMIT 10"
                ).fetchall()
            except sqlite3.Error:
                if con:
                    try:
                        con.close()
                    except Exception:
                        pass
                con = None
                tmpdir = tempfile.mkdtemp(prefix="xhx-cookie-")
                target = os.path.join(tmpdir, "Cookies")
                for suffix in ("", "-wal", "-shm"):
                    if os.path.isfile(db + suffix):
                        shutil.copy2(db + suffix, target + suffix)
                con = sqlite3.connect(target, timeout=2)
                rows = con.execute(
                    "SELECT host_key, name, value, encrypted_value, expires_utc FROM cookies "
                    "WHERE host_key LIKE '%xiaohuanxiong%' AND (name = 'xhx_token' OR name LIKE '%raccoon_token') "
                    "ORDER BY last_access_utc DESC LIMIT 10"
                ).fetchall()
        except Exception:
            rows = []
        finally:
            if con:
                try:
                    con.close()
                except Exception:
                    pass
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
        for host_key, name, value, enc, expires_utc in rows or []:
            try:
                exp = float(expires_utc or 0) / 1e6 - 11644473600 if expires_utc else 0
            except (TypeError, ValueError):
                exp = 0
            if exp and exp > 0 and exp <= now:
                continue
            tok = _clean_token(value) if value else ""
            if not tok:
                tok = _clean_token(_decrypt_chromium_cookie(enc or b"", str(host_key or ""), service, user_data_dir))
            if not tok:
                continue
            acc = _account_from_payload({"xhx_token": tok, "source": "web"}, source="web")
            if acc:
                acc["source_file"] = f"{db}#{name}"
                acc["account_id"] = acc["uid"]
                acc["dedupe_key"] = acc["uid"]
                out.append(acc)
    return out


def _read_firefox_xhx_cookies() -> list[dict]:
    out: list[dict] = []
    home = os.path.expanduser("~")
    now = time.time()
    from . import ospaths
    if os.name == "nt":
        patterns = [os.path.join(ospaths.app_support_base(home), "Mozilla", "Firefox", "Profiles", "*", "cookies.sqlite")]
    elif sys.platform == "darwin":
        patterns = [os.path.join(home, "Library", "Application Support", "Firefox", "Profiles", "*", "cookies.sqlite")]
    else:
        patterns = [os.path.join(home, ".mozilla", "firefox", "*", "cookies.sqlite")]
    dbs: list[str] = []
    for pat in patterns:
        dbs.extend(sorted(glob.glob(pat)))
    for db in dbs:
        con = None
        tmpdir = ""
        try:
            try:
                con = ospaths.sqlite_connect_ro(db, timeout=2)
                rows = con.execute(
                    "SELECT host, name, value, expiry FROM moz_cookies "
                    "WHERE host LIKE '%xiaohuanxiong%' AND (name = 'xhx_token' OR name LIKE '%raccoon_token') "
                    "ORDER BY lastAccessed DESC LIMIT 10"
                ).fetchall()
            except sqlite3.Error:
                if con:
                    try:
                        con.close()
                    except Exception:
                        pass
                con = None
                tmpdir = tempfile.mkdtemp(prefix="xhx-ffcookie-")
                target = os.path.join(tmpdir, "cookies.sqlite")
                for suffix in ("", "-wal", "-shm"):
                    if os.path.isfile(db + suffix):
                        shutil.copy2(db + suffix, target + suffix)
                con = sqlite3.connect(target, timeout=2)
                rows = con.execute(
                    "SELECT host, name, value, expiry FROM moz_cookies "
                    "WHERE host LIKE '%xiaohuanxiong%' AND (name = 'xhx_token' OR name LIKE '%raccoon_token') "
                    "ORDER BY lastAccessed DESC LIMIT 10"
                ).fetchall()
        except Exception:
            rows = []
        finally:
            if con:
                try:
                    con.close()
                except Exception:
                    pass
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
        for host, name, value, expiry in rows or []:
            try:
                exp = float(expiry or 0)
            except (TypeError, ValueError):
                exp = 0
            if exp and exp > 0 and exp <= now:
                continue
            tok = _clean_token(value)
            if not tok:
                continue
            acc = _account_from_payload({"xhx_token": tok, "source": "web"}, source="web")
            if acc:
                acc["source_file"] = f"{db}#{name}"
                out.append(acc)
    return out


def _safari_binary_cookies(path: str) -> list[tuple[str, str, str, float]]:
    """解析 Safari Cookies.binarycookies，返回 [(domain, name, value, expiry_unix)]。"""
    result: list[tuple[str, str, str, float]] = []
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except Exception:
        return result
    if len(data) < 8 or data[:4] != b"cook":
        return result
    try:
        num_pages = struct.unpack(">I", data[4:8])[0]
        if num_pages <= 0 or num_pages > 10000:
            return result
        page_offsets = [struct.unpack(">I", data[8 + 4 * i:12 + 4 * i])[0] for i in range(num_pages)]
        for po in page_offsets:
            if po + 8 > len(data):
                continue
            # page header 0x00000100
            num_cookies = struct.unpack(">I", data[po + 4:po + 8])[0]
            if num_cookies <= 0 or num_cookies > 10000:
                continue
            for i in range(num_cookies):
                off_pos = po + 8 + 4 * i
                if off_pos + 4 > len(data):
                    continue
                co = struct.unpack(">I", data[off_pos:off_pos + 4])[0]
                if co + 56 > len(data):
                    continue
                rec = data[co:]
                size = struct.unpack("<I", rec[0:4])[0]
                if size < 40 or co + size > len(data):
                    continue
                found = None
                for endian in ("<", ">"):
                    try:
                        url_off, name_off, path_off, value_off = struct.unpack(endian + "IIII", rec[16:32])
                        if not all(0 < x < len(rec) for x in (url_off, name_off, value_off)):
                            continue
                        def _cstr(start):
                            if start <= 0 or start >= len(rec):
                                return ""
                            end = rec.find(b"\x00", start)
                            if end < 0:
                                end = len(rec)
                            return rec[start:end].decode("utf-8", errors="replace")
                        domain = _cstr(url_off)
                        name = _cstr(name_off)
                        value = _cstr(value_off)
                        if "xiaohuanxiong" not in domain.lower():
                            continue
                        if name not in ("xhx_token", "*raccoon_token", "raccoon_token") and not name.endswith("raccoon_token"):
                            continue
                        found = (domain, name, value, 0)
                        break
                    except Exception:
                        continue
                if found:
                    result.append(found)
    except Exception:
        pass
    return result


def _read_safari_xhx_cookies() -> list[dict]:
    if sys.platform != "darwin":
        return []
    home = os.path.expanduser("~")
    paths = [
        os.path.join(home, "Library", "Cookies", "Cookies.binarycookies"),
        os.path.join(home, "Library", "Containers", "com.apple.Safari", "Data", "Library", "Cookies", "Cookies.binarycookies"),
    ]
    out: list[dict] = []
    now = time.time()
    for p in paths:
        if not os.path.isfile(p):
            continue
        for domain, name, value, exp in _safari_binary_cookies(p):
            if exp and exp > 0 and exp <= now:
                continue
            tok = _clean_token(value)
            if not tok:
                continue
            acc = _account_from_payload({"xhx_token": tok, "source": "web"}, source="web")
            if acc:
                acc["source_file"] = f"{p}#{name}"
                out.append(acc)
    return out


def read_browser_accounts(force: bool = False) -> list[dict]:
    """读取浏览器里已登录小浣熊的 xhx_token Cookie（Chrome/Edge/Brave/Arc/Firefox/Safari）。"""
    global _BROWSER_COOKIE_CACHE
    now = time.time()
    with _BROWSER_LOCK:
        hit = _BROWSER_COOKIE_CACHE
        if hit and not force and now - hit[0] < _BROWSER_COOKIE_TTL:
            return [dict(a) for a in hit[1]]
    out: list[dict] = []
    seen: set[str] = set()
    for getter in (_read_chromium_xhx_cookies, _read_firefox_xhx_cookies, _read_safari_xhx_cookies):
        try:
            items = getter()
        except Exception:
            items = []
        for a in items:
            uid = a.get("uid") or ""
            exp = int(a.get("expires_at") or 0)
            # 浏览器 Cookie 没有 refresh_token，JWT 过期后已无法再用；跳过陈旧 Cookie，
            # 避免生成一个带哈希账号名的幽灵账号卡片。
            if exp and exp <= now and not a.get("refresh_token"):
                continue
            if not uid or uid in seen:
                continue
            seen.add(uid)
            out.append(a)
    with _BROWSER_LOCK:
        _BROWSER_COOKIE_CACHE = (now, [dict(a) for a in out])
    return out


def read_local_accounts(force: bool = False) -> list[dict]:
    """只读读取小浣熊登录态：优先桌面端 auth.json，其次浏览器已登录 Cookie。"""
    out = _read_auth_file_accounts(force=force)
    seen = {str(a.get("uid") or "") for a in out}
    for a in read_browser_accounts(force=force):
        uid = str(a.get("uid") or "")
        if uid and uid not in seen:
            seen.add(uid)
            out.append(a)
    return out


def clear_cache() -> None:
    with _LOCK:
        _CACHE.pop(PLATFORM, None)
    try:
        from . import ro_common
        ro_common.invalidate_ro_cache(PLATFORM)
    except Exception:
        pass


def _imported(strict: bool = False) -> list[dict]:
    try:
        from . import store
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, PLATFORM)
        finally:
            conn.close()
    except Exception:
        if strict:
            raise
        return []
    out: list[dict] = []
    for r in rows:
        extra = r.get("extra") or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra or "{}")
            except ValueError:
                extra = {}
        tok = str(r.get("access_token") or "")
        refresh = str(r.get("refresh_token") or "")
        if not tok and not refresh:
            continue
        uid = str(r.get("uid") or r.get("account_id") or r.get("dedupe_key") or "")
        out.append({
            "id": str(r.get("account_id") or uid or r.get("dedupe_key") or ""),
            "account_id": str(r.get("account_id") or uid or r.get("dedupe_key") or ""),
            "dedupe_key": str(r.get("dedupe_key") or uid or ""),
            "name": str(r.get("name") or uid or "小浣熊账号"),
            "uid": uid,
            "email": str(r.get("email") or ""),
            "access_token": tok,
            "refresh_token": refresh,
            "token_type": str(r.get("token_type") or "Bearer"),
            "expires_at": int(r.get("expires_at") or 0),
            "refresh_expires_at": int(r.get("refresh_expires_at") or 0),
            "region": "cn",
            "source": str(extra.get("source") or "imported"),
            "subject": _jwt_subject(tok) or _jwt_subject(refresh),
        })
    return out


def _acct_score(a: dict, now: float):
    exp = int(a.get("expires_at") or 0)
    token = bool(a.get("access_token"))
    valid = token and (not exp or exp > now)
    rt = str(a.get("refresh_token") or "")
    rexp = int(a.get("refresh_expires_at") or 0)
    refresh_ok = bool(rt) and (not rexp or rexp > now)
    if valid:
        # 两份都有效时优先到期更晚的访问令牌；刷新令牌在合并且本地缺少时再补齐。
        return (2, int(exp or 0), 0, 0, 0)
    if refresh_ok:
        return (1, int(exp or 0), 1, 1 if token else 0, rexp)
    return (0, int(exp or 0), 0, 1 if token else 0, rexp)


def _merge_pair(primary: dict, secondary: dict) -> dict:
    """以较优记录为主，用另一条补齐缺失字段。"""
    out = dict(primary)
    if not out.get("access_token"):
        for k in ("access_token", "expires_at", "token_type", "source"):
            if secondary.get(k) not in (None, ""):
                out[k] = secondary.get(k)
    sub = subject_of(primary)
    auto_names = {str(out.get("uid") or ""), str(out.get("id") or ""), sub, ""}
    if secondary.get("name") and str(out.get("name") or "") in auto_names:
        out["name"] = secondary.get("name")
    for k in ("name", "email"):
        if not out.get(k) and secondary.get(k):
            out[k] = secondary.get(k)
    if not out.get("refresh_token") and secondary.get("refresh_token"):
        out["refresh_token"] = str(secondary.get("refresh_token") or "")
        if int(secondary.get("refresh_expires_at") or 0):
            out["refresh_expires_at"] = int(secondary.get("refresh_expires_at") or 0)
    if not int(out.get("refresh_expires_at") or 0) and int(secondary.get("refresh_expires_at") or 0):
        sec_rt = str(secondary.get("refresh_token") or "")
        out_rt = str(out.get("refresh_token") or "")
        if not sec_rt or not out_rt or sec_rt == out_rt:
            out["refresh_expires_at"] = int(secondary.get("refresh_expires_at") or 0)
    if not out.get("source") and secondary.get("source"):
        out["source"] = str(secondary.get("source"))
    if not out.get("subject"):
        out["subject"] = subject_of(secondary)
    return out


def _merge_accounts(local: list[dict], imported: list[dict], now: float) -> list[dict]:
    merged: dict[str, tuple[dict, bool]] = {}
    groups: dict[str, list[dict]] = {}
    entries = [(True, a) for a in local] + [(False, a) for a in imported]
    for is_local, a in entries:
        sub = subject_of(a)
        uid = str(a.get("uid") or a.get("id") or "")
        key = sub or uid
        if not key or not (a.get("access_token") or a.get("refresh_token")):
            continue
        groups.setdefault(key, []).append(a)
        cur_entry = merged.get(key)
        if cur_entry is None:
            merged[key] = (dict(a), is_local)
            continue
        cur, cur_local = cur_entry
        sc_new, sc_cur = _acct_score(a, now), _acct_score(cur, now)
        if sc_new > sc_cur or (sc_new == sc_cur and is_local and not cur_local):
            primary, secondary, pref_local = a, cur, is_local
        else:
            primary, secondary, pref_local = cur, a, cur_local
        merged[key] = (_merge_pair(primary, secondary), pref_local)
    out_list: list[dict] = []
    for key, (rec, _pref) in merged.items():
        out = dict(rec)
        members = groups.get(key) or []
        subs = {subject_of(a) for a in members if subject_of(a)}
        canonical = ""
        # 同一 JWT sub 下优先保留用户资料/网页授权得到的原生账号 ID，避免本地 cookie 的 sub 造成重复卡。
        for a in members:
            ident = str(a.get("uid") or a.get("id") or "")
            if ident and ident not in subs:
                canonical = ident
                break
        if canonical:
            out["id"] = canonical
            out["account_id"] = canonical
            out["dedupe_key"] = canonical
            out["uid"] = canonical
        if not out.get("subject"):
            out["subject"] = next(iter(subs), "")
        out_list.append(out)
    return out_list


def read_accounts(force: bool = False, strict: bool = False) -> list[dict]:
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if hit and not force and now - hit[0] < _TTL:
            return [dict(a) for a in hit[1]]
    local: list[dict] = []
    try:
        local = read_local_accounts(force=force)
    except Exception:
        if strict:
            raise
    imported = _imported(strict=strict)
    out = _merge_accounts(local, imported, now)
    with _LOCK:
        _CACHE[PLATFORM] = (now, [dict(a) for a in out])
    return out


def account_ids_for_subject(subject: str) -> set[str]:
    """按 JWT sub 返回合并后的规范账号 ID（只读账号库，不触发浏览器 Cookie 扫描）。"""
    subject = str(subject or "").strip()
    if not subject:
        return set()
    out: set[str] = set()
    try:
        imported = _imported()
    except Exception:
        imported = []
    for acc in _merge_accounts([], imported, time.time()):
        if str(acc.get("subject") or "") == subject:
            for val in (acc.get("id"), acc.get("uid")):
                if val:
                    out.add(str(val))
    return out


def find_account(account_id: str, force: bool = True) -> dict | None:
    target = str(account_id or "")
    for acc in read_accounts(force=force):
        if (str(acc.get("id")) == target or str(acc.get("uid")) == target
                or str(acc.get("subject") or "") == target):
            return acc
    return None


def _identity_for_account(account_id: str) -> tuple[str, str]:
    """在不触发浏览器扫描的前提下，查询指定账号已有的 subject 与显示名。"""
    target = str(account_id or "").strip()
    if not target:
        return "", ""

    def _match(a: dict) -> bool:
        if not isinstance(a, dict):
            return False
        keys = ("id", "uid", "account_id", "dedupe_key", "subject")
        return target in {str(a.get(k) or "").strip() for k in keys}

    candidates: list[dict] = []
    try:
        candidates.extend(_imported())
    except Exception:
        pass
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if hit:
            candidates.extend(dict(a) for a in hit[1])
    try:
        candidates.extend(_read_auth_file_accounts(force=False))
    except Exception:
        pass
    for a in candidates:
        if _match(a):
            return (subject_of(a), str(a.get("name") or "").strip())
    return "", ""


def _persist_account(acc: dict) -> None:
    """保存/更新导入副本：复用已有行的去重键与规范账号 ID，并保留已有 extra 元数据。"""
    try:
        from . import store
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, PLATFORM)
            uid = str(acc.get("uid") or acc.get("id") or "").strip()
            aid = str(acc.get("id") or acc.get("uid") or "").strip()
            dkey = str(acc.get("dedupe_key") or "").strip()
            subj = subject_of(acc)
            target = None
            if dkey:
                target = next((r for r in rows if str(r.get("dedupe_key") or "") == dkey), None)
            if target is None:
                target = next((r for r in rows
                               if (aid and str(r.get("account_id") or "") == aid)
                               or (uid and str(r.get("uid") or "") == uid)), None)
            if target is None and subj:
                def _row_subject(r: dict) -> str:
                    return (_jwt_subject(r.get("access_token") or "")
                            or _jwt_subject(r.get("refresh_token") or ""))
                target = next((r for r in rows if _row_subject(r) == subj), None)
            t_aid = str((target or {}).get("account_id") or "").strip()
            t_uid = str((target or {}).get("uid") or "").strip()
            # 已有行保存了数值规范账号 ID 时保留；旧行仍是 JWT sub 时允许升级为数值 ID。
            account_id = t_aid if (t_aid and t_aid != subj) else (aid or t_aid or uid)
            save_uid = t_uid if (t_uid and t_uid != subj) else (uid or t_uid or account_id)
            dedupe_key = str((target or {}).get("dedupe_key") or dkey or save_uid or account_id)
            old_extra = (target or {}).get("extra")
            extra = dict(old_extra) if isinstance(old_extra, dict) else {}
            extra.update({
                "region": "cn",
                "source": str(acc.get("source") or extra.get("source") or "local"),
            })
            store.save_imported_account(conn, PLATFORM, {
                "dedupe_key": dedupe_key,
                "account_id": account_id,
                "uid": save_uid,
                "name": str(acc.get("name") or (target or {}).get("name") or ""),
                "email": str(acc.get("email") or (target or {}).get("email") or ""),
                "access_token": str(acc.get("access_token") or ""),
                "refresh_token": str(acc.get("refresh_token") or ""),
                "token_type": "Bearer",
                "extra": extra,
                "expires_at": int(acc.get("expires_at") or 0),
                "refresh_expires_at": int(acc.get("refresh_expires_at") or 0),
            })
        finally:
            conn.close()
    except Exception:
        pass


def _update_cache(acc: dict) -> None:
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if not hit:
            return
        lst = hit[1]
        for i, a in enumerate(lst):
            if str(a.get("id")) == str(acc.get("id")):
                lst[i] = dict(acc)
                return
        lst.append(dict(acc))


def _is_iam_token(token: str) -> bool:
    iss = _jwt_payload(token).get("iss")
    return isinstance(iss, str) and iss.endswith("/iam")


def _refresh_lock(key: str) -> threading.Lock:
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[key] = lock
        return lock


def _refresh_auth_error(msg, code=None) -> bool:
    cs = str(code or "").strip().upper()
    if cs in ("401", "403", "200001", "200003", "AUTH_UNAUTHORIZED", "AUTH_TOKEN_EXPIRED", "TOKEN_EXPIRED", "UNAUTHORIZED"):
        return True
    s = str(msg or "").lower()
    return any(k in s for k in (
        "invalid refresh", "refresh token", "refresh_token", "expired", "unauthorized",
        "forbidden", "未登录", "登录已过期", "登录已失效", "失效", "无效",
    ))


def _remember_refresh(acc: dict, aid: str) -> None:
    with _REFRESH_LOCKS_GUARD:
        now = time.time()
        stale = [k for k, v in _LAST_REFRESH.items() if now - float(v.get("at") or 0) > 3600]
        for k in stale:
            _LAST_REFRESH.pop(k, None)
        record = {k: acc.get(k) for k in (
            "id", "account_id", "uid", "name", "email", "access_token", "refresh_token",
            "expires_at", "refresh_expires_at", "source",
        )}
        record["at"] = now
        _LAST_REFRESH[aid] = record


def _adopt_latest_credentials(acc: dict, now: float) -> bool:
    """拿到刷新锁后重新读取近期刷新结果、缓存或库里的最新凭据。"""
    aid = str(acc.get("id") or acc.get("account_id") or acc.get("uid") or "")
    if not aid:
        return False
    cand = None
    with _REFRESH_LOCKS_GUARD:
        recent = _LAST_REFRESH.get(aid)
        if recent and now - float(recent.get("at") or 0) < 120:
            cand = dict(recent)
    if cand is None:
        with _LOCK:
            hit = _CACHE.get(PLATFORM)
            if hit:
                for a in hit[1]:
                    if str(a.get("id") or a.get("uid") or "") == aid:
                        cand = dict(a)
                        break
    if cand is None:
        try:
            for a in _imported():
                if str(a.get("id") or a.get("uid") or "") == aid:
                    cand = a
                    break
        except Exception:
            cand = None
    if not cand:
        return False
    changed = False
    cand_tok = str(cand.get("access_token") or "")
    acc_tok = str(acc.get("access_token") or "")
    cand_exp = int(cand.get("expires_at") or 0)
    acc_exp = int(acc.get("expires_at") or 0)
    cand_fresh = bool(cand_tok) and (not cand_exp or cand_exp > now + 120)
    if cand_tok and cand_tok != acc_tok and (cand_exp >= acc_exp or cand_fresh):
        acc["access_token"] = cand_tok
        if cand_exp:
            acc["expires_at"] = cand_exp
        if cand.get("source"):
            acc["source"] = cand.get("source")
        changed = True
    cand_rt = str(cand.get("refresh_token") or "")
    acc_rt = str(acc.get("refresh_token") or "")
    cand_rexp = int(cand.get("refresh_expires_at") or 0)
    if cand_rt and (not acc_rt or (cand_rt != acc_rt and cand_rexp >= int(acc.get("refresh_expires_at") or 0))):
        acc["refresh_token"] = cand_rt
        if cand_rexp:
            acc["refresh_expires_at"] = cand_rexp
        changed = True
    return changed


def _refresh_token(acc: dict, force: bool = False) -> dict:
    aid = str(acc.get("id") or acc.get("account_id") or acc.get("uid") or "") or "default"
    with _refresh_lock(aid):
        now = time.time()
        old_tok = str(acc.get("access_token") or "")
        _adopt_latest_credentials(acc, now)
        tok = str(acc.get("access_token") or "")
        exp = int(acc.get("expires_at") or 0)
        fresh = bool(tok) and (not exp or exp > now + 120)
        with _REFRESH_LOCKS_GUARD:
            recent = _LAST_REFRESH.get(aid)
            just_refreshed = bool(recent and time.time() - float(recent.get("at") or 0) < 30)
        if fresh and (not force or tok != old_tok or just_refreshed):
            return {"ok": True, "refreshed": False, "coalesced": True}
        rt = _clean_token(acc.get("refresh_token"))
        token = _clean_token(tok)
        if not rt:
            return {"ok": False, "auth": True, "error": "小浣熊登录已过期，请打开商汤小浣熊客户端重新登录"}
        if token and _is_iam_token(token):
            # IAM 签发的桌面端 token 无有效续期路径（/refresh 返回同一张 JWT）
            return {"ok": False, "auth": True, "error": "小浣熊登录已过期，请打开商汤小浣熊客户端重新登录"}
        body = json.dumps({"refresh_token": rt}).encode("utf-8")
        req = urllib.request.Request(
            ORIGIN + REFRESH_PATH, data=body, method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _UA_DESKTOP},
        )
        try:
            with urllib.request.urlopen(req, timeout=25, context=_ssl_ctx()) as r:
                payload = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8", errors="replace") or "{}")
            except Exception:
                payload = {}
            msg = str(payload.get("message") or (payload.get("error") or {}).get("message") or f"HTTP {e.code}")
            auth = e.code in (401, 403) or (e.code == 400 and _refresh_auth_error(msg))
            return {"ok": False, "auth": auth, "error": f"小浣熊登录续期失败：{msg}"}
        except Exception as exc:
            return {"ok": False, "auth": False, "error": f"小浣熊登录续期失败（网络）：{exc}"}
        if not isinstance(payload, dict):
            return {"ok": False, "auth": False, "error": "小浣熊登录续期响应格式异常"}
        if payload.get("code") not in (None, 0, "0") or payload.get("success") is False:
            msg = str(payload.get("message") or payload.get("msg") or f"code={payload.get('code')}")
            auth = _refresh_auth_error(msg, payload.get("code"))
            return {"ok": False, "auth": auth, "error": f"小浣熊登录续期失败：{msg}"}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        new_tok = _clean_token(data.get("access_token") or data.get("accessToken"))
        if not new_tok:
            return {"ok": False, "auth": False, "error": "小浣熊登录续期响应缺少 access_token"}
        new_rt = _clean_token(data.get("refresh_token") or data.get("refreshToken")) or rt
        new_exp = _parse_ts(_jwt_payload(new_tok).get("exp"))
        if new_exp:
            acc["expires_at"] = new_exp
        elif new_tok != token or int(acc.get("expires_at") or 0) <= now:
            # 不透明 token 未携带 exp 时给出保守有效期，避免每次请求都判定过期重复续期。
            acc["expires_at"] = int(now + 3600)
        acc["access_token"] = new_tok
        acc["refresh_token"] = new_rt
        if new_rt != rt:
            acc["refresh_token"] = new_rt
            new_rexp = _parse_ts(_jwt_payload(new_rt).get("exp"))
            if new_rexp:
                acc["refresh_expires_at"] = new_rexp
        _persist_account(acc)
        _update_cache(acc)
        _remember_refresh(acc, aid)
        return {"ok": True, "refreshed": True}


def _adopt_local(acc: dict) -> bool:
    """本机客户端刷新后 auth.json 会更新，优先采用本机较新的 token。"""
    if str(acc.get("source") or "") != "local":
        return False
    uid = str(acc.get("uid") or acc.get("id") or "")
    aid = str(acc.get("id") or "")
    subj = subject_of(acc)
    try:
        local = read_local_accounts(force=False)
    except Exception:
        local = []

    def _same_local(x: dict) -> bool:
        if str(x.get("source") or "") != "local":
            return False
        if uid and str(x.get("uid") or "") == uid:
            return True
        if aid and str(x.get("id") or "") == aid:
            return True
        return bool(subj and subject_of(x) == subj)

    rec = next((x for x in local if _same_local(x)), None)
    if not rec:
        return False
    new_tok = rec.get("access_token") or ""
    if not new_tok or new_tok == acc.get("access_token"):
        return False
    exp = int(rec.get("expires_at") or 0)
    if exp and exp <= time.time() + 30:
        return False
    acc["access_token"] = new_tok
    if rec.get("refresh_token"):
        acc["refresh_token"] = rec["refresh_token"]
    acc["expires_at"] = exp or acc.get("expires_at") or 0
    acc["refresh_expires_at"] = int(rec.get("refresh_expires_at") or acc.get("refresh_expires_at") or 0)
    _persist_account(acc)
    _update_cache(acc)
    return True


def _ensure_token(acc: dict, force: bool = False) -> dict:
    now = time.time()
    exp = int(acc.get("expires_at") or 0)
    tok = str(acc.get("access_token") or "")
    fresh = bool(tok) and (not exp or exp > now + 120)
    if fresh and not force:
        return {"ok": True, "refreshed": False}
    before = tok
    if _adopt_local(acc):
        now = time.time()
        exp = int(acc.get("expires_at") or 0)
        tok = str(acc.get("access_token") or "")
        fresh = bool(tok) and (not exp or exp > now + 120)
        if fresh:
            return {"ok": True, "refreshed": False, "adopted": tok != before}
    if acc.get("refresh_token"):
        res = _refresh_token(acc, force=force)
        if res.get("ok"):
            return res
        still_valid = bool(tok) and (not exp or exp > now)
        if still_valid and not force:
            return {"ok": True, "refreshed": False, "warning": res.get("error")}
        is_auth = bool(res.get("auth"))
        return {"ok": False, "auth": is_auth, "refreshed": False,
                "error": "小浣熊登录已过期，请打开商汤小浣熊客户端重新登录" if is_auth
                else (res.get("error") or "刷新小浣熊登录态失败，请稍后重试")}
    if not tok or (exp and exp <= now):
        return {"ok": False, "auth": True, "refreshed": False,
                "error": "小浣熊登录已过期，请打开商汤小浣熊客户端重新登录"}
    return {"ok": True, "refreshed": False}


# ---------- 请求头 ----------

def _arch_name() -> str:
    m = platform.machine().lower()
    if m in ("arm64", "aarch64"):
        return "arm64"
    if m in ("x86_64", "amd64"):
        return "x64"
    return m or "unknown"


def _os_name() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("win"):
        return "windows"
    return "linux"


def _stainless_os() -> str:
    return {"macos": "MacOS", "windows": "Windows", "linux": "Linux"}.get(_os_name(), "Unknown")


def _device_id(acc: dict) -> str:
    uid = str(acc.get("uid") or acc.get("id") or "")
    if not uid:
        uid = "token:" + hashlib.sha256(str(acc.get("access_token") or "").encode()).hexdigest()[:16]
    seed = f"raccoon-device:{uid}"
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    head, tail = h[:16], h[16:48]
    return f"dev{head}-{tail[:8]}-{tail[8:12]}-{tail[12:16]}-{tail[16:20]}-{tail[20:32]}"


def _headers(acc: dict, heartbeat: bool = False) -> dict:
    token = str(acc.get("access_token") or "")
    source = str(acc.get("source") or "local")
    if source == "local":
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": _UA_DESKTOP,
            "X-Stainless-Lang": "python",
            "X-Stainless-Package-Version": "2.8.0",
            "X-Stainless-OS": _stainless_os(),
            "X-Stainless-Arch": _arch_name() if not (_os_name() == "windows" and _arch_name() == "x64") else "other:amd64",
            "X-Stainless-Runtime": "CPython",
            "X-Stainless-Runtime-Version": "3.12.13",
            "X-Stainless-Async": "async:asyncio",
            "X-Stainless-Retry-Count": "0",
            "X-Stainless-Read-Timeout": "600.0",
            "X-Client-Name": "@raccoon/office-desktop",
            "X-Client-Platform": f"desktop-{_os_name()}-{_arch_name()}",
            "X-Client-Version": CLIENT_VERSION,
            "X-Client-Channel": "official",
            "X-Client-OS-Version": platform.release(),
        }
    else:
        headers = {
            "accept": "application/json",
            "authorization": f"Bearer {token}",
            "cookie": f"xhx_token={token}",
            "origin": ORIGIN,
            "referer": f"{ORIGIN}/work/home",
            "user-agent": _UA_WEB,
        }
    if heartbeat:
        # 保留桌面端身份头（X-Client-Name 等），不要用简化值覆盖官方 X-Client-Version/Platform。
        headers.setdefault("content-type", "application/json")
        if source == "local":
            if not any(k.lower() == "x-client-platform" for k in headers):
                headers["X-Client-Platform"] = f"desktop-{_os_name()}-{_arch_name()}"
            if not any(k.lower() == "x-client-version" for k in headers):
                headers["X-Client-Version"] = CLIENT_VERSION
            headers.setdefault("X-Client-Name", "@raccoon/office-desktop")
            headers.setdefault("X-Client-Channel", "official")
        else:
            headers["x-client-platform"] = "web"
            headers["x-client-version"] = ""
        headers["x-client-device-id"] = _device_id(acc)
    return headers


def _send_once(acc: dict, method: str, url: str, data, timeout: int, heartbeat: bool) -> dict:
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=_headers(acc, heartbeat=heartbeat))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            raw = r.read().decode("utf-8", errors="replace") or "{}"
            try:
                payload = json.loads(raw)
            except ValueError:
                return {"ok": False, "auth": False, "code": r.status, "message": f"返回内容无法解析：{raw[:120]}"}
            status = r.status
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", errors="replace") or "{}"
            payload = json.loads(raw)
        except Exception:
            payload = {}
        status = e.code
    except Exception as exc:
        return {"ok": False, "auth": False, "code": 0, "message": f"网络请求失败：{exc}"}
    if not isinstance(payload, dict):
        return {"ok": False, "auth": False, "code": status, "message": "返回格式异常", "raw": {}}
    raw_error = payload.get("error")
    err = raw_error if isinstance(raw_error, dict) else {}
    code = payload.get("code")
    if code is None:
        code = err.get("code")
    raw_error_text = raw_error.strip() if isinstance(raw_error, str) else ""
    if code is None and raw_error_text:
        code = raw_error_text
    code_s = str(code) if code is not None else ""
    err_text = raw_error_text if raw_error_text and raw_error_text != code_s else ""
    msg = str(payload.get("message") or err.get("message") or err_text or payload.get("msg") or "")
    if code_s == "AGREEMENT_REQUIRED":
        return {"ok": False, "auth": False, "code": code, "message": msg or "请先在小浣熊客户端或网页版同意 RaccoonWork 服务条款", "raw": payload}
    if code_s == "AUTH_ACCOUNT_DISABLED":
        return {"ok": False, "auth": False, "code": code, "message": msg or "小浣熊账号已被禁用，请联系小浣熊客服", "raw": payload}
    if status == 401 or code_s in ("200001", "200003", "AUTH_UNAUTHORIZED", "AUTH_TOKEN_EXPIRED", "TOKEN_EXPIRED", "UNAUTHORIZED"):
        return {"ok": False, "auth": True, "code": status or code, "message": "小浣熊登录已过期，请打开商汤小浣熊客户端重新登录", "raw": payload}
    if code_s in ("200108", "200109"):
        return {"ok": False, "auth": False, "code": code, "risk": True, "raw": payload,
                "message": msg or "小浣熊账号触发风控限制（200109），请稍后手动处理"}
    if status == 429:
        return {"ok": False, "auth": False, "code": 429, "message": msg or "小浣熊接口请求过于频繁，请稍后重试", "raw": payload}
    if status >= 400:
        return {"ok": False, "auth": False, "code": status, "message": msg or f"HTTP {status}", "raw": payload}
    if isinstance(code, int) and code != 0:
        return {"ok": False, "auth": False, "code": code, "message": msg or f"小浣熊接口返回异常 code={code}", "raw": payload}
    if isinstance(code, str) and code_s not in ("", "0", "OK", "ok", "SUCCESS"):
        return {"ok": False, "auth": False, "code": code, "message": msg or f"小浣熊接口返回异常 code={code}", "raw": payload}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    return {"ok": True, "data": data if isinstance(data, dict) else {}, "raw": payload}


def _request(acc: dict, method: str, path: str, body: dict | None = None,
             timeout: int = 20, heartbeat: bool = False) -> dict:
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        auth = bool(ens.get("auth"))
        return {"ok": False, "auth": auth, "code": 401 if auth else 0, "message": ens.get("error") or "小浣熊登录已过期"}
    url = path if path.startswith("http") else ORIGIN + path
    data = None
    if method.upper() != "GET":
        data = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
    used_tok = str(acc.get("access_token") or "")
    res = _send_once(acc, method, url, data, timeout, heartbeat)
    # 访问令牌可能被服务端提前撤销/过期：遇到鉴权失败时若可刷新，强制续期一次后重试。
    if res.get("auth") and acc.get("refresh_token") and not _is_iam_token(used_tok) and not ens.get("refreshed"):
        ens2 = _ensure_token(acc, force=True)
        new_tok = str(acc.get("access_token") or "")
        if ens2.get("ok") and (ens2.get("refreshed") or (new_tok and new_tok != used_tok)):
            res = _send_once(acc, method, url, data, timeout, heartbeat)
    return res


# ---------- 每日积分 / 登录心跳 ----------

def _beijing_day(ts_ms: float | None = None) -> str:
    if ts_ms is None:
        now = datetime.now(timezone.utc) + timedelta(hours=8)
        return now.strftime("%Y-%m-%d")
    dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc) + timedelta(hours=8)
    return dt.strftime("%Y-%m-%d")


def _claim_status(info: dict) -> tuple[str, float | None]:
    c = (info or {}).get("daily_point_claim")
    if not isinstance(c, dict) or c.get("enabled") is not True:
        return "", None
    st = str(c.get("status") or "").strip().lower()
    if st not in ("claimable", "claimed"):
        return "", None
    credit = None
    for k in ("points", "amount", "value", "daily_points"):
        v = c.get(k)
        if v is not None and v != "" and not isinstance(v, bool):
            try:
                credit = float(v)
                break
            except (TypeError, ValueError):
                pass
    return st, credit


def _bills_items(acc: dict, timeout: int = 20) -> tuple[list[dict] | None, str]:
    last_err = ""
    for path in BILLS_PATHS:
        res = _request(acc, "GET", path, timeout=timeout)
        if res.get("ok"):
            data = res.get("data") or {}
            items = data.get("items") if isinstance(data, dict) else None
            return (items if isinstance(items, list) else []), ""
        if res.get("auth"):
            return None, res.get("message") or "登录已过期"
        last_err = res.get("message") or "流水查询失败"
    return None, last_err


def _today_grant(items: list[dict] | None) -> dict | None:
    if not items:
        return None
    today = _beijing_day()
    for it in items:
        if not isinstance(it, dict):
            continue
        bt = str(it.get("biz_type") or "").lower()
        if bt != "daily_grant":
            continue
        raw_at = it.get("grant_at") or it.get("created_at") or it.get("createdAt")
        ms = 0
        if raw_at:
            if isinstance(raw_at, (int, float)) or str(raw_at).isdigit():
                ms = float(raw_at)
                if ms < 1e12:
                    ms *= 1000
            else:
                try:
                    dt = datetime.fromisoformat(str(raw_at).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    ms = dt.timestamp() * 1000
                except Exception:
                    ms = 0
        if ms and _beijing_day(ms) == today:
            return it
    return None


def _credit_from_grant(item: dict | None) -> float | int | None:
    if not isinstance(item, dict):
        return None
    for k in ("points", "amount", "value"):
        v = item.get(k)
        if v is not None and v != "" and not isinstance(v, bool):
            try:
                num = float(v)
                return int(num) if num.is_integer() else num
            except (TypeError, ValueError):
                pass
    return None


def _welfare_state(acc: dict) -> dict:
    setting = _request(acc, "GET", SETTING_PATH)
    setting_err = ""
    daily_disabled = False
    if setting.get("ok"):
        sdata = setting.get("data") or {}
        c = sdata.get("daily_point_claim") if isinstance(sdata.get("daily_point_claim"), dict) else None
        if isinstance(c, dict) and c.get("enabled") is False:
            daily_disabled = True
        st, credit = _claim_status(sdata)
        if st == "claimed":
            return {"ok": True, "active": True, "today_checked_in": True,
                    "today_claimable": False, "today_credit": credit or FREE_DAILY_POINTS,
                    "manual_required": False, "source": "setting"}
        if st == "claimable":
            return {"ok": True, "active": True, "today_checked_in": False,
                    "today_claimable": True, "today_credit": credit or FREE_DAILY_POINTS,
                    "manual_required": True, "source": "setting"}
    elif setting.get("auth"):
        return {"ok": False, "auth": True, "code": setting.get("code"),
                "message": setting.get("message") or "小浣熊登录已过期"}
    else:
        setting_err = setting.get("message") or ""
    items, bills_err = _bills_items(acc)
    if items is None:
        if bills_err and not setting_err and not daily_disabled:
            return {"ok": False, "auth": False, "code": 0, "message": bills_err or "查询小浣熊每日积分状态失败"}
        if setting_err and not daily_disabled:
            return {"ok": False, "auth": False, "code": setting.get("code"),
                    "message": setting_err or "查询小浣熊每日积分状态失败"}
        if daily_disabled:
            return {"ok": True, "active": False, "today_checked_in": False, "today_claimable": False,
                    "today_credit": None, "manual_required": False, "disabled": True, "source": "setting",
                    "message": "小浣熊每日积分功能当前未开启"}
        return {"ok": True, "active": True, "today_checked_in": False, "today_claimable": True,
                "today_credit": FREE_DAILY_POINTS, "manual_required": True, "source": "bills"}
    grant = _today_grant(items)
    if grant is not None:
        return {"ok": True, "active": True, "today_checked_in": True, "today_claimable": False,
                "today_credit": _credit_from_grant(grant) or FREE_DAILY_POINTS,
                "manual_required": False, "source": "bills"}
    if daily_disabled:
        return {"ok": True, "active": False, "today_checked_in": False, "today_claimable": False,
                "today_credit": None, "manual_required": False, "disabled": True, "source": "setting",
                "message": "小浣熊每日积分功能当前未开启"}
    return {"ok": True, "active": True, "today_checked_in": False, "today_claimable": True,
            "today_credit": FREE_DAILY_POINTS, "manual_required": True, "source": "bills"}


def status_for(acc: dict) -> dict:
    st = _welfare_state(acc)
    if not st.get("ok"):
        auth = bool(st.get("auth"))
        return {"ok": False, "auth": auth, "code": st.get("code") or (401 if auth else 0),
                "message": st.get("message") or "查询小浣熊每日积分状态失败"}
    manual = bool(st.get("manual_required"))
    return {
        "ok": True,
        "active": bool(st.get("active")) and not manual,
        "today_checked_in": bool(st.get("today_checked_in")),
        "today_claimable": bool(st.get("today_claimable")),
        "today_credit": st.get("today_credit"),
        "manual_required": manual,
        "disabled": bool(st.get("disabled")),
        "message": str(st.get("message") or (MANUAL_CLAIM_MSG if manual else "")),
    }


def _heartbeat(acc: dict) -> dict:
    return _request(acc, "POST", HEARTBEAT_PATH, body={}, heartbeat=True)


def checkin_account(platform: str, acc: dict) -> dict:
    """小浣熊每日积分：查询/心跳确认；需验证码的每日领取会如实提示手动领取。"""
    st = _welfare_state(acc)
    if not st.get("ok"):
        auth = bool(st.get("auth"))
        return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                "code": st.get("code"), "message": st.get("message") or "查询小浣熊签到状态失败"}
    if st.get("today_checked_in"):
        return {"ok": True, "status": "already_checked", "active": True, "today_checked_in": True,
                "credit": st.get("today_credit"), "message": "今日每日积分已领取"}
    if st.get("disabled"):
        return {"ok": True, "status": "inactive", "active": False, "manual_required": False,
                "message": st.get("message") or "小浣熊每日积分功能当前未开启"}
    hb = _heartbeat(acc)
    if not hb.get("ok") and hb.get("auth"):
        return {"ok": False, "status": "invalid", "auth": True,
                "message": hb.get("message") or "小浣熊登录已过期，请打开商汤小浣熊客户端重新登录"}
    st2 = _welfare_state(acc)
    if st2.get("ok") and st2.get("today_checked_in"):
        credit = st2.get("today_credit")
        tail = f" +{credit} 积分" if credit is not None else ""
        return {"ok": True, "status": "success", "active": True, "today_checked_in": True,
                "credit": credit, "message": f"已发送登录心跳，今日每日积分已到账{tail}".strip()}
    if st2.get("ok") and st2.get("disabled"):
        return {"ok": True, "status": "inactive", "active": False, "manual_required": False,
                "message": st2.get("message") or "小浣熊每日积分功能当前未开启"}
    if st2.get("ok") and st2.get("manual_required"):
        msg = MANUAL_CLAIM_MSG
        if hb.get("ok"):
            msg += "；已发送登录心跳续期"
        # 登录心跳为 best-effort 续期；失败不影响今日官方验证领取，不在签到结果中误报为失败。
        return {"ok": True, "status": "inactive", "active": False, "manual_required": True,
                "credit": None, "message": msg}
    if not hb.get("ok"):
        return {"ok": False, "status": "failed",
                "message": f"小浣熊登录心跳失败：{hb.get('message') or '未知错误'}"}
    return {"ok": True, "status": "inactive", "active": False, "manual_required": True,
            "message": "今日暂未查询到每日积分入账，请在小浣熊客户端或网页版确认领取"}


def checkin_one(platform: str, account_id: str) -> dict:
    acc = find_account(account_id, force=True)
    if not acc:
        return {"ok": False, "status": "invalid", "auth": True,
                "message": "未找到该账号的登录凭据，请打开商汤小浣熊客户端重新登录"}
    res = checkin_account(platform, acc)
    res["account_id"] = account_id
    res["name"] = acc["name"]
    return res


def refresh_status(platform: str) -> dict:
    accounts = read_accounts(force=True)
    if not accounts:
        return {"ok": True, "items": {}}
    with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as ex:
        states = dict(zip([a["id"] for a in accounts], ex.map(lambda a: status_for(a), accounts)))
    return {"ok": True, "items": states, "today": date.today().isoformat()}


def persist_status(conn, items: dict, today: str | None = None) -> None:
    from . import ro_common
    ro_common.write_status(conn, PLATFORM, items, today,
                           already_msg="今日每日积分已领取",
                           inactive_msg="当前不可签到",
                           auth_default_msg="小浣熊登录已过期，请打开商汤小浣熊客户端重新登录",
                           checked_by_status=False,
                           inactive_uses_st_message=True,
                           manual_required_inactive=True,
                           manual_required_msg=MANUAL_CLAIM_MSG,
                           clear_mode="xhx")


# ---------- 额度 / 积分余额 ----------

def _num(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        n = float(v)
        return round(n, 2) if not float(n).is_integer() else int(n)
    except (TypeError, ValueError):
        return None


_BUCKET_LABEL = {
    "daily": "每日积分",
    "monthly": "每月积分",
    "reward": "奖励积分",
    "topup": "充值积分",
    "enterprise": "企业充值积分",
}
_BUCKET_VALIDITY = {
    "daily": "有效期 7 天",
    "monthly": "按订阅周期",
    "reward": "有效期 1 年",
    "topup": "永久有效",
    "enterprise": "按企业规则",
}
_LOT_SKIP_WORDS = ("consume", "spend", "deduct", "expire", "refund", "reverse", "cancel")


def _round_num(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else round(f, 2)


def _parse_time_ms(value) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) or str(value).strip().isdigit():
        try:
            ms = float(value)
        except (TypeError, ValueError):
            return None
        if ms <= 0:
            return None
        return int(ms * 1000 if ms < 1e12 else ms)
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def _ms_to_iso(ms: int | None) -> str:
    if not ms:
        return ""
    tz8 = timezone(timedelta(hours=8))
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=tz8).isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def _add_months(dt: datetime, months: int) -> datetime:
    total = dt.month - 1 + months
    year = dt.year + total // 12
    month = total % 12 + 1
    leap = (year % 4 == 0 and year % 100 != 0) or year % 400 == 0
    days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return dt.replace(year=year, month=month, day=min(dt.day, days[month - 1]))


def _subtitle_expiry_ms(subtitle: str, base_ms: int | None) -> int | None:
    """流水未返回 expire_at 时，根据副标题「有效期 N 天/月/年」推算到期时间。"""
    if not subtitle or not base_ms:
        return None
    m = re.search(r"有效期\s*(\d+)\s*(天|日|个月|月|年)", str(subtitle))
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    if n <= 0:
        return None
    tz8 = timezone(timedelta(hours=8))
    try:
        base_dt = datetime.fromtimestamp(float(base_ms) / 1000.0, tz=tz8)
    except (TypeError, ValueError, OSError):
        return None
    if unit in ("天", "日"):
        end_dt = base_dt + timedelta(days=n - 1)
    elif unit in ("个月", "月"):
        end_dt = _add_months(base_dt, n) - timedelta(days=1)
    else:
        end_dt = _add_months(base_dt, n * 12) - timedelta(days=1)
    end_dt = end_dt.replace(hour=23, minute=59, second=59, microsecond=0)
    return int(end_dt.timestamp() * 1000)


def _biz_bucket(biz_type: str) -> str:
    bt = str(biz_type or "").strip().lower()
    if not bt:
        return ""
    if "enterprise" in bt:
        return "enterprise"
    if "daily" in bt:
        return "daily"
    if "monthly" in bt:
        return "monthly"
    if "reward" in bt or "bonus" in bt or "gift" in bt:
        return "reward"
    if "topup" in bt or "recharge" in bt or "purchase" in bt or "charge" in bt:
        return "topup"
    return ""


def _is_grant_lot(item: dict) -> bool:
    bt = str(item.get("biz_type") or "").strip().lower()
    if not bt or any(w in bt for w in _LOT_SKIP_WORDS):
        return False
    pts = _num(item.get("points"))
    if pts is None or pts <= 0:
        return False
    return any(w in bt for w in ("grant", "reward", "topup", "bonus", "gift", "monthly", "daily", "charge"))


def _lot_group(item: dict, label: str) -> str:
    ev = str(item.get("event_name") or "").strip()
    if not ev:
        return ""
    if "·" in ev:
        ev = ev.split("·", 1)[1].strip()
    if not ev or ev == label or ev in ("每日积分领取", "积分发放", "奖励积分发放"):
        return ""
    return ev


def _account_created_ms(acc: dict, timeout: int) -> int | None:
    """读取账号注册时间；上游账单只保留近 3 个月，老账号看不到早期发放记录时用于估算。"""
    r = _request(acc, "GET", "/api/web/auth/v1/user_info", timeout=min(timeout, 15))
    if not r.get("ok"):
        return None
    return _parse_time_ms((r.get("data") or {}).get("created_at"))


def _reward_estimate_ms(created_ms: int | None) -> int | None:
    """奖励积分有效期 1 年：按注册日估算最早到期时间（含发放日，到期日 23:59:59）。"""
    if not created_ms:
        return None
    tz8 = timezone(timedelta(hours=8))
    try:
        base_dt = datetime.fromtimestamp(float(created_ms) / 1000.0, tz=tz8)
    except (TypeError, ValueError, OSError):
        return None
    end_dt = _add_months(base_dt, 12) - timedelta(days=1)
    end_dt = end_dt.replace(hour=23, minute=59, second=59, microsecond=0)
    return int(end_dt.timestamp() * 1000)


def _expiry_packages(acc: dict, data: dict, timeout: int) -> tuple[list[dict], str]:
    """按余额构成生成带到期时间的积分包；账单缺失时给出规则说明/注册日估算。"""
    buckets = (
        ("daily", "每日积分", _num(data.get("daily_points")), False),
        ("monthly", "每月积分", _num(data.get("monthly_points")), True),
        ("reward", "奖励积分", _num(data.get("reward_points")), False),
        ("topup", "充值积分", _num(data.get("topup_points")), False),
        ("enterprise", "企业充值积分", _num(data.get("enterprise_topup_points")), False),
    )
    items, err = _bills_items(acc, timeout=timeout)
    items = items or []
    now_ms = int(time.time() * 1000)
    lots_by_bucket: dict[str, list[dict]] = {}
    for it in items:
        if not isinstance(it, dict) or not _is_grant_lot(it):
            continue
        bkey = _biz_bucket(it.get("biz_type"))
        if not bkey:
            continue
        pts = _num(it.get("points"))
        if pts is None or pts <= 0:
            continue
        base_ms = (_parse_time_ms(it.get("grant_at"))
                   or _parse_time_ms(it.get("created_at"))
                   or _parse_time_ms(it.get("createdAt")))
        exp_ms = _parse_time_ms(it.get("expire_at") or it.get("expireAt") or it.get("expires_at"))
        derived = False
        if not exp_ms:
            exp_ms = _subtitle_expiry_ms(it.get("subtitle") or "", base_ms)
            derived = bool(exp_ms)
        if exp_ms and exp_ms <= now_ms:
            continue
        lots_by_bucket.setdefault(bkey, []).append({
            "points": float(pts),
            "expire_ms": exp_ms or 0,
            "derived": derived,
            "created": base_ms or 0,
            "group": _lot_group(it, _BUCKET_LABEL.get(bkey, "")),
        })
    pkgs: list[dict] = []
    created_checked = False
    created_ms = None
    for bkey, label, bal, monthly in buckets:
        if bal is None or bal <= 0:
            continue
        lots = sorted(lots_by_bucket.get(bkey, []),
                      key=lambda x: (x["expire_ms"] or 9_999_999_999_999, x["created"]))
        remain_to_alloc = float(bal)
        for lot in lots:
            if remain_to_alloc <= 0:
                break
            take = min(lot["points"], remain_to_alloc)
            if take <= 0:
                continue
            pkg = {"name": label, "remaining": _round_num(take),
                   "total": _round_num(lot["points"]), "monthly": monthly}
            if lot.get("group"):
                pkg["group"] = lot["group"]
            if lot["expire_ms"]:
                pkg["expire_at"] = _ms_to_iso(lot["expire_ms"])
                if lot.get("derived"):
                    pkg["expire_estimated"] = True
            pkgs.append(pkg)
            remain_to_alloc -= take
        if remain_to_alloc > 0:
            pkg = {"name": label, "remaining": _round_num(remain_to_alloc),
                   "total": _round_num(remain_to_alloc), "monthly": monthly}
            note = _BUCKET_VALIDITY.get(bkey, "")
            if bkey == "reward":
                # 上游账单只保留近 3 个月；更早的奖励积分记录查不到时按注册日估算 1 年有效期。
                if not created_checked:
                    created_ms = _account_created_ms(acc, timeout)
                    created_checked = True
                est_ms = _reward_estimate_ms(created_ms)
                if est_ms:
                    pkg["expire_at"] = _ms_to_iso(est_ms)
                    pkg["expire_estimated"] = True
                    pkg["group"] = "按注册日估算"
                elif note:
                    pkg["group"] = note
            elif note:
                pkg["group"] = note
            pkgs.append(pkg)
    return pkgs, err


def _ts_in_past(value) -> bool:
    ts = _parse_ts(value)
    return bool(ts and ts > 1_000_000_000 and ts <= time.time())


def _plan_label_from_office(office: dict) -> str:
    """把 entitlement_info 的 office.active_plan 转成会员标识（对齐小浣熊官方方案名称）。"""
    if not isinstance(office, dict):
        return ""
    active = office.get("active_plan") if isinstance(office.get("active_plan"), dict) else {}
    typ = str(active.get("type") or "").strip().lower()
    prov = str(active.get("provider_type") or "").strip().lower()
    name = _clean_name(active.get("name") or active.get("plan_name") or "")
    univ_exp = active.get("university_expired_at")
    sub_exp = active.get("subscription_expired_at")
    one_exp = active.get("one_time_purchase_expired_at")
    if name:
        return name
    if not typ or typ == "none":
        if office.get("pro_enable"):
            return "个人升级版"
        return "免费版"
    # 教育版：专享教育版（通过学校认证），到期后不再显示
    is_edu = any(k in typ for k in ("edu", "university", "campus")) or prov in ("edu", "university") or bool(univ_exp)
    if is_edu:
        if univ_exp and _ts_in_past(univ_exp):
            return "免费版"
        return "教育版"
    # 企业版/企业标准版
    if any(k in typ for k in ("enterprise", "team", "org", "b2b")) or any(k in prov for k in ("enterprise", "org", "b2b")):
        return "企业版"
    # 个人升级版（按月/季/年订阅或一次性购买）；到期后回落免费版
    if typ in ("subscription", "one_time", "personal", "pro", "upgrade", "vip", "premium") or prov in ("alipay", "wechat", "wxpay"):
        exp = one_exp if (typ == "one_time" or "one" in typ) else (sub_exp or one_exp)
        if exp and _ts_in_past(exp):
            return "免费版"
        return "个人升级版"
    # 其他未知付费套餐类型按个人升级版展示，避免暴露内部枚举
    return "个人升级版"


def quota(acc: dict, timeout: int = 20) -> dict:
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        auth = bool(ens.get("auth"))
        msg = ens.get("error") or ("小浣熊登录已过期，请打开商汤小浣熊客户端重新登录" if auth
                                   else "刷新小浣熊登录态失败，请稍后重试")
        return {"accountId": acc["id"], "platform": PLATFORM, "error": msg, "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": msg, "updatedAt": int(time.time())}}
    res = _request(acc, "GET", BALANCE_PATH, timeout=timeout)
    if not res.get("ok"):
        auth = bool(res.get("auth"))
        msg = res.get("message") or ("小浣熊登录已过期，请打开商汤小浣熊客户端重新登录" if auth
                                     else "额度查询失败")
        full = msg if auth else f"额度查询失败：{msg}"
        return {"accountId": acc["id"], "platform": PLATFORM, "error": full, "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": full, "updatedAt": int(time.time())}}
    data = res.get("data") or {}
    available = _num(data.get("available_points"))
    if available is None:
        available = _num(data.get("total_points") or data.get("points"))
    enterprise = _num(data.get("enterprise_topup_points"))
    user_category = str(data.get("user_category") or "")
    plan = ""
    ent_ok = False
    ent = _request(acc, "GET", ENTITLEMENT_PATH, timeout=min(timeout, 15))
    if ent.get("ok"):
        ent_ok = True
        ed = ent.get("data") or {}
        office = ed.get("office") if isinstance(ed.get("office"), dict) else (ed.get("code") if isinstance(ed.get("code"), dict) else {})
        plan = _plan_label_from_office(office)
    if not plan:
        plan = _clean_name(user_category) or ("免费版" if ent_ok else "")
    pkgs, _bills_err = _expiry_packages(acc, data, timeout)
    if not pkgs:
        daily_n = _num(data.get("daily_points"))
        if daily_n is not None and daily_n > 0:
            pkgs.append({"name": "每日积分", "remaining": daily_n, "total": daily_n, "monthly": False})
        if available is not None and available > 0:
            pkgs.append({"name": "可用积分", "remaining": available, "total": available})
        if enterprise is not None and enterprise > 0:
            pkgs.append({"name": "企业充值积分", "remaining": enterprise, "total": enterprise})
    if available is not None and pkgs:
        covered = 0.0
        for p in pkgs:
            try:
                covered += float(p.get("remaining") or 0)
            except (TypeError, ValueError):
                pass
        rest = round(float(available) - covered, 2)
        if rest > 0.01:
            pkgs.append({"name": "其他积分", "remaining": _round_num(rest), "total": _round_num(rest)})
    qdata = {
        "remainingCredits": available,
        "totalCredits": available,
        "packages": pkgs,
        "plan": plan,
        "specCode": user_category,
        "proExpiredAt": str(data.get("pro_office_expired_time") or ""),
    }
    if data.get("pro_office_expired_time"):
        qdata["resetDate"] = str(data.get("pro_office_expired_time"))
    status = "available" if available is not None else "ok"
    return {"accountId": acc["id"], "platform": PLATFORM,
            "quota": {"data": qdata, "status": status, "updatedAt": int(time.time())}}


def accounts_with_quota(force: bool = True) -> list[dict]:
    out = []
    for acc in read_accounts(force=force):
        raw = quota(acc)
        d = ((raw.get("quota") or {}).get("data") or {}) if isinstance(raw, dict) else {}
        out.append({"id": acc["id"], "name": acc["name"], "plan": d.get("plan"), "tags": [], "quota": raw})
    return out



# ---------- 每日积分官方验证领取页（loopback，验证码在真实浏览器完成） ----------

CLAIM_SCENE_ID = "1pkmy0x3"
CLAIM_CAPTCHA_PREFIX = "hk1r5l"
CLAIM_CAPTCHA_REGION = "cn"
# 自动任务可能在早上随机时间打开领取页，用户数小时后才回来操作，会话需覆盖全天
CLAIM_SESSION_TTL = 24 * 3600
# 调度触发的自动打开失败重试冷却（秒）；用户手动触发不受此限制
CLAIM_AUTO_RETRY_SECONDS = 300
# 并发触发自动打开时的在途保护窗口（秒）
CLAIM_OPENING_TIMEOUT = 30
_CLAIM_SESSIONS_KEY = "xhx_claim_sessions"
_CLAIM_AUTO_OPENED_KEY = "xhx_claim_auto_opened"
_CLAIM_SESSIONS: dict[str, dict] = {}
_CLAIM_LOCK = threading.Lock()
_CLAIM_AUTO_LOCK = threading.Lock()
_RUNTIME_PORT = 8765
_RUNTIME_PORT_LOCK = threading.Lock()


def set_runtime_port(port) -> None:
    """记录主服务实际监听端口，供自动任务构造本机领取页地址。"""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return
    if p <= 0:
        return
    global _RUNTIME_PORT
    with _RUNTIME_PORT_LOCK:
        _RUNTIME_PORT = p


def runtime_port() -> int:
    with _RUNTIME_PORT_LOCK:
        return _RUNTIME_PORT


def claim_page_url(key: str) -> str:
    return f"http://127.0.0.1:{runtime_port()}/xhx-claim?key={urllib.parse.quote(str(key or ''))}"


def _claim_meta_load(name: str) -> dict:
    """读取领取会话 / 自动打开记录的持久化 JSON；数据库不可用时降级为空。"""
    try:
        from . import store
        conn = store.connect()
        try:
            raw = store.meta_get(conn, name)
        finally:
            conn.close()
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _claim_meta_save(name: str, data: dict) -> None:
    try:
        from . import store
        conn = store.connect()
        try:
            store.meta_set(conn, name, json.dumps(data, ensure_ascii=False))
        finally:
            conn.close()
    except Exception:
        pass


def _claim_sessions_load() -> dict[str, dict]:
    """读取未过期的领取会话并同步内存缓存；调用方需持有 _CLAIM_LOCK。"""
    now = time.time()
    raw = _claim_meta_load(_CLAIM_SESSIONS_KEY)
    out: dict[str, dict] = {}
    for k, v in raw.items():
        if isinstance(v, dict) and now - float(v.get("created") or 0) <= CLAIM_SESSION_TTL:
            out[str(k)] = v
    if len(out) != len(raw):
        _claim_meta_save(_CLAIM_SESSIONS_KEY, out)
    _CLAIM_SESSIONS.clear()
    _CLAIM_SESSIONS.update(out)
    return out


def _claim_sessions_save(sessions: dict[str, dict]) -> None:
    """持久化领取会话并同步内存缓存；调用方需持有 _CLAIM_LOCK。"""
    _claim_meta_save(_CLAIM_SESSIONS_KEY, sessions)
    _CLAIM_SESSIONS.clear()
    _CLAIM_SESSIONS.update(sessions)


def _claim_drop_session(key: str) -> None:
    with _CLAIM_LOCK:
        sessions = _claim_sessions_load()
        if sessions.pop(key, None) is not None:
            _claim_sessions_save(sessions)


def _claim_auto_load(day: str) -> dict[str, dict]:
    """读取指定日期的自动打开记录（其他日期视为过期并丢弃）。"""
    raw = _claim_meta_load(_CLAIM_AUTO_OPENED_KEY)
    out: dict[str, dict] = {}
    for k, v in raw.items():
        if isinstance(v, dict) and str(v.get("date") or "") == day:
            out[str(k)] = v
    return out


def reset_auto_open_state() -> None:
    with _CLAIM_AUTO_LOCK:
        _claim_meta_save(_CLAIM_AUTO_OPENED_KEY, {})
def _claim_cleanup() -> None:
    with _CLAIM_LOCK:
        _claim_sessions_load()


def create_claim_session(account_id: str) -> dict:
    """创建一次性本机领取页会话，返回随机 key；页面只能经它调用受限领取接口。"""
    account_id = str(account_id or "").strip()
    if not account_id:
        return {"ok": False, "error": "缺少账号 ID"}
    acc = find_account(account_id, force=True)
    if not acc:
        return {"ok": False, "error": "未找到该账号的登录凭据，请打开商汤小浣熊客户端重新登录"}
    key = secrets.token_urlsafe(32)
    with _CLAIM_LOCK:
        sessions = _claim_sessions_load()
        sessions[key] = {"account_id": account_id, "created": time.time(),
                         "name": acc.get("name") or account_id}
        _claim_sessions_save(sessions)
    return {"ok": True, "key": key, "account_id": account_id,
            "name": acc.get("name") or account_id}


def _claim_session(key: str) -> dict | None:
    key = str(key or "").strip()
    if not key:
        return None
    now = time.time()
    with _CLAIM_LOCK:
        sess = _CLAIM_SESSIONS.get(key)
        if isinstance(sess, dict) and now - float(sess.get("created") or 0) > CLAIM_SESSION_TTL:
            sess = None
        if not isinstance(sess, dict):
            sess = _claim_sessions_load().get(key)
        return dict(sess) if isinstance(sess, dict) else None


def claim_session_valid(key: str) -> bool:
    return _claim_session(key) is not None


def auto_open_claim_page(account_id: str, retry_interval: float = 0) -> dict:
    """需手动领取时自动打开本机官方验证领取页；同一账号每天最多自动打开一次。

    自动打开记录持久化在 meta 表，进程重启后仍记住当天已打开 / 失败时间；打开失败不锁死
    当天，调度侧传 retry_interval 做重试冷却，用户手动触发（默认 0）可立即重试。
    """
    aid = str(account_id or "").strip()
    if not aid:
        return {"ok": False, "opened": False, "error": "缺少账号 ID"}
    day = date.today().isoformat()
    now = time.time()
    with _CLAIM_AUTO_LOCK:
        records = _claim_auto_load(day)
        rec = records.get(aid) or {}
        if rec.get("opened"):
            return {"ok": True, "opened": False, "skipped": True, "reason": "already_opened_today"}
        if rec.get("pending") and now - float(rec.get("at") or 0) < CLAIM_OPENING_TIMEOUT:
            return {"ok": True, "opened": False, "skipped": True, "reason": "opening_in_progress"}
        if rec and retry_interval > 0 and now - float(rec.get("at") or 0) < retry_interval:
            return {"ok": True, "opened": False, "skipped": True, "reason": "retry_cooldown"}
        records[aid] = {"date": day, "opened": False, "at": now, "pending": True}
        _claim_meta_save(_CLAIM_AUTO_OPENED_KEY, records)
    created = create_claim_session(aid)
    if not created.get("ok"):
        with _CLAIM_AUTO_LOCK:
            records = _claim_auto_load(day)
            records.pop(aid, None)
            _claim_meta_save(_CLAIM_AUTO_OPENED_KEY, records)
        return {"ok": False, "opened": False, "error": created.get("error") or "无法创建领取会话"}
    key = str(created.get("key") or "")
    url = claim_page_url(key)
    try:
        from . import apps
        opened = apps.open_url(url)
    except Exception as exc:
        opened = {"ok": False, "error": str(exc)}
    if not opened.get("ok"):
        with _CLAIM_AUTO_LOCK:
            records = _claim_auto_load(day)
            records[aid] = {"date": day, "opened": False, "at": time.time(), "failed": True}
            _claim_meta_save(_CLAIM_AUTO_OPENED_KEY, records)
        _claim_drop_session(key)
        return {"ok": False, "opened": False, "error": opened.get("error") or "打开浏览器失败"}
    with _CLAIM_AUTO_LOCK:
        records = _claim_auto_load(day)
        records[aid] = {"date": day, "opened": True, "at": time.time()}
        _claim_meta_save(_CLAIM_AUTO_OPENED_KEY, records)
    return {"ok": True, "opened": True, "key": key, "url": url,
            "name": created.get("name") or aid}


def get_claim_config(key: str) -> dict:
    sess = _claim_session(key)
    if not sess:
        return {"ok": False, "error": "领取会话无效或已过期，请回到 TokenDeck 重新发起"}
    acc = find_account(str(sess.get("account_id") or ""), force=True)
    if not acc:
        return {"ok": False, "error": "未找到该账号的登录凭据，请打开商汤小浣熊客户端重新登录"}
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        auth = bool(ens.get("auth"))
        return {"ok": False, "auth": auth,
                "error": ens.get("error") or ("小浣熊登录已过期，请打开商汤小浣熊客户端重新登录"
                                              if auth else "刷新小浣熊登录态失败，请稍后重试")}
    return {"ok": True, "account_id": str(sess.get("account_id") or ""),
            "name": acc.get("name") or sess.get("name") or str(sess.get("account_id") or ""),
            "origin": ORIGIN,
            "scene_id": CLAIM_SCENE_ID, "captcha_prefix": CLAIM_CAPTCHA_PREFIX,
            "captcha_region": CLAIM_CAPTCHA_REGION, "points": FREE_DAILY_POINTS}


def claim_api_request(key: str, path: str, body: dict | None = None) -> dict:
    """代领取页调用官方领取接口。

    浏览器无法自定义 Cookie / User-Agent / Origin：网页授权或浏览器 Cookie 来源的账号
    在页面里直连官方接口会缺少 `xhx_token` Cookie 与网页端身份头，官方按鉴权失败返回
    200003（authorization_verify_error）。这里改由本机后端转发，请求头与其余官方调用保持一致，
    并在鉴权失败时先强制续期（本机客户端登录态也会一并采纳）再重试一次。
    """
    sess = _claim_session(key)
    if not sess:
        return {"ok": False, "error": "领取会话无效或已过期，请回到 TokenDeck 重新发起"}
    api_path = str(path or "")
    if api_path not in CLAIM_API_PATHS:
        return {"ok": False, "error": "不支持的领取接口"}
    acc = find_account(str(sess.get("account_id") or ""), force=True)
    if not acc:
        return {"ok": False, "error": "未找到该账号的登录凭据，请打开商汤小浣熊客户端重新登录"}
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        return {"ok": False, "auth": bool(ens.get("auth")), "auth_failed": bool(ens.get("auth")),
                "error": ens.get("error") or "小浣熊登录已过期，请重新登录或重新授权"}
    data = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
    url = ORIGIN + api_path
    res = _send_once(acc, "POST", url, data, 30, False)
    if res.get("auth"):
        ens2 = _ensure_token(acc, force=True)
        if ens2.get("ok"):
            res = _send_once(acc, "POST", url, data, 30, False)
    payload = res.get("raw") if isinstance(res.get("raw"), dict) else {}
    if payload:
        return {"ok": True, "payload": payload, "code": payload.get("code"),
                "auth_failed": bool(res.get("auth"))}
    return {"ok": False, "error": res.get("message") or "请求官方领取接口失败"}


def claim_status(key: str) -> dict:
    """供 TokenDeck 轮询领取页是否已完成，完成后自动刷新界面。"""
    sess = _claim_session(key)
    if not sess:
        return {"ok": False, "error": "领取会话无效或已过期"}
    return {"ok": True, "completed": bool(sess.get("completed")),
            "already": bool(sess.get("already")),
            "granted_points": sess.get("granted_points"),
            "account_id": str(sess.get("account_id") or "")}


def complete_claim(key: str, granted_points=None, available_points=None, already=False) -> dict:
    """领取页在官方接口返回 claimed 后回调：写入今日签到成功状态并刷新额度缓存。"""
    key_s = str(key or "").strip()
    with _CLAIM_LOCK:
        sessions = _claim_sessions_load()
        live = sessions.get(key_s)
        if not isinstance(live, dict):
            return {"ok": False, "error": "领取会话无效或已过期"}
        if live.get("completed"):
            was_already = bool(live.get("already"))
            pts = live.get("granted_points")
            msg = "今日每日积分已领取" if was_already else f"每日积分领取成功 +{pts} 积分"
            return {"ok": True, "status": "already_checked" if was_already else "success",
                    "credit": pts, "already": was_already, "message": msg,
                    "account_id": str(live.get("account_id") or "")}
        if live.get("completing"):
            return {"ok": False, "error": "领取确认处理中，请稍后刷新查看"}
        live["completing"] = True
        sessions[key_s] = live
        _claim_sessions_save(sessions)
        sess = dict(live)
    aid = str(sess.get("account_id") or "")
    from . import cockpit, store
    conn = store.connect()
    completed = False
    try:
        acc = find_account(aid, force=True)
        name = (acc or {}).get("name") or sess.get("name") or aid
        day = date.today().isoformat()
        if already:
            own = store.ro_checkin_state(conn).get(f"{PLATFORM}::{aid}") or {}
            credit = _num(granted_points)
            if not (own.get("date") == day and own.get("status") in ("success", "already_checked")):
                if credit is None:
                    credit = _num(own.get("credit")) if own.get("date") == day else None
                msg = "今日每日积分已领取"
                store.set_ro_checkin_state(conn, PLATFORM, aid, day, "already_checked",
                                           _round_num(credit) if credit is not None else None, msg,
                                           extra={"manual_required": False})
            result = {"ok": True, "status": "already_checked",
                      "credit": _round_num(credit) if credit is not None else None,
                      "already": True, "message": "今日每日积分已领取", "account_id": aid}
        else:
            credit = _num(granted_points)
            if credit is None or credit <= 0:
                credit = FREE_DAILY_POINTS
            msg = f"每日积分领取成功 +{_round_num(credit)} 积分"
            store.set_ro_checkin_state(conn, PLATFORM, aid, day, "success", _round_num(credit), msg,
                                       extra={"manual_required": False})
            store.log_checkin(conn, PLATFORM, aid, name, "success", msg, _round_num(credit), action="manual")
            result = {"ok": True, "status": "success", "credit": _round_num(credit),
                      "already": False, "message": msg, "account_id": aid}
        if acc:
            try:
                sq = cockpit.summarize_quota(PLATFORM, quota(acc))
                if (isinstance(sq, dict) and not sq.get("error")
                        and sq.get("status") not in ("error", "failed", "invalid")):
                    store.update_account_quota(conn, PLATFORM, aid, sq)
            except Exception:
                pass
        with _CLAIM_LOCK:
            sessions = _claim_sessions_load()
            live = sessions.get(key_s)
            if isinstance(live, dict):
                live["completed"] = True
                live["already"] = bool(already)
                live["granted_points"] = None if already else result.get("credit")
                live["completed_at"] = time.time()
                live.pop("completing", None)
                sessions[key_s] = live
                _claim_sessions_save(sessions)
        completed = True
        return result
    finally:
        if not completed:
            with _CLAIM_LOCK:
                sessions = _claim_sessions_load()
                live = sessions.get(key_s)
                if isinstance(live, dict):
                    live.pop("completing", None)
                    sessions[key_s] = live
                    _claim_sessions_save(sessions)
        conn.close()


# ---------- 官方网页授权登录（loopback 回调） ----------

_LOGIN_SESSIONS: dict[str, dict] = {}
_LOGIN_LOCK = threading.Lock()
_LOGIN_TTL = 600


def _login_cleanup() -> None:
    now = time.time()
    stale: list[dict] = []
    with _LOGIN_LOCK:
        for lid, sess in list(_LOGIN_SESSIONS.items()):
            if now - float(sess.get("created") or 0) > _LOGIN_TTL:
                removed = _LOGIN_SESSIONS.pop(lid, None)
                if removed is not None:
                    stale.append(removed)
    # 不在持锁期间 shutdown，避免阻塞其它登录/轮询请求。
    for sess in stale:
        _close_login_server(sess)


def _close_login_server(sess: dict | None) -> None:
    if not isinstance(sess, dict):
        return
    srv = sess.get("server")
    sess["server"] = None
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass


def _fetch_profile(token: str) -> dict:
    """用刚拿到的桌面 token 读取小浣熊用户信息（best effort）。"""
    url = ORIGIN + "/api/web/auth/v1/user_info"
    headers = _headers({"access_token": token, "source": "local"})
    headers["Accept"] = "application/json"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15, context=_ssl_ctx()) as r:
            payload = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    out = {}
    try:
        name = str(data.get("name") or data.get("nickname") or data.get("user_name") or "").strip()
        uid = str(data.get("id") or data.get("user_id") or data.get("uid") or "").strip()
        email = str(data.get("email") or "").strip()
        if uid:
            out["uid"] = uid
        if name:
            out["name"] = name
        if email:
            out["email"] = email
    except Exception:
        pass
    return out


def _exchange_web_code(code: str, expected_account_id: str | None = None) -> dict:
    body = json.dumps({"authorization_code": code}).encode("utf-8")
    req = urllib.request.Request(
        ORIGIN + "/api/web/auth/v1/login_with_authorization_code",
        data=body, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": _UA_DESKTOP},
    )
    try:
        with urllib.request.urlopen(req, timeout=25, context=_ssl_ctx()) as r:
            payload = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8", errors="replace") or "{}")
        except Exception:
            payload = {}
        msg = str(payload.get("message") or (payload.get("error") or {}).get("message") or f"HTTP {e.code}")
        return {"ok": False, "auth": False, "error": f"小浣熊授权换取凭证失败：{msg}"}
    except Exception as exc:
        return {"ok": False, "auth": False, "error": f"小浣熊授权换取凭证失败（网络）：{exc}"}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "小浣熊授权响应格式异常"}
    code_val = payload.get("code")
    if str(code_val) == "200035":
        return {"ok": False, "auth": True, "error": "授权码已失效，请重新点击登录"}
    if code_val not in (None, 0, "0") or payload.get("success") is False:
        msg = str(payload.get("message") or payload.get("msg") or f"code={code_val}")
        return {"ok": False, "auth": False, "error": f"小浣熊授权换取凭证失败：{msg}"}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    access = _clean_token(data.get("access_token") or data.get("accessToken") or "")
    refresh = _clean_token(data.get("refresh_token") or data.get("refreshToken") or "")
    if not access:
        return {"ok": False, "auth": False, "error": "小浣熊授权响应缺少 access_token"}
    profile = _fetch_profile(access)
    claims = _jwt_payload(access)
    claim_data = claims.get("data") if isinstance(claims.get("data"), dict) else {}
    subject = _jwt_subject(access) or _jwt_subject(refresh)
    raw_uid = str(profile.get("uid") or claims.get("sub") or claims.get("uid") or claims.get("user_id")
                  or claim_data.get("id") or "").strip()
    expected = str(expected_account_id or "").strip()
    expected_subj, expected_name = _identity_for_account(expected) if expected else ("", "")
    if expected:
        same_account = (raw_uid == expected) or bool(subject and expected_subj and subject == expected_subj)
        if not same_account:
            return {"ok": False, "auth": False,
                    "error": f"授权账号与要重新授权的账号不一致（原账号 {expected}），请使用原账号登录"}
    uid = raw_uid
    if expected and raw_uid != expected and subject and expected_subj and subject == expected_subj:
        # user_info 暂不可用时按 JWT subject 确认仍是原账号，并回填原账号 ID，避免重复卡片。
        uid = expected
    if not uid:
        uid = "xhx_" + hashlib.sha1(access.encode("utf-8")).hexdigest()[:16]
    name = str(profile.get("name") or claims.get("name") or claims.get("nickname")
               or claims.get("user_name") or claims.get("username") or profile.get("email")
               or claim_data.get("name") or "").strip()
    if (not name or name in (uid, raw_uid, subject)) and expected_name:
        name = expected_name
    if not name:
        name = uid
    email = str(profile.get("email") or claims.get("email") or "")
    exp = _parse_ts(claims.get("exp")) or int(time.time()) + 30 * 86400
    rexp = _parse_ts(_jwt_payload(refresh).get("exp")) if refresh else 0
    acc = {
        "id": uid, "account_id": uid, "dedupe_key": uid,
        "name": name, "uid": uid, "email": email,
        "access_token": access, "refresh_token": refresh, "token_type": "Bearer",
        "expires_at": exp, "refresh_expires_at": rexp,
        "region": "cn", "source": "local",
        "source_file": "web-oauth",
    }
    _persist_account(acc)
    clear_cache()
    return {"ok": True, "account": acc}


def _make_callback_handler(session: dict):
    state = session["state"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, html: str):
            data = html.encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.rstrip("/") != "/auth/callback":
                self._send(404, "<h3>Not Found</h3>")
                return
            qs = urllib.parse.parse_qs(parsed.query)
            code = (qs.get("code") or [""])[0].strip()
            got_state = (qs.get("state") or [""])[0].strip()
            if not code or not got_state or not secrets.compare_digest(got_state, state):
                session["status"] = "error"
                session["error"] = "登录回调校验失败（state 不匹配或缺少授权码），请重新发起登录"
                self._send(400, "<h3>登录校验失败</h3><p>请回到 TokenDeck 重新发起登录。</p>")
                _close_login_server(session)
                return
            session["status"] = "exchanging"
            res = _exchange_web_code(code, expected_account_id=session.get("reauth_account_id"))
            if res.get("ok"):
                session["status"] = "done"
                session["result"] = res["account"]
                session["error"] = ""
                self._send(200, "<!doctype html><meta charset='utf-8'><title>登录成功</title>"
                                "<body style='font-family:-apple-system,sans-serif;padding:48px;text-align:center'>"
                                "<h2>小浣熊登录成功</h2><p>账号已添加到 TokenDeck，可以关闭此页面。</p>"
                                "<script>setTimeout(function(){try{window.close()}catch(e){}},1200)</script></body>")
            else:
                session["status"] = "error"
                session["error"] = res.get("error") or "登录失败，请回到 TokenDeck 重试"
                self._send(400, "<!doctype html><meta charset='utf-8'><title>登录失败</title>"
                                "<body style='font-family:-apple-system,sans-serif;padding:48px;text-align:center'>"
                                "<h2>登录失败</h2><p>" + html.escape(str(session["error"])) + "</p></body>")
            _close_login_server(session)

    return Handler


def start_login(reauth_account_id: str | None = None) -> dict:
    """发起小浣熊官方网页授权（本地 127.0.0.1 回调），返回 login_id 与授权 URL。"""
    _login_cleanup()
    state = secrets.token_hex(32)
    session: dict = {"id": secrets.token_hex(12), "state": state, "status": "pending",
                     "reauth_account_id": str(reauth_account_id or "").strip(),
                     "created": time.time(), "result": None, "error": "", "server": None,
                     "synced": False}
    handler = _make_callback_handler(session)
    srv = LoopbackHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    session["server"] = srv
    session["url"] = (ORIGIN + "/authorize?" + urllib.parse.urlencode({
        "login_source": "desktop",
        "desktop_callback": "loopback",
        "appname": "办公小浣熊客户端",
        "state": state,
        "redirect": f"http://127.0.0.1:{port}/auth/callback",
        "lang": "zh",
    }))
    with _LOGIN_LOCK:
        _LOGIN_SESSIONS[session["id"]] = session
    threading.Thread(target=srv.serve_forever, daemon=True, name="xhx-login-callback").start()
    return {"ok": True, "login_id": session["id"], "url": session["url"],
            "interval_seconds": 1.5, "expires_in": _LOGIN_TTL}


def poll_login(login_id: str) -> dict:
    _login_cleanup()
    lid = str(login_id or "")
    do_sync = False
    with _LOGIN_LOCK:
        sess = _LOGIN_SESSIONS.get(lid)
        if not sess:
            return {"status": "expired", "error": "登录会话已失效，请重新发起登录"}
        status = sess.get("status")
        acc = dict(sess.get("result") or {}) if status == "done" else {}
        if status == "done" and not sess.get("synced") and not sess.get("syncing"):
            sess["syncing"] = True
            do_sync = True
        error = sess.get("error") or ""
        created = float(sess.get("created") or 0)
    if status == "done":
        if do_sync:
            synced_ok = False
            try:
                from . import report, store
                conn = store.connect()
                try:
                    synced = report.sync_platform(conn, PLATFORM, with_quota=True, refresh_status=True)
                    synced_ok = isinstance(synced, dict) and synced.get("ok") is not False
                finally:
                    conn.close()
            except Exception:
                synced_ok = False
            with _LOGIN_LOCK:
                if _LOGIN_SESSIONS.get(lid) is sess:
                    if synced_ok:
                        sess["synced"] = True
                    sess["syncing"] = False
        return {"status": "done", "account_id": acc.get("id"), "uid": acc.get("uid"),
                "name": acc.get("name"), "expires_at": acc.get("expires_at")}
    if status == "error":
        return {"status": "error", "error": error or "登录失败，请重试"}
    if time.time() - created > _LOGIN_TTL:
        return {"status": "expired", "error": "登录超时，请重新发起登录"}
    return {"status": "pending", "interval_seconds": 1.5}


def cancel_login(login_id: str) -> dict:
    with _LOGIN_LOCK:
        sess = _LOGIN_SESSIONS.pop(str(login_id or ""), None)
    _close_login_server(sess)
    return {"ok": True}

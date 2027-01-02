"""豆包桌面端（Doubao.app）登录态、体验额度与每日签到。

接入范围仅限豆包桌面客户端（macOS / Windows）：
- 本机登录态：只读扫描客户端 Chromium profile 的 ``Cookies`` 数据库，仅读取
  ``doubao.com`` 域 Cookie，macOS 通过钥匙串 ``Doubao Safe Storage`` 解密，
  Windows 通过 ``Local State`` 的 DPAPI 密钥解密；不修改客户端文件。
- 额度：``quota/summary`` + ``overview`` 接口返回体验额度、套餐与到期明细。
- 签到：``campaign/v3/detail`` 查询状态，未签到时才调用
  ``campaign/landing/checkin``；服务端幂等，失败不盲目重放。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from . import local_crypto, sslctx

PLATFORM = "doubao"
ORIGIN = "https://www.doubao.com"
CAMPAIGN_GROUP = "pc_incentive_task_mvp_v3"

DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
RECORDS_PATH = "/alice/ug/campaign/quota/records/"
REPORT_PATH = "/alice/ug/campaign/landing/report"
CHECKIN_PATH = "/alice/ug/campaign/landing/checkin"
QUOTA_SUMMARY_PATH = "/alice/commerce/sale/subscription/quota/summary/"
QUOTA_OVERVIEW_PATH = "/alice/commerce/sale/subscription/overview/"
PASSPORT_INFO_PATH = "/passport/account/info/v2/"
PROFILE_BRIEF_PATH = "/alice/profile/self_brief"
PROFILE_SELF_PATH = "/alice/profile/self"
ACCOUNT_INFO_PATH = "/alice/user/get_account_info"

LOGIN_INVALID_CODES = {710012001, 10001, 10002, 10003}
SIGNIN_OFFICIAL_CLIENT_CODE = 710010702
SIGNIN_OFFICIAL_CLIENT_MESSAGE = (
    "豆包拒绝直接领取（710010702，系统错误）。官方客户端会为该接口附加安全校验；"
    "请打开豆包电脑版，在活动页手动签到。TokenDeck 直连接口无法完成此步骤"
)

TZ = "Asia/Shanghai"
CLIENT_VERSION = os.environ.get("DOUBAO_CLIENT_VERSION") or "2.33.3"
PC_VERSION = os.environ.get("DOUBAO_PC_VERSION") or "5.76.11"
_KEYCHAIN_SERVICE = "Doubao Safe Storage"
_PROFILE_CACHE_TTL = 3600.0
_PROFILE_FAIL_TTL = 60.0
_COOKIE_CACHE_TTL = 5.0
_CACHE_TTL = 20.0

SESSION_COOKIE_NAMES = (
    "sessionid", "sessionid_ss", "sid_tt", "sid_guard", "sid_ucp_v1", "uid_tt",
)
STRONG_SESSION_COOKIES = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard")
_FALLBACK_UID_PREFIX = "cookie_"

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_LOCAL_CACHE: dict[str, tuple] = {}
_PROFILE_CACHE: dict[str, tuple[float, dict]] = {}
_KEY_PW: dict[str, str] = {}
_KEY_RETRY: dict[str, float] = {}
_KEY_LOCK = threading.Lock()
_KEY_FETCH_LOCK = threading.Lock()
_CHECKIN_LOCKS: dict[str, threading.Lock] = {}
_CHECKIN_LOCKS_GUARD = threading.Lock()


def _user_agent() -> str:
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) DoubaoDesktop/{CLIENT_VERSION} "
        "Chrome/147.0.7727.149 Safari/537.36"
    )


def _beijing_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=8)


def _beijing_day(ts_ms: float | None = None) -> str:
    if ts_ms is None:
        return _beijing_now().strftime("%Y-%m-%d")
    try:
        dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc) + timedelta(hours=8)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return _beijing_now().strftime("%Y-%m-%d")


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        v = float(text)
        return int(v) if v.is_integer() else v
    except (TypeError, ValueError):
        return None


def _amount(value):
    """解析接口里的金额/额度字符串（可能带千位分隔逗号）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        text = str(value).strip().replace(",", "")
        if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
            return None
        v = float(text)
    return int(v) if v.is_integer() else round(v, 2)


def _int_value(value, default: int = 0) -> int:
    try:
        v = int(float(value))
        return v
    except (TypeError, ValueError):
        return default


def _ts_ms_to_unix(ms) -> int:
    try:
        v = float(ms or 0)
    except (TypeError, ValueError):
        return 0
    if v <= 0:
        return 0
    if v > 1e12:
        v /= 1000.0
    return int(v)


def _clean_text(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("none", "null", "undefined"):
        return ""
    return text


def _clean_name(value) -> str:
    text = _clean_text(value)
    return text[:80]


# ---------------------------------------------------------------------------
# Cookie 解析 / 归一化
# ---------------------------------------------------------------------------

def _normalize_cookie_name(name) -> str:
    return _clean_text(name)


def _clean_cookie_value(value) -> str:
    text = _clean_text(value)
    if len(text) > 8192:
        text = text[:8192]
    return text


def parse_cookie_header(text) -> dict[str, str]:
    """解析 ``a=b; c=d``（可带 ``Cookie:`` 前缀）为有序 Cookie 字典。"""
    raw = str(text or "")
    raw = re.sub(r"^\s*cookie\s*:\s*", "", raw, flags=re.I)
    raw = raw.replace("\r", ";").replace("\n", ";")
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = _normalize_cookie_name(name)
        value = _clean_cookie_value(value)
        if not name or not value:
            continue
        out[name] = value
    return out


def cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in (cookies or {}).items() if k and v)


def _looks_like_cookie_text(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if re.search(
        r"(?:^|;\s*)(?:sessionid|sessionid_ss|sid_tt|sid_guard|sid_ucp_v1|uid_tt)\s*=",
        s, flags=re.I,
    ):
        return True
    return bool(re.match(r"^\s*cookie\s*:", s, flags=re.I)) and "=" in s


def _cookies_from_payload(payload) -> dict[str, str]:
    """从 Cookie 头字符串、Cookie 对象数组或 TokenDeck 导出对象中提取 Cookie。"""
    if payload is None:
        return {}
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return {}
        if text[0] in "[{":
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                got = _cookies_from_payload(parsed)
                if got:
                    return got
        return parse_cookie_header(text)
    if isinstance(payload, list):
        out: dict[str, str] = {}
        for item in payload:
            got = _cookies_from_payload(item)
            out.update(got)
        return out
    if not isinstance(payload, dict):
        return {}
    out: dict[str, str] = {}
    # TokenDeck 导出把 Cookie 头保存在 access_token；也兼容显式 cookie / cookies。
    for key in ("cookies", "cookie"):
        if key in payload and payload.get(key) not in (None, ""):
            got = _cookies_from_payload(payload.get(key))
            if got:
                out.update(got)
    if not out:
        for key in ("access_token", "accessToken", "cookie_header", "cookieHeader"):
            val = payload.get(key)
            if isinstance(val, str) and _looks_like_cookie_text(val):
                got = parse_cookie_header(val)
                if got:
                    out.update(got)
                    break
    if not out and payload.get("name") and payload.get("value") is not None:
        name = _normalize_cookie_name(payload.get("name"))
        value = _clean_cookie_value(payload.get("value"))
        if name and value:
            out[name] = value
    if not out:
        # 直接粘贴 {"sessionid": "...", "sid_guard": "..."} 或浏览器 Cookie 对象
        for name, value in payload.items():
            if not isinstance(name, str):
                continue
            if name not in SESSION_COOKIE_NAMES and name not in {
                "ttwid", "multi_sids", "passport_csrf_token", "passport_csrf_token_default",
                "odin_tt", "d_ticket", "msToken", "s_v_web_id", "user_token", "n_mh",
                "passport_auth_status", "passport_auth_status_ss", "has_biz_token",
                "bd_ticket_guard_server_data", "session_tlb_tag", "uid_tt_ss",
            }:
                continue
            if isinstance(value, (str, int)) and str(value).strip():
                out[name] = _clean_cookie_value(value)
    # 兼容嵌套对象（data / auth / extra 等）
    if not out:
        for key in ("data", "auth", "extra", "credential", "credentials", "account"):
            val = payload.get(key)
            if isinstance(val, (dict, list)):
                got = _cookies_from_payload(val)
                if got:
                    out.update(got)
                    break
    return out


def _has_session_cookie(cookies: dict[str, str]) -> bool:
    return any(cookies.get(name) for name in SESSION_COOKIE_NAMES)


def cookie_fingerprint(cookies: dict[str, str]) -> tuple[str, str]:
    """返回 (cookie_key, cookie_uid)；只用于本机去重/「当前使用」匹配，不输出。"""
    uid = _clean_text(cookies.get("uid_tt") or cookies.get("uid_tt_ss"))
    seed = ""
    for name in ("sessionid", "sessionid_ss", "sid_tt", "sid_guard"):
        if cookies.get(name):
            seed = cookies[name]
            break
    if not seed:
        seed = "|".join(f"{k}={v}" for k, v in sorted(cookies.items()))
    key = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
    return key, uid


def _fallback_uid(cookie_key: str, cookie_uid: str) -> str:
    if cookie_uid:
        return _FALLBACK_UID_PREFIX + hashlib.sha256(cookie_uid.encode("utf-8")).hexdigest()[:16]
    return _FALLBACK_UID_PREFIX + str(cookie_key or "")[:16]


def _is_fallback_uid(uid) -> bool:
    return str(uid or "").startswith(_FALLBACK_UID_PREFIX)


def looks_like_cookie_text(text) -> bool:
    return _looks_like_cookie_text(text)


def parse_token_input(text_or_obj, source: str = "json") -> dict | None:
    """解析 JSON 导入里的 Cookie / 账号对象（供 transfer.import_payload 使用）。"""
    if isinstance(text_or_obj, str):
        text = text_or_obj.strip()
        if not text:
            return None
        if text[0] in "[{":
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                got = parse_token_input(parsed, source=source)
                if got:
                    return got
        cookies = parse_cookie_header(text)
        meta: dict = {}
    elif isinstance(text_or_obj, dict):
        meta = text_or_obj
        cookies = _cookies_from_payload(text_or_obj)
    elif isinstance(text_or_obj, list):
        meta = {}
        cookies = _cookies_from_payload(text_or_obj)
    else:
        return None
    if not cookies or not _has_session_cookie(cookies):
        return None
    header = cookie_header(cookies)
    cookie_key, cookie_uid = cookie_fingerprint(cookies)
    provided_uid = ""
    for key in ("uid", "user_id", "userId", "realUserID", "id", "account_id"):
        val = _clean_text(meta.get(key)) if isinstance(meta, dict) else ""
        if val:
            provided_uid = val
            break
    uid = provided_uid or _fallback_uid(cookie_key, cookie_uid)
    name = ""
    email = ""
    expires_at = 0
    profile_raw = {}
    if isinstance(meta, dict):
        for key in ("name", "nickname", "user_name", "userName", "label"):
            val = _clean_name(meta.get(key))
            if val:
                name = val
                break
        email = _clean_text(meta.get("email"))
        exp_raw = meta.get("expires_at") or meta.get("expiresAt") or meta.get("expirationDate")
        expires_at = _ts_ms_to_unix(exp_raw) if exp_raw else 0
        if isinstance(meta.get("profile_raw"), dict):
            profile_raw = dict(meta["profile_raw"])
        if isinstance(meta.get("extra"), dict):
            extra_in = meta["extra"]
            if not name:
                name = _clean_name(extra_in.get("profile_label") or extra_in.get("nickname"))
            if isinstance(extra_in.get("profile_raw"), dict) and not profile_raw:
                profile_raw = dict(extra_in["profile_raw"])
        src = str(meta.get("source") or source or "json")
    else:
        src = source or "json"
    if src not in ("local", "web", "json", "imported"):
        src = "json"
    extra: dict = {
        "region": "cn",
        "source": src,
        "cookie_key": cookie_key,
        "cookie_uid": cookie_uid,
    }
    if profile_raw:
        extra["profile_raw"] = profile_raw
    acc = {
        "id": uid,
        "account_id": uid,
        "dedupe_key": uid,
        "uid": uid,
        "name": name,
        "email": email,
        "access_token": header,
        "refresh_token": "",
        "token_type": "Cookie",
        "expires_at": int(expires_at or 0),
        "refresh_expires_at": 0,
        "region": "cn",
        "source": src,
        "extra": extra,
    }
    return acc


# ---------------------------------------------------------------------------
# 本机客户端路径与 Cookie 数据库读取
# ---------------------------------------------------------------------------

def user_data_roots() -> list[str]:
    """返回豆包桌面端用户数据目录候选（macOS / Windows）。"""
    env = _clean_text(os.environ.get("DOUBAO_USER_DATA_DIR"))
    if env:
        return [os.path.expanduser(env)]
    candidates: list[str] = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Local"))
        roaming = os.environ.get("APPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Roaming"))
        candidates.extend([
            os.path.join(local, "Doubao"),
            os.path.join(roaming, "Doubao"),
        ])
        # 兼容安装到其它名称的豆包客户端目录（只匹配目录名含 doubao 且含 Local State 的目录）
        try:
            for entry in sorted(os.listdir(local)):
                if "doubao" not in entry.lower():
                    continue
                path = os.path.join(local, entry)
                if os.path.isdir(path):
                    candidates.append(path)
        except OSError:
            pass
    else:
        home = os.path.expanduser("~")
        if sys.platform == "darwin":
            support = os.path.join(home, "Library", "Application Support")
            candidates.extend([os.path.join(support, "Doubao"), os.path.join(support, "豆包")])
        else:
            candidates.extend([os.path.join(home, ".config", "Doubao")])
    out: list[str] = []
    for base in candidates:
        if base not in out and os.path.isdir(base):
            out.append(base)
    return out


def _root_with_profiles(root: str) -> tuple[str, list[tuple[str, str]]]:
    """返回 (实际根目录, [(profile 名称, Cookies 路径)])。"""

    def _has_profile_dirs(base: str) -> bool:
        try:
            for name in os.listdir(base):
                if not (name == "Default" or name.startswith("Profile ")):
                    continue
                if os.path.isdir(os.path.join(base, name)):
                    return True
        except OSError:
            pass
        return False

    bases = [root]
    sub = os.path.join(root, "User Data")
    if os.path.isdir(sub) and not _has_profile_dirs(root):
        bases.insert(0, sub)
    forced = _clean_text(os.environ.get("DOUBAO_PROFILE")).lower()
    for base in bases:
        found: list[tuple[str, str]] = []
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            if not (name == "Default" or name.startswith("Profile ")):
                continue
            pdir = os.path.join(base, name)
            if not os.path.isdir(pdir):
                continue
            db = ""
            for cand in (os.path.join(pdir, "Cookies"), os.path.join(pdir, "Network", "Cookies")):
                if os.path.isfile(cand):
                    db = cand
                    break
            if db:
                found.append((name, db))
        if found:
            found.sort(key=lambda x: (0 if x[0] == "Default" else 1, x[0]))
            if forced:
                matched = [x for x in found if x[0].lower() == forced]
                if matched:
                    found = matched
            return base, found
    return root, []


def _profile_dbs() -> list[tuple[str, str, str]]:
    """返回 [(profile 名称, Cookies 路径, 根目录)]。"""
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for root in user_data_roots():
        base, items = _root_with_profiles(root)
        for name, db in items:
            if db in seen:
                continue
            seen.add(db)
            out.append((name, db, base))
    return out


def local_auth_dir() -> str:
    for root in user_data_roots():
        base, items = _root_with_profiles(root)
        if items:
            return base
    roots = user_data_roots()
    return roots[0] if roots else ""


def _read_local_state(root: str) -> dict:
    path = os.path.join(root, "Local State")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _profile_labels(root: str) -> tuple[dict[str, str], str, dict[str, float]]:
    state = _read_local_state(root)
    prof = state.get("profile") if isinstance(state.get("profile"), dict) else {}
    info = prof.get("info_cache") if isinstance(prof.get("info_cache"), dict) else {}
    labels: dict[str, str] = {}
    active: dict[str, float] = {}
    for name, row in info.items():
        if not isinstance(row, dict):
            continue
        label = _clean_name(row.get("name") or row.get("user_name"))
        if label:
            labels[name] = label
        try:
            active[name] = float(row.get("active_time") or 0)
        except (TypeError, ValueError):
            active[name] = 0.0
    last_used = _clean_text(prof.get("last_used"))
    if not last_used:
        last_active = prof.get("last_active_profiles")
        if isinstance(last_active, list) and last_active:
            last_used = _clean_text(last_active[0])
    return labels, last_used, active


_KEYCHAIN_TIMEOUT = 15


def _browser_keychain_password(service: str = _KEYCHAIN_SERVICE) -> str:
    """读取 macOS 钥匙串中豆包客户端 Cookie 加密密钥（带内存缓存，避免重复弹窗）。"""
    if sys.platform != "darwin":
        return ""
    with _KEY_LOCK:
        cached = _KEY_PW.get(service)
        if cached:
            return cached
        now = time.time()
        if now - _KEY_RETRY.get(service, 0) < 30:
            return ""
    # 串行化 Keychain 读取：多个线程同时扫描时只触发一次系统弹窗。
    with _KEY_FETCH_LOCK:
        with _KEY_LOCK:
            cached = _KEY_PW.get(service)
            if cached:
                return cached
            now = time.time()
            if now - _KEY_RETRY.get(service, 0) < 30:
                return ""
        try:
            r = subprocess.run(
                ["security", "find-generic-password", "-w", "-s", service],
                capture_output=True, text=True, timeout=_KEYCHAIN_TIMEOUT,
            )
            pw = (r.stdout or "").strip()
            if r.returncode == 0 and pw:
                with _KEY_LOCK:
                    _KEY_PW[service] = pw
                return pw
        except Exception:
            pass
        with _KEY_LOCK:
            _KEY_RETRY[service] = time.time()
        return ""


def _cookie_key_materials(pw: str) -> list[bytes]:
    pw = str(pw or "")
    if not pw:
        return []
    out = [pw.encode("utf-8")]
    try:
        raw = base64.b64decode(pw.strip(), validate=True)
        if raw and raw not in out:
            out.append(raw)
    except Exception:
        pass
    return out


def _strip_cookie_host_hash(plain: bytes, host_key: str) -> bytes:
    """Chrome 130+ 在 Cookie 明文前拼 32 字节 host_key 的 SHA-256。"""
    try:
        host_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
        if plain[:32] == host_hash:
            return plain[32:]
    except Exception:
        pass
    return plain


def _decrypt_chromium_cookie_macos(blob: bytes, host_key: str, pw: str) -> str:
    if not blob or blob[:3] not in (b"v10", b"v11"):
        try:
            return blob.decode("utf-8")
        except Exception:
            return ""
    materials = _cookie_key_materials(pw)
    if not materials:
        return ""
    payload = blob[3:]
    for material in materials:
        key = hashlib.pbkdf2_hmac("sha1", material, b"saltysalt", 1003, 16)
        try:
            plain = local_crypto.aes128_cbc_decrypt(key, b" " * 16, payload)
            pad = plain[-1]
            if pad < 1 or pad > 16 or plain[-pad:] != bytes([pad]) * pad:
                continue
            plain = plain[:-pad]
            plain = _strip_cookie_host_hash(plain, host_key)
            try:
                text = plain.decode("utf-8")
            except UnicodeDecodeError:
                if len(plain) > 32:
                    text = plain[32:].decode("utf-8", errors="replace")
                else:
                    continue
            if text:
                return text
        except Exception:
            continue
    return ""


def _windows_cookie_key(user_data_dir: str) -> bytes | None:
    if not user_data_dir:
        return None
    cache_key = f"win-key::{user_data_dir}"
    with _KEY_LOCK:
        cached = _KEY_PW.get(cache_key)
    if cached:
        try:
            return base64.b64decode(cached)
        except Exception:
            return None
    now = time.time()
    with _KEY_LOCK:
        if now - _KEY_RETRY.get(cache_key, 0) < 30:
            return None
    try:
        state = _read_local_state(user_data_dir)
        enc = str(((state.get("os_crypt") or {}).get("encrypted_key")) or "")
        raw = base64.b64decode(enc)
        if raw[:5] != b"DPAPI":
            return None
        from . import winapi
        key = winapi.dpapi_unprotect(raw[5:]) or b""
        if len(key) == 32:
            with _KEY_LOCK:
                _KEY_PW[cache_key] = base64.b64encode(key).decode("ascii")
            return key
    except Exception:
        pass
    with _KEY_LOCK:
        _KEY_RETRY[cache_key] = now
    return None


def _decrypt_chromium_cookie_windows(blob: bytes, host_key: str, user_data_dir: str) -> str:
    if not blob:
        return ""
    if blob[:3] == b"v20":
        return ""  # App-Bound Encryption，无法离线解密
    if blob[:3] not in (b"v10", b"v11"):
        try:
            return blob.decode("utf-8")
        except Exception:
            return ""
    body = blob[3:]
    if len(body) < 12 + 16:
        return ""
    key = _windows_cookie_key(user_data_dir)
    if not key:
        return ""
    from . import aesgcm
    try:
        plain = aesgcm.decrypt(key, body[:12], body[12:])
    except Exception:
        return ""
    candidates = [_strip_cookie_host_hash(plain, host_key)]
    if len(plain) > 32:
        candidates.append(plain[32:])
    for cand in candidates:
        if not cand:
            continue
        try:
            text = cand.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text:
            return text
    return ""


def _decrypt_chromium_cookie(blob: bytes, host_key: str, user_data_dir: str = "", pw: str = "") -> str:
    if not blob:
        return ""
    if os.name == "nt":
        return _decrypt_chromium_cookie_windows(blob, host_key, user_data_dir)
    if not pw:
        pw = _browser_keychain_password()
    if not pw:
        return ""
    return _decrypt_chromium_cookie_macos(blob, host_key, pw)


def _chromium_epoch_to_unix(value) -> int:
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return 0
    if v <= 0:
        return 0
    ts = int(v / 1_000_000 - 11644473600)
    return ts if ts > 0 else 0


def _read_cookie_db(db_path: str, user_data_dir: str) -> dict:
    """只读读取一个 profile 的 doubao.com Cookie（复制到临时目录后查询）。"""
    tmpdir = ""
    con = None
    rows = []
    try:
        tmpdir = tempfile.mkdtemp(prefix="doubao-cookie-")
        target = os.path.join(tmpdir, "Cookies")
        for suffix in ("", "-wal", "-shm", "-journal"):
            src = db_path + suffix
            if os.path.isfile(src):
                shutil.copy2(src, target + suffix)
        con = sqlite3.connect(target, timeout=2)
        rows = con.execute(
            "SELECT host_key, name, value, encrypted_value, path, expires_utc "
            "FROM cookies WHERE host_key = 'doubao.com' OR host_key LIKE '%.doubao.com' "
            "ORDER BY host_key, name"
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
    now = time.time()
    cookies: dict[str, str] = {}
    strong_expiries: list[int] = []
    needs_decrypt = any((not value) and bool(enc) for _h, _n, value, enc, _p, _e in rows or [])
    pw = ""
    if needs_decrypt and os.name != "nt":
        pw = _browser_keychain_password()
    had_cookie_names: set[str] = set()
    for host_key, name, value, enc, _path, expires_utc in rows or []:
        name = _normalize_cookie_name(name)
        if not name:
            continue
        had_cookie_names.add(name)
        exp = _chromium_epoch_to_unix(expires_utc)
        if name in STRONG_SESSION_COOKIES and exp > 0:
            strong_expiries.append(exp)
        if exp and exp <= now:
            continue
        val = _clean_cookie_value(value) if value else ""
        if not val:
            val = _clean_cookie_value(_decrypt_chromium_cookie(enc or b"", str(host_key or ""), user_data_dir, pw))
        if not val:
            continue
        cookies[name] = val
    return {
        "cookies": cookies,
        "expires_at": min(strong_expiries) if strong_expiries else 0,
        "had_session_cookie": any(n in STRONG_SESSION_COOKIES for n in had_cookie_names),
    }


def _scan_local_raw(force: bool = False) -> tuple[list[dict], dict | None]:
    """扫描本机客户端多 profile 的 Cookie 库（只读、结果缓存 5 秒）。"""
    now = time.time()
    with _LOCK:
        hit = _LOCAL_CACHE.get("raw")
        if not force and hit and now - hit[0] < _COOKIE_CACHE_TTL:
            return [dict(a) for a in hit[1]], (dict(hit[2]) if hit[2] else None)
    out: list[dict] = []
    current: dict | None = None
    for root in user_data_roots():
        base, items = _root_with_profiles(root)
        if not items:
            continue
        labels, last_used, active = _profile_labels(base)
        root_accounts: list[dict] = []
        for profile, db in items:
            info = _read_cookie_db(db, base)
            cookies = info.get("cookies") or {}
            if not cookies:
                continue
            cookie_key, cookie_uid = cookie_fingerprint(cookies)
            uid = _fallback_uid(cookie_key, cookie_uid)
            profile_label = labels.get(profile) or (profile if profile != "Default" else "豆包账号")
            expires_at = int(info.get("expires_at") or 0)
            expired = bool(expires_at and expires_at <= now) or (
                info.get("had_session_cookie") and not any(cookies.get(n) for n in STRONG_SESSION_COOKIES))
            acc = {
                "id": uid,
                "account_id": uid,
                "dedupe_key": uid,
                "uid": uid,
                "name": profile_label or "豆包账号",
                "email": "",
                "access_token": cookie_header(cookies),
                "refresh_token": "",
                "token_type": "Cookie",
                "expires_at": expires_at,
                "refresh_expires_at": 0,
                "region": "cn",
                "source": "local",
                "source_file": db,
                "profile": profile,
                "current_profile": profile == last_used,
                "expired": expired,
                "extra": {
                    "region": "cn",
                    "source": "local",
                    "cookie_key": cookie_key,
                    "cookie_uid": cookie_uid,
                    "profile": profile,
                    "profile_label": profile_label,
                },
            }
            out.append(acc)
            root_accounts.append(acc)
        if current is None and root_accounts:
            picked = next((a for a in root_accounts if a.get("current_profile")), None)
            if picked is None:
                picked = max(
                    root_accounts,
                    key=lambda a: (
                        active.get(str(a.get("profile") or ""), 0.0),
                        0 if a.get("expired") else 1,
                        os.path.getmtime(a.get("source_file") or "") if os.path.isfile(a.get("source_file") or "") else 0.0,
                    ),
                )
            current = picked
    with _LOCK:
        _LOCAL_CACHE["raw"] = (now, [dict(a) for a in out], dict(current) if current else None)
    return [dict(a) for a in out], (dict(current) if current else None)


# ---------------------------------------------------------------------------
# 账号身份与资料（/passport/account/info/v2/ + 资料接口兜底）
# ---------------------------------------------------------------------------

def _extract_profile_dict(payload) -> dict:
    """从接口响应中提取用户资料；兼容多种嵌套结构。"""
    candidates: list[tuple[int, dict]] = []

    def walk(node, depth: int) -> None:
        if depth > 5 or node is None:
            return
        if isinstance(node, list):
            for item in node[:50]:
                walk(item, depth + 1)
            return
        if not isinstance(node, dict):
            return
        score = 0
        for key, weight in (
            ("user_id_str", 12), ("user_id_str_v2", 8), ("user_id", 8),
            ("passport_id", 7), ("uid", 6), ("sec_user_id", 4),
        ):
            val = node.get(key)
            if isinstance(val, (str, int)) and str(val).strip() and str(val).strip() != "0":
                score += weight
                break
        if any(_clean_text(node.get(k)) for k in ("nickname", "nick_name", "user_name", "username")):
            score += 3
        if any(_clean_text(node.get(k)) for k in ("avatar_url", "avatar_thumb", "avatar_big")):
            score += 2
        if score:
            candidates.append((score, node))
        for val in node.values():
            if isinstance(val, (dict, list)):
                walk(val, depth + 1)

    walk(payload, 0)
    if not candidates:
        return {}
    candidates.sort(key=lambda x: -x[0])
    node = candidates[0][1]
    uid = ""
    for key in ("user_id_str", "user_id_str_v2", "user_id", "passport_id", "uid", "sec_user_id", "sec_uid"):
        val = _clean_text(node.get(key))
        if val and val != "0":
            uid = val
            break
    name = ""
    for key in ("nickname", "nick_name", "user_name", "username", "display_name", "name"):
        val = _clean_name(node.get(key))
        if val:
            name = val
            break
    avatar = ""
    for key in ("avatar_url", "avatar_thumb", "avatar_big", "avatar", "avatar_uri"):
        val = _clean_text(node.get(key))
        if val:
            avatar = val
            break
    email = ""
    for key in ("email", "email_addr", "masked_email"):
        val = _clean_text(node.get(key))
        if val:
            email = val
            break
    out = {"uid": uid, "name": name, "avatar": avatar, "email": email}
    sec = _clean_text(node.get("sec_user_id") or node.get("sec_uid"))
    if sec:
        out["sec_user_id"] = sec
    utype = node.get("passport_enterprise_user_type")
    if utype not in (None, ""):
        out["account_type"] = utype
    return out


def _profile_cache_key(acc: dict) -> str:
    extra = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
    key = _clean_text(extra.get("cookie_key"))
    if key:
        return key
    cookies = _cookies_from_payload(acc.get("access_token") or "")
    ckey, _uid = cookie_fingerprint(cookies)
    return ckey


def _fetch_profile(acc: dict, timeout: int = 8) -> dict:
    """查询豆包账号资料；返回 {uid, name, avatar, email} 或 {auth, error}。"""
    first_auth: dict | None = None
    # 1) passport account info（网页端获取 userInfo 的接口）
    res = _request(
        acc, "GET", PASSPORT_INFO_PATH, timeout=timeout, retries=0, use_common_params=False,
        extra_params={
            "aid": "497858",
            "account_sdk_source": "web",
            "sdk_version": "2.2.11-doubao.0",
            "device_platform": "web",
        },
        referer=f"{ORIGIN}/chat/",
    )
    if res.get("ok"):
        prof = _extract_profile_dict(res.get("raw") or {})
        if prof.get("uid") or prof.get("name"):
            prof["source"] = "passport"
            return prof
    else:
        if res.get("network"):
            return {"auth": False, "error": res.get("message") or "网络请求失败"}
        if res.get("auth"):
            first_auth = res
    # 2) profile/self_brief 兜底
    for path, body in (
        (PROFILE_BRIEF_PATH, {"avatar_format": 1}),
        (ACCOUNT_INFO_PATH, {}),
        (PROFILE_SELF_PATH, {"avatar_format": 1}),
    ):
        res = _request(acc, "POST", path, body, timeout=min(timeout, 6), retries=0)
        if res.get("ok"):
            prof = _extract_profile_dict(res.get("raw") or {})
            if prof.get("uid") or prof.get("name"):
                prof["source"] = path
                return prof
        else:
            if res.get("network"):
                break
            if res.get("auth"):
                first_auth = first_auth or res
                if path == PROFILE_BRIEF_PATH:
                    break
    if first_auth is not None:
        return {"auth": True, "error": first_auth.get("message") or "豆包登录已过期"}
    return {"auth": False, "error": "未能获取豆包账号资料"}


def _resolve_identity(acc: dict, force: bool = False, timeout: int = 8) -> dict:
    key = _profile_cache_key(acc)
    now = time.time()
    with _LOCK:
        hit = _PROFILE_CACHE.get(key)
    if hit and not force:
        ttl = _PROFILE_CACHE_TTL if hit[1].get("uid") else _PROFILE_FAIL_TTL
        if now - hit[0] < ttl:
            return dict(hit[1])
    info = _fetch_profile(acc, timeout=timeout)
    with _LOCK:
        _PROFILE_CACHE[key] = (now, dict(info))
    return dict(info)


def _apply_identity(acc: dict, info: dict) -> dict:
    out = dict(acc)
    extra = dict(out.get("extra") if isinstance(out.get("extra"), dict) else {})
    uid = _clean_text(info.get("uid"))
    if uid:
        out["uid"] = uid
        out["id"] = uid
        out["account_id"] = uid
        out["dedupe_key"] = uid
    name = _clean_name(info.get("name"))
    if name:
        out["name"] = name
    elif not out.get("name"):
        out["name"] = extra.get("profile_label") or "豆包账号"
    email = _clean_text(info.get("email"))
    if email:
        out["email"] = email
    if info.get("avatar"):
        extra["avatar"] = info["avatar"]
    if info.get("sec_user_id"):
        extra["sec_user_id"] = info["sec_user_id"]
    if extra.get("cookie_uid"):
        extra["uid_tt_hash"] = _fallback_uid("", _clean_text(extra.get("cookie_uid")))
    out["extra"] = extra
    return out


def enrich_account(acc: dict, timeout: int = 8) -> dict:
    """为 JSON 导入的 Cookie 账号补全 UID / 昵称（仅缺少身份时联网）。"""
    out = dict(acc)
    extra = out.get("extra") if isinstance(out.get("extra"), dict) else {}
    if (not _is_fallback_uid(out.get("uid")) and _clean_text(out.get("name"))
            and not extra.get("_force_profile")):
        return out
    info = _resolve_identity(out, force=True, timeout=timeout)
    if info.get("uid") or info.get("name"):
        return _apply_identity(out, info)
    if not out.get("name"):
        out["name"] = extra.get("profile_label") or "豆包账号"
    return out


# ---------------------------------------------------------------------------
# 导入副本 / 账号合并
# ---------------------------------------------------------------------------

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
        extra = r.get("extra") if isinstance(r.get("extra"), dict) else {}
        header = _clean_text(r.get("access_token"))
        if not header and extra.get("cookie"):
            header = _clean_text(extra.get("cookie"))
        cookies = parse_cookie_header(header) if header else {}
        if not cookies or not _has_session_cookie(cookies):
            continue
        cookie_key, cookie_uid = cookie_fingerprint(cookies)
        uid = _clean_text(r.get("uid") or r.get("account_id") or r.get("dedupe_key"))
        if not uid:
            uid = _fallback_uid(cookie_key, cookie_uid)
        name = _clean_name(r.get("name") or extra.get("profile_label")) or "豆包账号"
        extra = dict(extra)
        extra.setdefault("cookie_key", cookie_key)
        extra.setdefault("cookie_uid", cookie_uid)
        extra.setdefault("region", "cn")
        extra.setdefault("source", "imported")
        out.append({
            "id": _clean_text(r.get("account_id")) or uid,
            "account_id": _clean_text(r.get("account_id")) or uid,
            "dedupe_key": _clean_text(r.get("dedupe_key")) or uid,
            "uid": uid,
            "name": name,
            "email": _clean_text(r.get("email")),
            "access_token": cookie_header(cookies),
            "refresh_token": "",
            "token_type": "Cookie",
            "expires_at": int(r.get("expires_at") or 0),
            "refresh_expires_at": 0,
            "region": "cn",
            "source": str(extra.get("source") or "imported"),
            "extra": extra,
        })
    return out


def _merge_accounts(local: list[dict], imported: list[dict], now: float) -> list[dict]:
    entries: list[tuple[bool, dict]] = [(True, dict(a)) for a in local] + [(False, dict(a)) for a in imported]
    entries = [(is_local, a) for is_local, a in entries
               if isinstance(a, dict) and a.get("access_token")]
    if not entries:
        return []
    parent = list(range(len(entries)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    key_owner: dict[str, int] = {}
    for idx, (_is_local, acc) in enumerate(entries):
        extra = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
        keys: set[str] = set()
        uid = _clean_text(acc.get("uid") or acc.get("id"))
        if uid:
            keys.add("uid:" + uid)
        ckey = _clean_text(extra.get("cookie_key"))
        if not ckey:
            cookies = parse_cookie_header(acc.get("access_token") or "")
            ckey, c_uid = cookie_fingerprint(cookies)
            if ckey:
                extra = dict(extra)
                extra["cookie_key"] = ckey
                if c_uid and not extra.get("cookie_uid"):
                    extra["cookie_uid"] = c_uid
                acc["extra"] = extra
        if ckey:
            keys.add("ck:" + ckey)
        cuid = _clean_text(extra.get("cookie_uid"))
        if cuid:
            keys.add("cu:" + cuid)
        for k in keys:
            if k in key_owner:
                union(key_owner[k], idx)
            else:
                key_owner[k] = idx

    groups: dict[int, list[tuple[bool, dict]]] = {}
    for idx, entry in enumerate(entries):
        groups.setdefault(find(idx), []).append(entry)

    def _score(item: tuple[bool, dict]) -> tuple:
        is_local, acc = item
        exp = int(acc.get("expires_at") or 0)
        valid = 1 if (not exp or exp > now) else 0
        extra = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
        has_profile = 1 if (not _is_fallback_uid(acc.get("uid")) and extra.get("profile_raw")) else 0
        return (valid, 1 if is_local else 0, has_profile, exp)

    out: list[dict] = []
    for members in groups.values():
        members.sort(key=_score, reverse=True)
        primary_local, primary = members[0]
        merged = dict(primary)
        extra = dict(merged.get("extra") if isinstance(merged.get("extra"), dict) else {})
        # 规范 UID 优先真实身份（非 cookie_ 回退值）
        primary_uid = _clean_text(primary.get("uid") or primary.get("id"))
        canonical = ""
        for _is_local, acc in members:
            uid = _clean_text(acc.get("uid") or acc.get("id"))
            if uid and not _is_fallback_uid(uid):
                canonical = uid
                break
        if not canonical:
            canonical = primary_uid
        if canonical:
            merged["uid"] = canonical
            merged["id"] = canonical
            merged["account_id"] = canonical
            merged["dedupe_key"] = canonical
        # 补齐展示资料与 Cookie 指纹
        for _is_local, acc in members[1:]:
            ae = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
            for k in ("cookie_key", "cookie_uid", "profile_raw", "avatar", "profile_label",
                      "sec_user_id", "uid_tt_hash"):
                if not extra.get(k) and ae.get(k):
                    extra[k] = ae[k]
            if not merged.get("email") and acc.get("email"):
                merged["email"] = acc["email"]
            if not merged.get("expires_at") and acc.get("expires_at"):
                merged["expires_at"] = acc["expires_at"]
        # 名称优先：主记录是本地回退身份（仅 profile 标签）时，采用真实身份成员的昵称
        cur_name = _clean_name(merged.get("name"))
        label = _clean_text(extra.get("profile_label"))
        if _is_fallback_uid(primary_uid) or not cur_name or cur_name in (label, canonical):
            for _is_local, acc in members:
                nm = _clean_name(acc.get("name"))
                uid = _clean_text(acc.get("uid") or acc.get("id"))
                if nm and nm != label and (not _is_fallback_uid(uid) or cur_name in ("", "豆包账号")):
                    merged["name"] = nm
                    break
        if not _clean_name(merged.get("name")):
            merged["name"] = extra.get("profile_label") or "豆包账号"
        merged["extra"] = extra
        out.append(merged)
    return out


def read_local_accounts(force: bool = False) -> list[dict]:
    raw, _current = _scan_local_raw(force=force)
    out: list[dict] = []
    for acc in raw:
        # force 只强制重新扫描客户端 Cookie；资料解析使用独立 TTL 缓存，避免每次刷新都请求资料接口。
        info = _resolve_identity(acc, force=False, timeout=6)
        if info.get("uid") or info.get("name"):
            acc = _apply_identity(acc, info)
        out.append(acc)
    # 同一账号多个 profile（重复登录）只保留一份
    now = time.time()
    return _merge_accounts(out, [], now)


def account_ids_for_local(acc: dict) -> set[str]:
    """根据本机账号的 UID / Cookie 指纹，映射到账号库卡片 IDs（不触发资料网络请求）。"""
    if not isinstance(acc, dict):
        return set()
    uid = _clean_text(acc.get("uid") or acc.get("id"))
    extra = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
    ckey = _clean_text(extra.get("cookie_key"))
    cuid = _clean_text(extra.get("cookie_uid"))
    ids: set[str] = set()
    for v in (uid, acc.get("id")):
        if v:
            ids.add(str(v))
    if cuid:
        ids.add(_fallback_uid("", cuid))
    with _LOCK:
        cached = _CACHE.get(PLATFORM)
        cache_list = [dict(a) for a in cached[1]] if cached else []
        prof = _PROFILE_CACHE.get(ckey)
    if prof and prof[1].get("uid"):
        ids.add(str(prof[1]["uid"]))
    try:
        imported = _imported()
    except Exception:
        imported = []
    candidates = cache_list + imported
    for item in candidates:
        ie = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        if not isinstance(ie, dict):
            ie = {}
        hit = False
        if uid and str(item.get("uid") or "") == uid:
            hit = True
        if ckey and (str(ie.get("cookie_key") or "") == ckey or str(item.get("_cookie_key") or "") == ckey):
            hit = True
        if cuid and str(ie.get("cookie_uid") or "") == cuid:
            hit = True
        if hit:
            for v in (item.get("id"), item.get("account_id"), item.get("uid")):
                if v:
                    ids.add(str(v))
    return ids


def clear_cache() -> None:
    with _LOCK:
        _CACHE.pop(PLATFORM, None)
        _LOCAL_CACHE.clear()
        _PROFILE_CACHE.clear()
    try:
        from . import ro_common
        ro_common.invalidate_ro_cache(PLATFORM)
    except Exception:
        pass


def read_accounts(force: bool = False, strict: bool = False) -> list[dict]:
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if hit and not force and now - hit[0] < _CACHE_TTL:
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


def current_local_account(force: bool = False) -> dict | None:
    """本机客户端最近使用的 profile 账号（用于「当前使用」标记，最多一个）。

    不触发资料网络请求：仅使用已缓存的资料；账号卡片匹配由 cookie 指纹与
    :func:`account_ids_for_local` 完成，避免每次概览都等待资料接口。
    """
    _raw, current = _scan_local_raw(force=force)
    if not current:
        return None
    acc = dict(current)
    key = _profile_cache_key(acc)
    with _LOCK:
        hit = _PROFILE_CACHE.get(key)
    if hit and (hit[1].get("uid") or hit[1].get("name")):
        acc = _apply_identity(acc, hit[1])
    extra = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
    extra = dict(extra)
    extra["cookie_key"] = _clean_text(extra.get("cookie_key")) or key
    acc["extra"] = extra
    return acc


def find_account(account_id: str, force: bool = True) -> dict | None:
    target = str(account_id or "").strip()
    if not target:
        return None
    for acc in read_accounts(force=force):
        if target in {
            str(acc.get("id") or ""), str(acc.get("uid") or ""),
            str(acc.get("account_id") or ""), str(acc.get("dedupe_key") or ""),
        }:
            return acc
    return None


# ---------------------------------------------------------------------------
# HTTP 请求
# ---------------------------------------------------------------------------

def _common_params(acc: dict) -> dict:
    seed = _profile_cache_key(acc) or _clean_text(acc.get("uid")) or "doubao"
    h = hashlib.sha256(f"doubao-dev:{seed}".encode("utf-8")).digest()
    web_id = "76" + "".join(str(b % 10) for b in h[:8])
    tea_uuid = "".join(str(b % 10) for b in h[8:16]).ljust(16, "7")
    return {
        "version_code": "20800",
        "language": "zh",
        "device_platform": "web",
        "doubao_device_platform": "web",
        "aid": "497858",
        "real_aid": "497858",
        "pkg_type": "release_version",
        "pc_version": CLIENT_VERSION,
        "doubao_pc_version": PC_VERSION,
        "samantha_web": "1",
        "web_platform": "desktop",
        "use-olympus-account": "1",
        "web_tab_id": str(uuid.uuid4()),
        "web_id": web_id,
        "tea_uuid": tea_uuid,
        "device_id": "",
        "region": "CN",
        "sys_region": "CN",
    }


def _request_headers(acc: dict, has_body: bool, referer: str | None = None) -> dict:
    cookies = _cookies_from_payload(acc.get("access_token") or "")
    header = cookie_header(cookies)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": ORIGIN,
        "Referer": referer or f"{ORIGIN}/pc/agent-explore",
        "User-Agent": _user_agent(),
        "Cookie": header,
        "Agw-Js-Conv": "str",
    }
    if has_body:
        headers["Content-Type"] = "application/json"
    return headers


def _body_error(body) -> str:
    raw = body.get("error") if isinstance(body, dict) else None
    if isinstance(raw, dict):
        return _clean_text(raw.get("message") or raw.get("msg") or raw.get("code"))
    if isinstance(raw, str):
        return _clean_text(raw)
    return ""


def _request(acc: dict, method: str, path: str, body: dict | None = None, *,
             timeout: int = 20, retries: int = 1, use_common_params: bool = True,
             extra_params: dict | None = None, referer: str | None = None) -> dict:
    cookies = _cookies_from_payload(acc.get("access_token") or "")
    if not cookies or not _has_session_cookie(cookies):
        return {"ok": False, "auth": True, "code": 401, "message": "豆包登录已过期，请打开豆包电脑版重新登录后重新导入"}
    params = _common_params(acc) if use_common_params else {}
    if extra_params:
        params.update(extra_params)
    url = ORIGIN + path
    if params:
        sep = "&" if "?" in url else "?"
        url += sep + urllib.parse.urlencode(params)
    data = None
    if method.upper() != "GET":
        data = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
    headers = _request_headers(acc, data is not None, referer=referer)
    last_err = ""
    attempts = max(0, int(retries)) + 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=sslctx.default_context()) as resp:
                status = getattr(resp, "status", 200)
                text = resp.read().decode("utf-8", errors="replace") or "{}"
            try:
                payload = json.loads(text)
            except ValueError:
                return {"ok": False, "auth": False, "code": status,
                        "message": f"豆包接口返回无法解析（HTTP {status}）"}
            if not isinstance(payload, dict):
                return {"ok": False, "auth": False, "code": status, "message": "豆包接口返回格式异常"}
            return _parse_response(payload, status)
        except urllib.error.HTTPError as exc:
            status = getattr(exc, "code", 0)
            try:
                raw_text = exc.read().decode("utf-8", errors="replace") or "{}"
                payload = json.loads(raw_text)
            except Exception:
                payload = {}
            if status == 401 or status == 403:
                return {"ok": False, "auth": True, "code": status,
                        "message": "豆包登录已过期，请打开豆包电脑版重新登录后重新导入",
                        "raw": payload if isinstance(payload, dict) else {}}
            if status == 429:
                return {"ok": False, "auth": False, "code": 429,
                        "message": "豆包接口请求过于频繁，请稍后重试",
                        "raw": payload if isinstance(payload, dict) else {}}
            if isinstance(payload, dict) and payload:
                parsed = _parse_response(payload, status)
                if not parsed.get("ok") and status not in (401, 403, 429):
                    return parsed
            return {"ok": False, "auth": False, "code": status,
                    "message": _body_error(payload) or f"豆包接口请求失败（HTTP {status}）"}
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
                continue
    return {"ok": False, "auth": False, "network": True, "code": 0,
            "message": f"豆包接口请求失败：{last_err or '网络错误'}"}


def _parse_response(payload: dict, http_status: int = 200) -> dict:
    code_raw = payload.get("code")
    if code_raw is None:
        code_raw = payload.get("status_code")
    if code_raw is None:
        code_raw = payload.get("error_code")
    if code_raw is None:
        code_raw = 0 if payload.get("data") is not None else -1
    code = _int_value(code_raw, -1)
    msg = _clean_text(payload.get("msg") or payload.get("message") or _body_error(payload))
    if http_status == 401 or http_status == 403 or code in LOGIN_INVALID_CODES:
        return {"ok": False, "auth": True, "code": code if code not in (0, -1) else http_status,
                "message": msg or "豆包登录已过期，请打开豆包电脑版重新登录后重新导入",
                "raw": payload}
    if http_status == 429:
        return {"ok": False, "auth": False, "code": 429,
                "message": msg or "豆包接口请求过于频繁，请稍后重试", "raw": payload}
    if http_status >= 400:
        return {"ok": False, "auth": False, "code": code if code not in (0, -1) else http_status,
                "message": msg or f"豆包接口请求失败（HTTP {http_status}）", "raw": payload}
    if code in (0, 200):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        return {"ok": True, "code": code, "data": data, "raw": payload}
    if code == SIGNIN_OFFICIAL_CLIENT_CODE:
        return {"ok": False, "auth": False, "official_client_required": True, "code": code,
                "message": SIGNIN_OFFICIAL_CLIENT_MESSAGE, "server_message": msg, "raw": payload}
    return {"ok": False, "auth": False, "code": code,
            "message": msg or f"豆包接口返回异常（code={code_raw}）", "raw": payload}


# ---------------------------------------------------------------------------
# 签到状态 / 签到
# ---------------------------------------------------------------------------

def _checkin_lock(account_id: str) -> threading.Lock:
    key = str(account_id or "default")
    with _CHECKIN_LOCKS_GUARD:
        lock = _CHECKIN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CHECKIN_LOCKS[key] = lock
        return lock


def _parse_detail(data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
    progress = data.get("progress") if isinstance(data.get("progress"), dict) else {}
    total_earned = _amount(progress.get("total_amount"))
    task = None
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if _clean_text(t.get("task_kind")) == "daily_signin" or _clean_text(t.get("campaign_code")) == "daily_signin":
            task = t
            break
    if task is None:
        kinds = []
        for t in tasks:
            if isinstance(t, dict):
                k = _clean_text(t.get("task_kind") or t.get("campaign_code"))
                if k and k not in kinds:
                    kinds.append(k)
        msg = "该豆包账号没有「每日签到」任务（工作版/企业账号可能不提供）"
        if kinds:
            msg += f"；当前任务：{'/'.join(kinds[:6])}"
        return {
            "ok": True, "active": False, "today_checked_in": False,
            "today_claimable": False, "today_credit": None, "status": "inactive",
            "terminal": True, "message": msg, "total_earned": total_earned,
        }
    daily = task.get("daily_checkin") if isinstance(task.get("daily_checkin"), dict) else {}
    reward = daily.get("reward") if isinstance(daily.get("reward"), dict) else {}
    reward_amount = _amount(reward.get("reward_amount"))
    if reward_amount is None:
        reward_amount = _amount(daily.get("reward_amount"))
    checked = bool(daily.get("checked_in_today"))
    streak = _int_value(daily.get("continuous_days"), 0)
    total_days = _int_value(daily.get("total_days"), 0)
    last_date = _clean_text(daily.get("last_checkin_date"))
    return {
        "ok": True, "active": True, "today_checked_in": checked,
        "today_claimable": not checked, "today_credit": reward_amount,
        "streak_days": streak, "total_days": total_days,
        "last_checkin_date": last_date, "total_earned": total_earned,
        "reward_type": _clean_text(reward.get("reward_type")),
        "reward_status": daily.get("reward_status"),
        "status": "already_checked" if checked else "active",
        "message": "今日已签到" if checked else "",
    }


def status_for(acc: dict) -> dict:
    """查询豆包每日签到状态（只读，不领取）。"""
    res = _request(
        acc, "POST", DETAIL_PATH, {"campaign_group_code": CAMPAIGN_GROUP},
        timeout=15, retries=1,
    )
    if not res.get("ok"):
        if res.get("auth"):
            return {"ok": False, "auth": True, "code": res.get("code"),
                    "message": res.get("message") or "豆包登录已过期"}
        if (res.get("official_client_required")
                or _int_value(res.get("code")) == SIGNIN_OFFICIAL_CLIENT_CODE):
            return {
                "ok": False, "auth": False, "service_error": True,
                "code": res.get("code") or SIGNIN_OFFICIAL_CLIENT_CODE,
                "message": "豆包签到状态暂时不可用（710010702），请稍后重试",
            }
        return {"ok": False, "auth": False, "code": res.get("code") or 0,
                "message": res.get("message") or "查询豆包签到状态失败"}
    out = _parse_detail(res.get("data") or {})
    if out.get("retryable") is None:
        out["retryable"] = False
    return out


def _report_click(acc: dict) -> None:
    """签到的前置点击上报（best-effort，失败不影响签到）。"""
    try:
        _request(
            acc, "POST", REPORT_PATH,
            {
                "event_type": "click",
                "biz_event_name": "daily_signin",
                "biz_params": {
                    "campaign_code": "daily_signin",
                    "campaign_group_code": CAMPAIGN_GROUP,
                },
                "card_event": {"card_group_id": "", "campaign_code": "daily_signin"},
            },
            timeout=10, retries=0,
        )
    except Exception:
        pass


def _official_client_required_result(code, msg: str = "") -> dict:
    return {
        "ok": True, "status": "inactive", "active": False,
        "today_checked_in": False, "manual_required": True,
        "retryable": False, "terminal": True,
        "code": code or SIGNIN_OFFICIAL_CLIENT_CODE,
        "message": SIGNIN_OFFICIAL_CLIENT_MESSAGE,
        "server_message": msg,
    }


def is_official_client_required_state(st: dict | None) -> bool:
    """是否为「需到豆包电脑版活动页手动签到」的当日状态。

    新记录带 ``manual_required=True``；旧版本把 710010702 落成可重试的 inactive，
    message 是服务端的「系统错误」或含错误码的默认文案，这里一并识别。
    """
    if not isinstance(st, dict) or str(st.get("status") or "") != "inactive":
        return False
    if st.get("manual_required"):
        return True
    msg = str(st.get("message") or "").strip()
    return msg == "系统错误" or str(SIGNIN_OFFICIAL_CLIENT_CODE) in msg


def stored_checkin_view(st: dict | None) -> dict:
    """展示/调度读取签到状态时，把旧版 710010702 记录归一为手动签到终态。"""
    if not isinstance(st, dict):
        return {}
    if not is_official_client_required_state(st):
        return st
    out = dict(st)
    out["manual_required"] = True
    out["message"] = SIGNIN_OFFICIAL_CLIENT_MESSAGE
    return out


def _checkin_from_ok_data(acc: dict, data: dict, st: dict) -> dict | None:
    """解析签到接口的成功响应；未确认到账时返回 None。"""
    data = data if isinstance(data, dict) else {}
    idempotent = bool(data.get("idempotent"))
    raw_checked = data.get("checked_in")
    raw_today = data.get("checked_in_today")
    explicit_false = ((("checked_in" in data) and not raw_checked)
                      or (("checked_in_today" in data) and not raw_today))
    direct_confirm = bool(idempotent or raw_checked or raw_today)
    confirmed = bool(direct_confirm or (not explicit_false
                                        and data.get("reward_amount") not in (None, "")))
    if not confirmed:
        return None
    # 回读一次详情获取最新的连签/累计天数（失败时沿用旧值）
    new_st = None
    try:
        probe = _request(acc, "POST", DETAIL_PATH, {"campaign_group_code": CAMPAIGN_GROUP},
                         timeout=10, retries=0)
        if probe.get("ok"):
            new_st = _parse_detail(probe.get("data") or {})
    except Exception:
        new_st = None
    # 仅凭 reward_amount 推断成功时，用明细回读再确认；明细明确未签则视为未到账。
    if (not direct_confirm) and new_st is not None and not new_st.get("today_checked_in"):
        return None
    credit = _amount(data.get("reward_amount"))
    if credit is None and new_st:
        credit = new_st.get("today_credit")
    if credit is None:
        credit = st.get("today_credit")
    streak = (_int_value(new_st.get("streak_days"), 0) if new_st and new_st.get("streak_days")
              else _int_value(st.get("streak_days"), 0) + (0 if idempotent else 1))
    total_days = (_int_value(new_st.get("total_days"), 0) if new_st and new_st.get("total_days")
                  else _int_value(st.get("total_days"), 0) + (0 if idempotent else 1))
    last_date = (_clean_text(new_st.get("last_checkin_date")) if new_st else "") or _beijing_day()
    status = "already_checked" if idempotent else "success"
    if idempotent:
        msg = "今日已签到"
    else:
        msg = f"签到成功 +{credit} 额度" if credit is not None else "签到成功"
    return {
        "ok": True, "status": status, "active": True, "today_checked_in": True,
        "today_claimable": False, "credit": credit,
        "streak_days": streak, "total_days": total_days,
        "last_checkin_date": last_date,
        "total_earned": (new_st or {}).get("total_earned") or st.get("total_earned"),
        "message": msg, "terminal": False,
    }


def checkin_account(platform: str, acc: dict) -> dict:
    """执行每日签到：先查状态，已签跳过，未签才发送一次领取请求。"""
    account_id = str(acc.get("id") or acc.get("account_id") or acc.get("uid") or "")
    with _checkin_lock(account_id):
        st = status_for(acc)
        if not st.get("ok"):
            auth = bool(st.get("auth"))
            return {
                "ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                "code": st.get("code"), "message": st.get("message") or "查询豆包签到状态失败",
                "terminal": auth,
            }
        if st.get("today_checked_in"):
            return {
                "ok": True, "status": "already_checked", "active": True,
                "today_checked_in": True, "credit": st.get("today_credit"),
                "streak_days": st.get("streak_days") or 0,
                "total_days": st.get("total_days") or 0,
                "last_checkin_date": st.get("last_checkin_date") or _beijing_day(),
                "total_earned": st.get("total_earned"),
                "message": "今日已签到", "terminal": False,
            }
        if st.get("active") is False:
            return {
                "ok": True, "status": "inactive", "active": False,
                "today_checked_in": False, "retryable": bool(st.get("retryable")),
                "message": st.get("message") or "该豆包账号当前不可签到",
                "terminal": not bool(st.get("retryable")),
            }
        _report_click(acc)
        res = _request(acc, "POST", CHECKIN_PATH, {"scene": CAMPAIGN_GROUP},
                       timeout=15, retries=0)
        # 网络/超时：先回读详情确认是否已到账，避免重复写入
        if res.get("network"):
            probe = status_for(acc)
            if probe.get("ok") and probe.get("today_checked_in"):
                ok_res = _checkin_from_ok_data(
                    acc, {"checked_in": True, "reward_amount": probe.get("today_credit")}, st)
                if ok_res:
                    ok_res["message"] = "签到成功（已复核到账）"
                    return ok_res
            return {
                "ok": False, "status": "failed", "auth": False, "terminal": False,
                "code": 0, "message": res.get("message") or "豆包签到网络异常，稍后重试",
            }
        if not res.get("ok"):
            if res.get("auth"):
                return {
                    "ok": False, "status": "invalid", "auth": True, "terminal": True,
                    "code": res.get("code"),
                    "message": res.get("message") or "豆包登录已过期，请打开豆包电脑版重新登录后重新导入",
                }
            if (res.get("official_client_required")
                    or _int_value(res.get("code")) == SIGNIN_OFFICIAL_CLIENT_CODE):
                probe = status_for(acc)
                if probe.get("ok") and probe.get("today_checked_in"):
                    ok_res = _checkin_from_ok_data(
                        acc, {"idempotent": True, "checked_in": True,
                              "reward_amount": probe.get("today_credit")}, st)
                    if ok_res:
                        ok_res["message"] = "今日已签到"
                        return ok_res
                return _official_client_required_result(
                    res.get("code"), str(res.get("server_message") or res.get("message") or ""))
            return {
                "ok": False, "status": "failed", "auth": False, "terminal": True,
                "code": res.get("code"), "message": res.get("message") or "豆包签到失败",
            }
        data = res.get("data") or {}
        # 业务错误可能藏在 code=0 的 data.biz_error 中
        biz_err = data.get("biz_error") if isinstance(data, dict) else None
        if isinstance(biz_err, dict) and biz_err:
            bcode = _int_value(biz_err.get("code") or biz_err.get("error_code"), 0)
            bmsg = _clean_text(biz_err.get("message") or biz_err.get("msg"))
            if bcode in LOGIN_INVALID_CODES:
                return {
                    "ok": False, "status": "invalid", "auth": True, "terminal": True,
                    "code": bcode, "message": bmsg or "豆包登录已过期",
                }
            if bcode == SIGNIN_OFFICIAL_CLIENT_CODE:
                probe = status_for(acc)
                if probe.get("ok") and probe.get("today_checked_in"):
                    ok_res = _checkin_from_ok_data(
                        acc, {"idempotent": True, "checked_in": True,
                              "reward_amount": probe.get("today_credit")}, st)
                    if ok_res:
                        ok_res["message"] = "今日已签到"
                        return ok_res
                return _official_client_required_result(bcode, bmsg)
            return {
                "ok": False, "status": "failed", "auth": False, "terminal": True,
                "code": bcode, "message": bmsg or "豆包签到业务失败",
            }
        ok_res = _checkin_from_ok_data(acc, data, st)
        if ok_res:
            return ok_res
        # code=0 但未确认到账：回读状态，仍未确认则视为待复核失败（允许调度稍后重试）
        probe = status_for(acc)
        if probe.get("ok") and probe.get("today_checked_in"):
            ok_res = _checkin_from_ok_data(
                acc, {"checked_in": True, "reward_amount": probe.get("today_credit")}, st)
            if ok_res:
                ok_res["message"] = "签到成功（已复核到账）"
                return ok_res
        return {
            "ok": False, "status": "failed", "auth": False, "terminal": False,
            "code": 0, "message": "豆包签到接口返回成功但未确认到账，稍后重试",
        }


def checkin_one(platform: str, account_id: str) -> dict:
    acc = find_account(account_id, force=True)
    if not acc:
        return {"ok": False, "status": "invalid", "auth": True,
                "message": "未找到该账号的登录凭据，请打开豆包电脑版重新登录并导入"}
    res = checkin_account(platform, acc)
    res["account_id"] = account_id
    res["name"] = acc.get("name") or account_id
    return res


def refresh_status(platform: str) -> dict:
    accounts = read_accounts(force=True)
    if not accounts:
        return {"ok": True, "items": {}, "today": date.today().isoformat()}
    with ThreadPoolExecutor(max_workers=min(4, len(accounts))) as ex:
        states = dict(zip([a["id"] for a in accounts], ex.map(lambda a: status_for(a), accounts)))
    return {"ok": True, "items": states, "today": date.today().isoformat()}


def persist_status(conn, items: dict, today: str | None = None) -> None:
    from . import ro_common
    ro_common.write_status(
        conn, PLATFORM, items, today,
        already_msg="今日已签到",
        inactive_msg="当前不可签到",
        auth_default_msg="豆包登录已过期，请打开豆包电脑版重新登录后重新导入",
        auth_check=lambda st: bool(st.get("auth")) or _int_value(st.get("code")) in LOGIN_INVALID_CODES,
        checked_by_status=True,
        inactive_uses_st_message=True,
        manual_required_inactive=True,
        manual_required_msg=SIGNIN_OFFICIAL_CLIENT_MESSAGE,
        clear_mode="keep_inactive",
    )


# ---------------------------------------------------------------------------
# 额度 / 套餐
# ---------------------------------------------------------------------------

def _overview_packages(overview: dict, now_ms: int) -> list[dict]:
    overview = overview if isinstance(overview, dict) else {}
    out: list[dict] = []
    balance = overview.get("quota_balance_overview")
    top_items = balance.get("top_items") if isinstance(balance, dict) else None
    if isinstance(top_items, list) and top_items:
        for item in top_items:
            if not isinstance(item, dict):
                continue
            end_ms = _amount(item.get("end_time") or item.get("subscription_end_time"))
            if end_ms is not None and int(end_ms) <= now_ms:
                continue
            total = _amount(item.get("total_amount"))
            used = _amount(item.get("used_amount"))
            remaining = None
            if total is not None and used is not None:
                remaining = max(0, round(float(total) - float(used), 2))
                if remaining == int(remaining):
                    remaining = int(remaining)
            if total is None and remaining is None:
                continue
            name = _clean_name(item.get("display_name") or item.get("title") or item.get("name")) or "体验额度"
            group = ""
            cat = _int_value(item.get("category"), 0)
            group_map = {1: "套餐", 2: "购买", 3: "赠送"}
            if cat in group_map:
                group = group_map[cat]
            exp_ms = int(end_ms) if end_ms is not None else None
            expiring = bool(exp_ms and 0 < exp_ms - now_ms <= 86_400_000 and (remaining or 0) > 0)
            pkg = {
                "name": name,
                "group": group,
                "remaining": remaining,
                "total": total,
                "expiresAtMs": exp_ms,
                "expiringSoon": expiring,
            }
            out.append(pkg)
        if out:
            return out
    # 兜底：活动奖励明细
    rows = overview.get("incentive_quota_entitlements")
    if not isinstance(rows, list):
        rows = overview.get("entitlements")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            disp = row.get("display") if isinstance(row.get("display"), dict) else {}
            name = _clean_name(disp.get("title") or row.get("title") or row.get("display_name")) or "体验额度"
            end_ms = _amount(row.get("end_time") or row.get("subscription_end_time"))
            if end_ms is not None and int(end_ms) <= now_ms:
                continue
            total = _amount(row.get("total_amount"))
            used = _amount(row.get("used_amount"))
            if total is None or used is None:
                continue
            rem = max(0, round(float(total) - float(used), 2))
            if rem == int(rem):
                rem = int(rem)
            exp_ms = int(end_ms) if end_ms is not None else None
            out.append({
                "name": name,
                "group": "赠送" if "赠" in name or "签到" in name else "",
                "remaining": rem,
                "total": total,
                "expiresAtMs": exp_ms,
                "expiringSoon": bool(exp_ms and 0 < exp_ms - now_ms <= 86_400_000 and rem > 0),
            })
    return out


def _summary_packages(summary: dict) -> list[dict]:
    out: list[dict] = []
    usage = summary.get("quota_blance_usage") if isinstance(summary, dict) else None
    for row in usage or []:
        if not isinstance(row, dict):
            continue
        total = _amount(row.get("total_amount"))
        used = _amount(row.get("used_amount"))
        if total is None and used is None:
            continue
        rem = max(0, round(float(total or 0) - float(used or 0), 2))
        if rem == int(rem):
            rem = int(rem)
        cat = _int_value(row.get("category"), 0)
        out.append({
            "name": _clean_name(row.get("title")) or "体验额度",
            "group": {1: "套餐", 2: "购买", 3: "赠送"}.get(cat, ""),
            "remaining": rem,
            "total": total,
            "expiresAtMs": None,
            "expiringSoon": False,
        })
    return out


def _parse_quota_payload(summary_res: dict, overview_res: dict | None = None) -> dict:
    summary_raw = summary_res.get("raw") if isinstance(summary_res.get("raw"), dict) else {}
    summary = summary_res.get("data") if isinstance(summary_res.get("data"), dict) else {}
    overview_raw = overview_res.get("raw") if isinstance(overview_res, dict) and isinstance(overview_res.get("raw"), dict) else {}
    overview = overview_res.get("data") if isinstance(overview_res, dict) and isinstance(overview_res.get("data"), dict) else {}
    # 有些响应字段在 raw 顶层（不在 data 里）
    if not summary and isinstance(summary_raw.get("data"), dict):
        summary = summary_raw["data"]
    if not overview and isinstance(overview_raw.get("data"), dict):
        overview = overview_raw["data"]
    now_ms = int(time.time() * 1000)
    packages = _overview_packages(overview, now_ms)
    if not packages:
        packages = _summary_packages(summary)
    remaining = _amount(summary.get("quota_remaining_amount"))
    if remaining is None and summary:
        remaining = _amount(summary.get("remaining"))
    if remaining is None:
        rem_vals = [p.get("remaining") for p in packages if p.get("remaining") is not None]
        if rem_vals:
            remaining = round(sum(float(x) for x in rem_vals), 2)
    total = None
    usage = summary.get("quota_blance_usage") if isinstance(summary, dict) else None
    if isinstance(usage, list) and usage:
        vals = [_amount(x.get("total_amount")) for x in usage if isinstance(x, dict)]
        vals = [v for v in vals if v is not None]
        if vals:
            total = round(sum(float(v) for v in vals), 2)
    if total is None:
        vals = [p.get("total") for p in packages if p.get("total") is not None]
        if vals:
            total = round(sum(float(v) for v in vals), 2)
    if total is not None and total == int(total):
        total = int(total)
    if remaining is not None and remaining == int(remaining):
        remaining = int(remaining)
    sub = summary.get("current_subscription") if isinstance(summary.get("current_subscription"), dict) else {}
    disp = sub.get("display") if isinstance(sub.get("display"), dict) else {}
    plan = _clean_name(disp.get("short_name") or disp.get("product_name"))
    if not plan:
        plan = _clean_name(overview.get("plan_name"))
    member = summary.get("member_info") if isinstance(summary.get("member_info"), dict) else {}
    if not plan:
        if member.get("hasEnterpriseSubscription"):
            plan = "企业版"
        elif member.get("hasActiveSubscription"):
            plan = "个人订阅"
        else:
            plan = "免费体验"
    # 套餐到期时间
    reset_ms = _amount(sub.get("end_time")) if isinstance(sub, dict) else None
    if reset_ms is None or int(reset_ms or 0) <= 0:
        reset_ms = None
    expiries = []
    expiring_total = 0.0
    expiring_packages = []
    for p in packages:
        exp_ms = p.get("expiresAtMs")
        rem = p.get("remaining") or 0
        if exp_ms and int(exp_ms) > now_ms:
            expiries.append(int(exp_ms))
            if int(exp_ms) - now_ms <= 86_400_000 and rem > 0:
                expiring_total += float(rem)
                expiring_packages.append({
                    "name": p.get("name") or "体验额度",
                    "remaining": rem,
                    "expiresAtMs": int(exp_ms),
                    "expireAt": exp_ms,
                })
    live_expiries = [p.get("expiresAtMs") for p in packages
                     if p.get("expiresAtMs") and p.get("expiresAtMs") > now_ms and (p.get("remaining") or 0) > 0]
    earliest = min(live_expiries) if live_expiries else (min(expiries) if expiries else None)
    expiring_soon = 0
    if expiring_packages:
        expiring_soon = round(expiring_total, 2)
        if expiring_soon == int(expiring_soon):
            expiring_soon = int(expiring_soon)
    qdata = {
        "remainingCredits": remaining,
        "totalCredits": total,
        "packages": packages,
        "plan": plan,
        "expiring_soon": expiring_soon,
        "expiring_packages": expiring_packages,
    }
    if earliest:
        qdata["earliestExpiryAtMs"] = int(earliest)
        qdata["nextExpiryAtMs"] = int(earliest)
    if reset_ms and int(reset_ms) > now_ms:
        qdata["resetAtMs"] = int(reset_ms)
        qdata["planResetAt"] = int(reset_ms)
    if member:
        qdata["membership"] = {
            "hasActiveSubscription": bool(member.get("hasActiveSubscription")),
            "hasEnterpriseSubscription": bool(member.get("hasEnterpriseSubscription")),
            "usr_type": member.get("usr_type"),
        }
    if disp:
        parts = []
        for val in (disp.get("product_name"), disp.get("short_name")):
            name_part = _clean_name(val)
            if name_part and name_part not in parts:
                parts.append(name_part)
        if parts:
            qdata["plan_note"] = " · ".join(parts)
            qdata["planNote"] = qdata["plan_note"]
    return qdata


def quota(acc: dict, timeout: int = 20) -> dict:
    """查询豆包体验额度、套餐与到期明细。"""
    aid = acc.get("id") or acc.get("account_id") or acc.get("uid") or ""
    params = {"aid": "497858", "device_platform": "web"}
    body = {"product_line": "membership"}
    summary_res = _request(
        acc, "POST", QUOTA_SUMMARY_PATH, body, timeout=timeout, retries=1,
        use_common_params=False, extra_params=params,
    )
    if not summary_res.get("ok"):
        auth = bool(summary_res.get("auth"))
        msg = summary_res.get("message") or ("豆包登录已过期" if auth else "额度查询失败")
        if auth:
            msg = "豆包登录已过期，请打开豆包电脑版重新登录后重新导入"
        return {
            "accountId": aid, "platform": PLATFORM, "error": msg, "auth": auth,
            "quota": {"status": "invalid" if auth else "error", "error": msg,
                      "updatedAt": int(time.time())},
        }
    overview_res = _request(
        acc, "POST", QUOTA_OVERVIEW_PATH, body, timeout=min(timeout, 15), retries=0,
        use_common_params=False, extra_params=params,
    )
    if not overview_res.get("ok") and overview_res.get("auth"):
        msg = "豆包登录已过期，请打开豆包电脑版重新登录后重新导入"
        return {
            "accountId": aid, "platform": PLATFORM, "error": msg, "auth": True,
            "quota": {"status": "invalid", "error": msg, "updatedAt": int(time.time())},
        }
    qdata = _parse_quota_payload(summary_res, overview_res if overview_res.get("ok") else None)
    status = "available" if qdata.get("remainingCredits") is not None else "ok"
    return {
        "accountId": aid, "platform": PLATFORM,
        "quota": {"data": qdata, "status": status, "updatedAt": int(time.time())},
    }

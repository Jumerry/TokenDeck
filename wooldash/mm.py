"""MiniMax Code 账号签到与额度（直接调用官方接口）。

运行时凭据来自用户显式导入后保存在本工具库中的账号副本（官方授权 / 本机客户端登录态 /
Cockpit 一次性导入 / JSON 导入）；Cockpit 加密文件仅在导入预览/确认导入时只读访问。
签到记录与额度缓存保存在本工具自己的库里。
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

from . import aesgcm, mm_oauth, sslctx, transfer

PLATFORM = "minimaxcode"
ACCOUNT_DIR = "minimax_code_accounts"
CN_HOST = "https://agent.minimax.cn"
INTL_HOST = "https://agent.minimax.io"
AGENT_ORIGINS = {
    "cn": ("https://code.minimax.cn", "https://agent.minimax.cn"),
    "intl": ("https://agent.minimax.io",),
}
MINIMAX_DESKTOP_VERSION = "3.1.27"
TZ = "Asia/Shanghai"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_LOCK = threading.Lock()
_TOKEN_LOCK = threading.Lock()
_ACCOUNT_LOCKS_GUARD = threading.Lock()
_ACCOUNT_LOCKS: dict[str, threading.RLock] = {}
_CHECKIN_LOCKS_GUARD = threading.Lock()
_CHECKIN_LOCKS: dict[str, threading.RLock] = {}
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_TTL = 20.0
_DEFAULT_TIMEOUT = 30
# 统一走跨平台信任库回退，共享 sslctx 懒加载上下文（修复 PyInstaller 打包版 CA 路径失效）
_ssl_ctx = sslctx.default_context


def _account_lock(account_id: str) -> threading.RLock:
    key = str(account_id or "")
    with _ACCOUNT_LOCKS_GUARD:
        return _ACCOUNT_LOCKS.setdefault(key, threading.RLock())


def _checkin_lock(account_id: str) -> threading.RLock:
    key = str(account_id or "")
    with _CHECKIN_LOCKS_GUARD:
        return _CHECKIN_LOCKS.setdefault(key, threading.RLock())


def _region_key(region: str | None) -> str:
    value = str(region or "cn").strip().lower()
    return "intl" if value in ("intl", "international", "global", "en") else "cn"


def _iana_timezone() -> str:
    env = str(os.environ.get("TZ") or "").strip().lstrip(":")
    if env and "/" in env:
        return env
    for path in ("/etc/timezone",):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if value:
                return value
        except OSError:
            pass
    try:
        target = os.path.realpath("/etc/localtime")
        marker = f"{os.sep}zoneinfo{os.sep}"
        if marker in target:
            value = target.split(marker, 1)[1].replace(os.sep, "/").strip("/")
            if value:
                return value
    except OSError:
        pass
    return TZ


def _timezone_offset_minutes() -> int:
    offset = datetime.now().astimezone().utcoffset()
    seconds = int(offset.total_seconds()) if offset is not None else 8 * 3600
    return -int(seconds / 60)


def _md5_hex(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()


def _encode_uri_component(value: str) -> str:
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.!~*'()"
    return urllib.parse.quote(str(value), safe=safe)


def _encode_query_component(value: str) -> str:
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.*"
    return urllib.parse.quote_plus(str(value), safe=safe)


def _device_id_for(account_id: str) -> str:
    digest = hashlib.md5(str(account_id or "").encode("utf-8")).digest()
    value = int.from_bytes(digest[:4], "big")
    return f"{10_000_000 + value % 90_000_000:08d}"


def _signed_params(path: str, extra_query: list[tuple[str, str]] | None,
                   account_id: str, real_user_id: str | None, is_post: bool,
                   *, timestamp: int | None = None,
                   timezone_offset: int | None = None) -> dict:
    ts = int(time.time() if timestamp is None else timestamp)
    tz_offset = _timezone_offset_minutes() if timezone_offset is None else int(timezone_offset)
    os_name = "Windows" if os.name == "nt" else ("macOS" if sys.platform == "darwin" else "Linux")
    params = [
        ("device_platform", "web"),
        ("biz_id", "3"),
        ("app_id", "3001"),
        ("version_code", "22201"),
        ("unix", str(ts)),
        ("timezone_offset", str(tz_offset)),
        ("is_desktop", "1"),
        ("desktop_version", MINIMAX_DESKTOP_VERSION),
        ("sys_language", "zh"),
        ("lang", "zh"),
        ("device_id", _device_id_for(account_id)),
        ("os_name", os_name),
        ("browser_name", "Chrome"),
        ("user_id", str(real_user_id or "").strip() or "0"),
        ("screen_width", "1920"),
        ("screen_height", "1080"),
    ]
    params.extend((str(k), str(v)) for k, v in (extra_query or []))
    params.append(("client", "desktop"))
    query = "&".join(
        f"{_encode_query_component(k)}={_encode_query_component(v)}" for k, v in params
    )
    path_with_query = f"{path}&{query}" if "?" in path else f"{path}?{query}"
    body = "{}" if is_post else ""
    signature = _md5_hex(f"{ts}I*7Cf%WZ#S&%1RlZJ&C2{body}")
    yy = _md5_hex(
        f"{_encode_uri_component(path_with_query)}{{}}{_md5_hex(str(ts))}ooui"
    )
    return {
        "path_with_query": path_with_query,
        "timestamp": ts,
        "signature": signature,
        "yy": yy,
        "tz_offset": tz_offset,
    }
def _parse_account(path: str, key: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            env = json.load(fh)
        data = json.loads(aesgcm.decrypt_cockpit_envelope(env, key))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    token = str(data.get("access_token") or "")
    if not token:
        return None

    def _sec(value) -> int:
        try:
            v = int(value or 0)
        except (TypeError, ValueError):
            return 0
        if v > 10_000_000_000:  # 毫秒 → 秒
            v //= 1000
        return v

    expires = _sec(data.get("expires_at"))
    refresh = str(data.get("refresh_token") or "")
    refresh_expires = _sec(data.get("refresh_expires_at") or data.get("refresh_token_expires_at"))
    if not refresh_expires and refresh:
        refresh_expires = transfer._jwt_exp(refresh)
    region = str(data.get("region") or "cn").lower()
    host = CN_HOST if region in ("", "cn", "china", "mainland") else INTL_HOST
    email = str(data.get("email") or "")
    nickname = str(data.get("nickname") or data.get("name") or "")
    name = nickname or (email if email and email.lower() not in ("unknown", "none", "null") else "") or os.path.splitext(os.path.basename(path))[0]
    out = {
        "id": str(data.get("id") or os.path.splitext(os.path.basename(path))[0]),
        "name": name,
        "email": email,
        "access_token": token,
        "refresh_token": refresh,
        "token_type": str(data.get("token_type") or "Bearer"),
        "uid": str(data.get("uid") or ""),
        "region": region,
        "host": host,
        "expires_at": expires,
        "refresh_expires_at": refresh_expires,
    }
    for key in (
        "plan_type", "quota_raw", "auth_raw", "profile_raw", "status", "status_reason",
        "quota_query_last_error", "quota_query_last_error_at", "usage_updated_at",
        "last_checkin_time", "checkin_streak", "checkin_rewards",
        "checkin_dates", "streak_bonus_days", "streak_bonus_credit", "last_used",
        "last_switched_at", "auth_file", "tags",
    ):
        if key in data and data.get(key) is not None:
            out[key] = data.get(key)
    return out


def read_cockpit_accounts(force: bool = False) -> list[dict]:
    """只读取 Cockpit 保存的 MiniMax 账号文件；导入预览使用，避免把本工具副本再当成 Cockpit 来源。"""
    key = transfer._read_key()
    out = []
    if key:
        d = os.path.join(transfer.COCKPIT_DIR, ACCOUNT_DIR)
        for path in sorted(glob.glob(os.path.join(d, "*.json"))):
            if path.endswith(".bak"):
                continue
            acc = _parse_account(path, key)
            if acc:
                acc["source"] = "cockpit"
                out.append(acc)
    return out


def clear_cache() -> None:
    with _LOCK:
        _CACHE.pop(PLATFORM, None)
    try:
        _LOCAL_CACHE.clear()
    except Exception:
        pass
    try:
        from . import ro_common
        ro_common.invalidate_ro_cache(PLATFORM)
    except Exception:
        pass


def read_accounts(force: bool = False, strict: bool = False) -> list[dict]:
    """运行时只使用本工具导入/保存的账号副本。

    Cockpit 目录仅在用户显式打开 Cockpit 导入预览或确认导入时读取，
    不做后台默认关联；导入后的凭据保存在本工具自己的 imported_accounts 中。
    strict=True 时数据库读取异常会向上抛出，供同步流程避免误清缓存。
    """
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(PLATFORM)
        if hit and not force and now - hit[0] < _TTL:
            return hit[1]
    out = _merge_accounts([], _imported(strict=strict), now)
    with _LOCK:
        _CACHE[PLATFORM] = (now, out)
    return out


# ---------- 本机 MiniMax Code 客户端登录态（用于「从本机导入」） ----------

_LOCAL_CACHE: dict[str, tuple] = {}


def _local_data_root() -> str:
    """客户端默认 data root：MINIMAX_DATA_DIR → MAVIS_DATA_DIR → DATA_DIR → ~/.minimax。"""
    for key in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR", "DATA_DIR"):
        value = str(os.environ.get(key) or "").strip()
        if value:
            return os.path.expanduser(value)
    return os.path.expanduser("~/.minimax")


def local_auth_dir() -> str:
    env = os.environ.get("MINIMAX_AUTH_JSON")
    if env:
        return os.path.dirname(os.path.expanduser(env))
    return os.path.join(_local_data_root(), "auth")


def _region_from_auth_path(path: str) -> str:
    """由客户端命名空间路径推断工具内 region（目录用 cn / en，工具内用 cn / intl）。"""
    parts = [p.lower() for p in os.path.normpath(path).split(os.sep)]
    if len(parts) >= 3:
        raw = parts[-3]
        if raw in ("en", "intl", "international", "global"):
            return "intl"
        if raw == "cn":
            return "cn"
    if any(p in ("intl", "international", "global") for p in parts):
        return "intl"
    return "cn"


def _local_auth_files() -> list[tuple[str, str]]:
    """返回 [(auth.json 路径, region)]；region 取自 auth/prod/<region>/mcode-public 路径。"""
    env = os.environ.get("MINIMAX_AUTH_JSON")
    if env:
        p = os.path.expanduser(env)
        return [(p, _region_from_auth_path(p))] if os.path.isfile(p) else []
    out: list[tuple[str, str]] = []
    root = _local_data_root()
    for path in sorted(glob.glob(os.path.join(
            root, "auth", "*", "*", "mcode-public", "auth.json"))):
        out.append((path, _region_from_auth_path(path)))
    return out


def local_client_running() -> bool:
    """判断官方 MiniMax Code 客户端是否正在运行，避免并发轮换 refresh token。"""
    override = str(os.environ.get("MINIMAX_CLIENT_RUNNING") or "").strip().lower()
    if override in ("1", "true", "yes"):
        return True
    if override in ("0", "false", "no"):
        return False
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            text = (proc.stdout or "").lower()
            return any(name in text for name in (
                '"minimax code.exe"', '"minimax.exe"', '"minimax code helper.exe"'))
        proc = subprocess.run(
            ["ps", "-ax", "-o", "command="],
            capture_output=True, text=True, timeout=3,
        )
        for line in (proc.stdout or "").splitlines():
            if _ps_command_is_minimax_client(line):
                return True
        return False
    except Exception:
        return False


def _ps_command_is_minimax_client(command: str) -> bool:
    """ps 命令行首个可执行文件是否为 MiniMax Code 客户端（忽略参数里出现的同名路径）。"""
    text = str(command or "").strip()
    matched = re.match(
        r'^(?:"(/[^"]+)"|(/.*?\.app/contents/macos/(?:minimax code|minimax)))(?=\s|$)',
        text, re.IGNORECASE,
    )
    if not matched:
        return False
    executable = (matched.group(1) or matched.group(2) or "").strip('"').lower()
    if executable.endswith("/contents/macos/minimax code"):
        return True
    if executable.endswith("/contents/macos/minimax"):
        tail = text[matched.end():].lower()
        return not tail.startswith(" code")
    return False


def _local_identity(region: str) -> dict:
    from . import ospaths
    home = os.path.expanduser("~")
    base = os.path.join(ospaths.app_support_base(home), "MiniMax")
    candidates = []
    if region == "intl":
        candidates.append(os.path.join(base, "minimax-agent-intl-config.json"))
    else:
        candidates.append(os.path.join(base, "minimax-agent-cn-config.json"))
    candidates.append(os.path.join(base, "minimax-agent-config.json"))
    if os.environ.get("MINIMAX_IDENTITY_JSON"):
        candidates.insert(0, os.path.expanduser(os.environ["MINIMAX_IDENTITY_JSON"]))
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        su = data.get("sharedUser") if isinstance(data.get("sharedUser"), dict) else {}
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        merged = {**user, **su}
        if merged.get("realUserID") or merged.get("userID"):
            return merged
    return {}


def _imported_identity_by_token() -> dict[str, dict]:
    """access_token / refresh_token → 已导入账号，用于补齐 auth.json 未保存的身份信息。"""
    out: dict[str, dict] = {}
    try:
        rows = _imported()
    except Exception:
        return out
    for row in rows:
        if not (row.get("uid") or row.get("dedupe_key")):
            continue
        for token in (row.get("access_token"), row.get("refresh_token")):
            tok = str(token or "").strip()
            if len(tok) >= 12:
                out.setdefault(tok, row)
    return out


def _read_local_auth_state(auth_file: str) -> dict:
    path = os.path.join(os.path.dirname(auth_file), "auth-state.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _current_record_key(records: dict, state: dict) -> str:
    if str(state.get("status") or "") != "authenticated":
        return ""
    try:
        generation = int(state.get("generation") or 0)
    except (TypeError, ValueError):
        generation = 0
    if generation <= 0:
        return ""
    matches = []
    for key, rec in records.items():
        if not isinstance(rec, dict):
            continue
        try:
            rec_generation = int(rec.get("generation") or 0)
        except (TypeError, ValueError):
            rec_generation = 0
        if rec_generation == generation:
            matches.append(key)
    return matches[0] if len(matches) == 1 else ""


def read_local_accounts(force: bool = False,
                        paths: list[tuple[str, str]] | None = None) -> list[dict]:
    """只读读取本机 MiniMax Code 客户端登录态（~/.minimax/auth/.../auth.json）。

    ``paths`` 可传入额外的 ``[(auth.json, region)]``（如绑定实例的命名空间），默认只读
    默认客户端命名空间。额外文件不使用默认客户端的身份配置兜底，避免把默认实例的
    UID 错套到其它实例的记录上。
    """
    out: list[dict] = []
    seen: set[str] = set()
    default_paths = {os.path.abspath(p) for p, _reg in _local_auth_files()}
    candidates = paths if paths is not None else _local_auth_files()
    for path, region in candidates:
        try:
            st = os.stat(path)
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size, region)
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
            records = data.get("records") if isinstance(data, dict) else None
            if isinstance(records, dict):
                by_token = _imported_identity_by_token()
                state = _read_local_auth_state(path)
                current_key = _current_record_key(records, state)
                for key, rec in records.items():
                    if not isinstance(rec, dict):
                        continue
                    client_id = str(rec.get("clientId") or "mcode-public")
                    if client_id != mm_oauth.CLIENT_ID:
                        continue
                    access = str(rec.get("accessToken") or rec.get("access_token") or "")
                    refresh = str(rec.get("refreshToken") or rec.get("refresh_token") or "")
                    if not access and not refresh:
                        continue
                    matched = by_token.get(access) or by_token.get(refresh) or {}
                    is_current = bool(current_key and key == current_key)
                    # 客户端身份配置只描述当前登录账号，不能套到同一 auth.json 的全部历史记录上。
                    is_default_file = os.path.abspath(path) in default_paths
                    identity = (_local_identity(region)
                                if is_default_file and is_current else {})
                    uid = str(matched.get("uid") or matched.get("dedupe_key") or rec.get("userId") or "")
                    if not uid and identity:
                        uid = str(identity.get("realUserID") or identity.get("real_user_id") or "")
                    if not uid:
                        uid = "mm_" + hashlib.sha1((access or refresh).encode("utf-8")).hexdigest()[:16]
                    exp_raw = rec.get("expiresAtMs") or rec.get("expires_at") or 0
                    try:
                        exp = int(float(exp_raw))
                        if exp > 10_000_000_000:
                            exp //= 1000
                    except (TypeError, ValueError):
                        exp = 0
                    name = str(identity.get("subUserName") or identity.get("sub_user_name")
                               or identity.get("userName") or identity.get("user_name")
                               or identity.get("name") or "")
                    email = str(identity.get("userMail") or identity.get("email") or "")
                    if matched:
                        name = str(matched.get("name") or name)
                        email = str(matched.get("email") or email)
                    if not name:
                        name = email or uid
                    aid = f"minimax_code_{hashlib.md5(uid.encode('utf-8')).hexdigest()}"
                    try:
                        generation = int(rec.get("generation") or 0)
                    except (TypeError, ValueError):
                        generation = 0
                    login_epoch = str(rec.get("loginEpoch") or rec.get("login_epoch") or "")
                    acc = {
                        "id": aid,
                        "account_id": aid,
                        "dedupe_key": uid,
                        "name": name,
                        "email": email,
                        "access_token": access,
                        "refresh_token": refresh,
                        "token_type": str(rec.get("tokenType") or rec.get("token_type") or "Bearer"),
                        "uid": uid,
                        "user_id": str(identity.get("userID") or identity.get("user_id") or ""),
                        "region": region,
                        "host": CN_HOST if region == "cn" else INTL_HOST,
                        "expires_at": exp,
                        "refresh_expires_at": 0,
                        "source": "local",
                        "source_file": path,
                        "storage_key": str(key),
                        "generation": generation,
                        "login_epoch": login_epoch,
                        "source_mtime": float(st.st_mtime),
                        "client_current": is_current,
                        "state_generation": int(state.get("generation") or 0) if is_current else 0,
                        "auth_raw": rec,
                        "auth_file": path,
                    }
                    if acc["uid"] not in [x["uid"] for x in items]:
                        items.append(acc)
            _LOCAL_CACHE[path] = (stamp, items)
        for a in items:
            if a["uid"] not in seen:
                seen.add(a["uid"])
                out.append(a)
    return out


def current_local_account(force: bool = False) -> dict | None:
    """本机 MiniMax Code 客户端当前使用的账号（最多返回一个）。

    `auth.json` 的 records 可能保留历史登录记录；按文件修改时间、`generation`、
    token 到期时间取最新的一条，避免界面出现多个「当前使用」徽章。
    """
    rows = [a for a in read_local_accounts(force=force) if str(a.get("source") or "") == "local"]
    if not rows:
        return None

    def _rank(a: dict) -> tuple:
        try:
            gen = int(a.get("generation") or 0)
        except (TypeError, ValueError):
            gen = 0
        try:
            exp = int(a.get("expires_at") or 0)
        except (TypeError, ValueError):
            exp = 0
        mt = float(a.get("source_mtime") or 0)
        try:
            mt = max(mt, os.path.getmtime(a.get("source_file") or ""))
        except OSError:
            pass
        return (1 if a.get("client_current") else 0,
                int(a.get("state_generation") or 0), mt, gen, exp)

    best = max(rows, key=_rank)
    return dict(best)


def _imported(strict: bool = False) -> list[dict]:
    """通过 JSON 导入保存的账号（来自本工具自己的库）。"""
    try:
        from . import store
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, PLATFORM)
            recency = store.account_recency(conn)
        finally:
            conn.close()
    except Exception:
        if strict:
            raise
        return []
    out = []
    for r in rows:
        token = str(r.get("access_token") or "")
        refresh = str(r.get("refresh_token") or "")
        if not token and not refresh:
            continue
        extra = r.get("extra") or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra or "{}")
            except ValueError:
                extra = {}
        region = str(extra.get("region") or "cn").lower()
        host = CN_HOST if region in ("", "cn", "china", "mainland") else INTL_HOST
        item = {
            "id": str(r.get("account_id") or r.get("uid") or r.get("dedupe_key") or ""),
            "account_id": str(r.get("account_id") or ""),
            "dedupe_key": str(r.get("dedupe_key") or ""),
            "name": str(r.get("name") or r.get("email") or r.get("uid") or r.get("account_id") or "账号"),
            "email": str(r.get("email") or ""),
            "access_token": token,
            "refresh_token": refresh,
            "token_type": str(r.get("token_type") or "Bearer"),
            "uid": str(r.get("uid") or ""),
            "region": region,
            "host": host,
            "expires_at": int(r.get("expires_at") or 0),
            "refresh_expires_at": int(r.get("refresh_expires_at") or 0),
            "source": str(extra.get("source") or "imported"),
        }
        for key in (
            "plan_type", "quota_raw", "auth_raw", "profile_raw", "status", "status_reason",
            "quota_query_last_error", "quota_query_last_error_at", "usage_updated_at",
            "last_checkin_time", "checkin_streak", "checkin_rewards",
            "checkin_dates", "streak_bonus_days", "streak_bonus_credit", "last_used",
            "last_switched_at", "auth_file", "tags", "device_id",
        ):
            if extra.get(key) is not None:
                item[key] = extra[key]
        rec = recency.get(f"{PLATFORM}::{item['account_id']}") or {}
        item["last_used"] = max(int(item.get("last_used") or 0),
                                int(rec.get("last_used") or 0))
        item["last_switched_at"] = max(int(item.get("last_switched_at") or 0),
                                       int(rec.get("last_switched_at") or 0))
        out.append(item)
    return out


def _acct_score(a: dict, now: float):
    exp = int(a.get("expires_at") or 0)
    return (1 if (not exp or exp > now) else 0, 1 if a.get("access_token") else 0, exp)


def _norm_uid(value) -> str:
    return str(value or "").strip().lower()


def _norm_email(value) -> str:
    raw = str(value or "").strip().lower()
    return raw if "@" in raw else ""


def _account_identity_key(a: dict) -> str:
    uid = _norm_uid(a.get("uid"))
    if uid:
        return "uid:" + uid
    email = _norm_email(a.get("email"))
    if email:
        return "email:" + email
    raw = str(a.get("dedupe_key") or a.get("id") or "").strip()
    return "id:" + raw if raw else ""


def _merge_accounts(local: list[dict], imported: list[dict], now: float) -> list[dict]:
    """按 UID 去重；同一账号保留登录态更有效的一条，并沿用本地已有账号 ID。"""
    merged: dict[str, dict] = {}
    for a in local + imported:
        key = _account_identity_key(a)
        if not key or not (a.get("access_token") or a.get("refresh_token")):
            continue
        cur = merged.get(key)
        if cur is None:
            merged[key] = a
            continue
        if _acct_score(a, now) > _acct_score(cur, now):
            b = dict(a)
            if a.get("source") == "json":
                b["id"] = cur.get("id") or a.get("id")
            merged[key] = b
    return list(merged.values())


def _persist_account_meta(acc: dict | str, patch: dict, *, clear: bool = True) -> bool:
    """把 MiniMax 账号快照/状态写入 imported_accounts.extra，保留其它元数据。"""
    if not isinstance(patch, dict) or not patch:
        return False
    account = acc if isinstance(acc, dict) else {}
    account_id = str(account.get("account_id") or account.get("id") or acc or "")
    dedupe_key = str(account.get("dedupe_key") or account.get("uid") or "")
    if not account_id and not dedupe_key:
        return False
    try:
        from . import store
        conn = store.connect()
        try:
            ok = store.update_imported_extra(
                conn, PLATFORM, patch,
                dedupe_key=dedupe_key or None,
                account_id=account_id or None,
            )
        finally:
            conn.close()
    except Exception:
        return False
    if ok and clear:
        clear_cache()
    return bool(ok)


def touch_last_used(account: dict | str, *, switched: bool = False) -> bool:
    now = int(time.time())
    account_obj = account if isinstance(account, dict) else {}
    account_id = str(account_obj.get("account_id") or account_obj.get("id") or account or "")
    patch = {"last_used": now}
    if switched:
        patch["last_switched_at"] = now
    ok = _persist_account_meta(account_obj, patch)
    try:
        from . import store
        conn = store.connect()
        try:
            store.touch_account_recency(
                conn, PLATFORM, account_id, used=True, switched=switched, ts=now)
        finally:
            conn.close()
    except Exception:
        pass
    return ok


def _account_extra(acc: dict) -> dict:
    extra = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
    out = dict(extra)
    for key in (
        "plan_type", "quota_raw", "auth_raw", "profile_raw", "status", "status_reason",
        "quota_query_last_error", "quota_query_last_error_at", "usage_updated_at",
        "last_checkin_time", "checkin_streak", "checkin_rewards",
        "checkin_dates", "streak_bonus_days", "streak_bonus_credit", "last_used",
        "last_switched_at", "auth_file",
    ):
        if acc.get(key) is not None and key not in out:
            out[key] = acc[key]
    return out


def update_checkin_info(acc: dict, info: dict) -> bool:
    patch = {k: info[k] for k in (
        "last_checkin_time", "checkin_streak", "checkin_rewards",
        "checkin_dates", "streak_bonus_days", "streak_bonus_credit",
    ) if isinstance(info, dict) and info.get(k) is not None}
    patch["last_used"] = int(time.time())
    return _persist_account_meta(acc, patch)


def find_account(account_id: str, force: bool = True) -> dict | None:
    for acc in read_accounts(force=force):
        if acc["id"] == account_id:
            return acc
    return None


def _ensure_token(acc: dict, force: bool = False) -> dict:
    """在 token 过期前用保存的 refresh_token 自动续期；无法续期时给出明确的授权提示。"""
    now = time.time()
    exp = int(acc.get("expires_at") or 0)
    has_token = bool(acc.get("access_token"))
    fresh = has_token and (not exp or exp > now + 60)
    if fresh and not force:
        return {"ok": True, "refreshed": False}
    rt = str(acc.get("refresh_token") or "")
    # 没有 refresh_token 时也先尝试 refresh_account：它会采纳官方客户端刚轮换的
    # 同账号凭据（本地或绑定实例），采纳失败才返回明确的授权提示。
    if rt or force or not fresh:
        res = mm_oauth.refresh_account(acc)
        if res.get("ok"):
            if res.get("refreshed"):
                try:
                    touch_last_used(acc)
                except Exception:
                    pass
            return res
        still_valid = bool(acc.get("access_token")) and (not exp or exp > now)
        if still_valid and not force:
            # 离过期还有一点时间但网络/服务刷新失败时，先把旧 token 用完。
            return {"ok": True, "refreshed": False, "warning": res.get("error")}
        is_auth = bool(res.get("auth"))
        return {"ok": False, "auth": is_auth, "refreshed": False,
                "error": res.get("error") or ("登录已过期，请点击重新授权" if is_auth else "刷新 MiniMax 登录态失败，请稍后重试")}
    if exp and exp <= now:
        return {"ok": False, "auth": True, "refreshed": False, "error": "登录已过期，请点击重新授权"}
    return {"ok": True, "refreshed": False}


def _send_req(acc: dict, method: str, path: str, body: dict | None = None,
              timeout: int = _DEFAULT_TIMEOUT,
              *, origin: str | None = None, extra_headers: dict | None = None):
    host = origin or acc.get("host") or CN_HOST
    url = path if str(path).startswith(("http://", "https://")) else f"{host}{path}"
    headers = {
        "Authorization": f"Bearer {acc['access_token']}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": host,
        "Referer": f"{host}/",
        "User-Agent": _UA,
    }
    if isinstance(extra_headers, dict):
        headers.update({str(k): str(v) for k, v in extra_headers.items()})
    data = json.dumps(body or {}).encode("utf-8") if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            raw = r.read().decode("utf-8", errors="replace") or "{}"
            try:
                data = json.loads(raw)
            except ValueError:
                data = {"message": raw[:200]}
            return r.status, data if isinstance(data, dict) else {"data": data}
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", errors="replace") or "{}"
            payload = json.loads(raw)
        except Exception:
            payload = {}
        return e.code, payload if isinstance(payload, dict) else {}
    except Exception as exc:
        return 0, {"message": f"网络请求失败：{exc}"}


def _signed_req(acc: dict, method: str, path: str,
                extra_query: list[tuple[str, str]] | None = None,
                body: dict | None = None, timeout: int = _DEFAULT_TIMEOUT):
    """MiniMax 桌面客户端签名请求；POST 仅在 404 时换 origin，避免重复领取。"""
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        msg = ens.get("error") or ("登录已过期，请点击重新授权" if ens.get("auth") else "刷新 MiniMax 登录态失败，请稍后重试")
        code = 401 if ens.get("auth") else 0
        return code, {"message": msg, "base_resp": {"status_code": code, "status_msg": msg}}
    regions = AGENT_ORIGINS.get(_region_key(acc.get("region")), AGENT_ORIGINS["cn"])
    tried_refresh = bool(ens.get("refreshed"))
    last_code, last_payload = 0, {}
    for attempt in range(2):
        for origin in regions:
            signed = _signed_params(
                path, extra_query,
                str(acc.get("account_id") or acc.get("id") or ""),
                str(acc.get("uid") or ""),
                method.upper() == "POST",
            )
            headers = {
                "x-timestamp": str(signed["timestamp"]),
                "x-signature": signed["signature"],
                "yy": signed["yy"],
            }
            code, payload = _send_req(
                acc, method.upper(), signed["path_with_query"],
                body=({} if method.upper() == "POST" else body),
                timeout=timeout, origin=origin, extra_headers=headers,
            )
            last_code, last_payload = code, payload
            if code == 401 and not tried_refresh:
                ens2 = _ensure_token(acc, force=True)
                if ens2.get("ok") and ens2.get("refreshed"):
                    tried_refresh = True
                    break
            if code == 200:
                return code, payload
            retry_origin = (code == 404 or
                            (method.upper() == "GET" and (code == 0 or 500 <= code < 600)))
            if not retry_origin:
                return code, payload
        else:
            continue
        continue
    return last_code, last_payload


def _req(acc: dict, method: str, path: str, body: dict | None = None,
         timeout: int = _DEFAULT_TIMEOUT):
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        msg = ens.get("error") or ("登录已过期，请点击重新授权" if ens.get("auth") else "刷新 MiniMax 登录态失败，请稍后重试")
        code = 401 if ens.get("auth") else 0
        return code, {"message": msg, "base_resp": {"status_code": code, "status_msg": msg}}
    code, payload = _send_req(acc, method, path, body=body, timeout=timeout)
    if code == 401 and not ens.get("refreshed"):
        ens2 = _ensure_token(acc, force=True)
        if ens2.get("ok") and ens2.get("refreshed"):
            code, payload = _send_req(acc, method, path, body=body, timeout=timeout)
    return code, payload


def _base_msg(body: dict) -> str:
    body = body if isinstance(body, dict) else {}
    br = body.get("base_resp") if isinstance(body.get("base_resp"), dict) else {}
    status_info = body.get("statusInfo") if isinstance(body.get("statusInfo"), dict) else {}
    error = body.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code")
    return str(
        br.get("status_msg")
        or status_info.get("message")
        or status_info.get("status_msg")
        or error
        or body.get("error_description")
        or body.get("message")
        or body.get("msg")
        or ""
    )


def _base_ok(body: dict) -> bool:
    if not isinstance(body, dict):
        return True
    br = body.get("base_resp")
    if isinstance(br, dict) and br.get("status_code") not in (0, "0", None):
        return False
    status_info = body.get("statusInfo")
    if isinstance(status_info, dict) and status_info.get("code") not in (0, "0", None):
        return False
    error = body.get("error")
    if isinstance(error, str) and error.strip():
        return False
    if isinstance(error, dict) and (error.get("message") or error.get("code")):
        return False
    return True


def _is_auth_message(message: str, code: int | None = None) -> bool:
    if code in (401, 403):
        return True
    s = str(message or "").lower()
    if any(k in s for k in (
        "unauthorized", "forbidden", "login expired", "token expired",
        "invalid token", "access token", "登录已过期", "登录已失效", "未登录", "鉴权失败", "未授权",
    )):
        return True
    # 独立状态码 401/403 才算鉴权失败，避免把普通数字误判。
    return bool(re.search(r"(?<!\d)(?:401|403)(?!\d)", s))


def _int_value(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _checkin_extra_fields(data) -> dict:
    """提取上游可选返回的签到扩展字段（缺省不写，保持已有值）。"""
    if not isinstance(data, dict):
        return {}
    out: dict = {}
    for key, aliases in (
        ("checkin_dates", ("checkin_dates", "checkinDates")),
        ("streak_bonus_days", ("streak_bonus_days", "streakBonusDays")),
        ("streak_bonus_credit", ("streak_bonus_credit", "streakBonusCredit")),
    ):
        value = next((data.get(alias) for alias in aliases
                      if data.get(alias) is not None), None)
        if value is None:
            continue
        if key == "checkin_dates":
            if isinstance(value, (list, tuple)):
                dates = [str(item).strip() for item in value
                         if isinstance(item, str) and item.strip()]
                if dates:
                    out[key] = dates
            continue
        number = _int_value(value, -1)
        if number >= 0:
            out[key] = number
    return out


def _compute_checkin_streak(days: list) -> int:
    usable = [d for d in days if isinstance(d, dict)]
    usable.sort(key=lambda d: _int_value(d.get("day_no"), 0))
    today_index = next(
        (i for i, d in enumerate(usable) if d.get("is_today") is True), None)
    if today_index is None:
        return 0
    today_status = _int_value(usable[today_index].get("status"), 0)
    index = today_index if today_status == 3 else (today_index - 1 if today_status == 2 else -1)
    streak = 0
    while index >= 0 and _int_value(usable[index].get("status"), 0) == 3:
        streak += 1
        index -= 1
    return streak


def _parse_checkin_status(body: dict) -> dict:
    if not _base_ok(body):
        raise ValueError(_base_msg(body) or "上游返回签到错误")
    data = body.get("data") if isinstance(body, dict) else None
    days = data.get("days") if isinstance(data, dict) else None
    if not isinstance(days, list):
        raise ValueError("MiniMax 签到响应缺少 days")
    today = next((d for d in days if isinstance(d, dict) and d.get("is_today") is True), None)
    if today is None:
        return {
            "today_checked_in": False, "active": False, "points": 0,
            "bonus_points": 0, "streak_days": 0, "day_index": None,
            "message": "上游没有返回今天的签到信息", "today_status": None,
        }
    status = _int_value(today.get("status"), -1)
    if status not in (1, 2, 3, 4):
        raise ValueError("MiniMax 返回了未知签到状态")
    raw_points = today.get("points")
    points = _int_value(raw_points, -1) if raw_points is not None else -1
    if points < 0:
        raise ValueError("MiniMax 签到响应缺少有效积分")
    bonus = max(0, _int_value(today.get("bonus_points"), 0))
    total_points = points + bonus
    if status == 2:
        message = f"可签到 +{total_points} 积分"
    elif status == 3:
        message = "今日已签到"
    elif status == 4:
        message = "今日签到不可用"
    elif status == 1:
        message = "今日暂不可签"
    else:
        message = "签到状态未知"
    meta = _checkin_extra_fields(data)
    return {
        "today_checked_in": status == 3,
        "active": status in (2, 3),
        "points": total_points,
        "bonus_points": bonus,
        "streak_days": _compute_checkin_streak(days),
        "day_index": today.get("day_no"),
        "message": message,
        "today_status": status,
        "today_claimable": status == 2,
        **meta,
    }


def status_for(acc: dict) -> dict:
    """查询签到状态并对齐 Cockpit：完整解析 1/2/3/4、奖励及连续签到天数。"""
    code, body = _signed_req(
        acc, "GET", "/minimax-cloud/api/v1/signin/status",
        extra_query=[("timezone_id", _iana_timezone())],
    )
    if code != 200 or not _base_ok(body):
        auth = _is_auth_message(_base_msg(body), code)
        msg = ("登录已过期，请点击重新授权" if auth else
               f"查询签到状态失败（{code} {_base_msg(body) or '无响应'}）")
        return {"ok": False, "auth": auth, "code": code, "message": msg}
    try:
        parsed = _parse_checkin_status(body)
    except ValueError as exc:
        return {"ok": False, "auth": False, "code": code, "message": str(exc)}
    return {
        "ok": True,
        **parsed,
        "today_credit": parsed.get("points"),
        "day_no": parsed.get("day_index"),
        "streak_days": parsed.get("streak_days") or 0,
    }


def checkin_account(platform: str, acc: dict) -> dict:
    """对单个账号执行每日签到；已领取时返回 already_checked，不重复领取。"""
    account_id = str(acc.get("id") or acc.get("account_id") or "")
    with _checkin_lock(account_id):
        st = status_for(acc)
        if not st.get("ok"):
            auth = bool(st.get("auth")) or _is_auth_message(st.get("message"), st.get("code"))
            return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                    "code": st.get("code"), "message": st.get("message") or "查询签到状态失败"}
        if st.get("today_checked_in"):
            meta = {key: st[key] for key in (
                "checkin_dates", "streak_bonus_days", "streak_bonus_credit")
                if st.get(key) is not None}
            update_checkin_info(acc, {
                "last_checkin_time": int(time.time()),
                "checkin_streak": int(st.get("streak_days") or 0),
                "checkin_rewards": {"credit": st.get("today_credit")},
                **meta,
            })
            touch_last_used(acc)
            return {"ok": True, "status": "already_checked", "active": True,
                    "today_checked_in": True, "credit": st.get("today_credit"),
                    "streak_days": int(st.get("streak_days") or 0),
                    "message": "今日已签到", "terminal": False, **meta}
        if st.get("active") is False:
            return {"ok": True, "status": "inactive", "active": False,
                    "message": st.get("message") or "该账号当前不可签到", "terminal": False}
        code, body = _signed_req(
            acc, "POST", "/minimax-cloud/api/v1/signin/claim",
            extra_query=[("timezone_id", _iana_timezone())],
        )
        data = body.get("data") if isinstance(body, dict) else None
        if code == 200 and _base_ok(body) and isinstance(data, dict):
            claim_result = _int_value(data.get("claim_result"), 0)
            if claim_result not in (1, 2):
                msg = _base_msg(body) or "MiniMax 未返回有效领取结果"
                return {"ok": False, "status": "failed", "code": code,
                        "message": msg, "terminal": True}
            raw_points = data.get("points")
            points = _int_value(raw_points, -1) if raw_points is not None else -1
            if points < 0:
                return {"ok": False, "status": "failed", "code": code,
                        "message": "MiniMax 未返回有效签到积分", "terminal": True}
            panel = data.get("panel") if isinstance(data.get("panel"), dict) else {}
            days = panel.get("days") if isinstance(panel.get("days"), list) else []
            if not days:
                return {"ok": False, "status": "failed", "code": code,
                        "message": "MiniMax 未返回签到面板", "terminal": True}
            streak = _compute_checkin_streak(days)
            bonus = max(0, _int_value(data.get("bonus_points"), 0))
            credit = points + bonus
            already = claim_result == 2
            msg = "今日已签到" if already else f"签到成功 +{credit} 积分"
            reward = {"credit": credit}
            meta = _checkin_extra_fields(data)
            update_checkin_info(acc, {
                "last_checkin_time": int(time.time()),
                "checkin_streak": streak,
                "checkin_rewards": reward,
                **meta,
            })
            touch_last_used(acc)
            refreshed = quota(acc)
            warning = ""
            if (refreshed.get("quota") or {}).get("status") in ("error", "invalid"):
                warning = f"签到已完成，积分刷新失败：{(refreshed.get('quota') or {}).get('error') or '未知错误'}"
            return {"ok": True,
                    "status": "already_checked" if already else "success",
                    "active": True, "today_checked_in": True, "credit": credit,
                    "bonus_points": bonus,
                    "streak_days": streak, "message": msg, "warning": warning,
                    "terminal": False, **meta}
        msg = _base_msg(body) or "签到失败"
        if "已签" in msg or "已完成" in msg:
            meta = {key: st[key] for key in (
                "checkin_dates", "streak_bonus_days", "streak_bonus_credit")
                if st.get(key) is not None}
            update_checkin_info(acc, {
                "last_checkin_time": int(time.time()),
                "checkin_streak": int(st.get("streak_days") or 0),
                "checkin_rewards": {"credit": st.get("today_credit")},
                **meta,
            })
            touch_last_used(acc)
            refreshed = quota(acc)
            warning = ""
            if (refreshed.get("quota") or {}).get("status") in ("error", "invalid"):
                warning = f"签到已完成，积分刷新失败：{(refreshed.get('quota') or {}).get('error') or '未知错误'}"
            return {"ok": True, "status": "already_checked", "active": True,
                    "today_checked_in": True, "credit": st.get("today_credit"),
                    "streak_days": int(st.get("streak_days") or 0),
                    "message": msg, "terminal": False, "warning": warning, **meta}
        auth = _is_auth_message(msg, code)
        full_msg = "登录已过期，请点击重新授权" if auth else f"签到失败（{code}）：{msg}"
        return {"ok": False, "status": "invalid" if auth else "failed", "auth": auth,
                "code": code, "message": full_msg, "terminal": bool(auth)}


def checkin_one(platform: str, account_id: str) -> dict:
    acc = find_account(account_id, force=True)
    if not acc:
        return {"ok": False, "status": "invalid", "auth": True, "message": "未找到该账号的登录凭据，请点击重新授权"}
    res = checkin_account(platform, acc)
    res["account_id"] = account_id
    res["name"] = acc["name"]
    return res


def checkin_platform(platform: str) -> dict:
    """该平台全部账号一键签到（并发执行，返回汇总）。"""
    accounts = read_accounts(force=True)
    if not accounts:
        return {"ok": True, "total": 0, "success": 0, "already": 0, "failed": 0, "items": []}
    with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as ex:
        results = list(ex.map(lambda a: {**checkin_account(platform, a), "account_id": a["id"], "name": a["name"]}, accounts))
    return {
        "ok": True,
        "total": len(results),
        "success": sum(1 for r in results if r.get("ok") and r.get("status") == "success"),
        "already": sum(1 for r in results if r.get("ok") and r.get("status") == "already_checked"),
        "inactive": sum(1 for r in results if r.get("status") == "inactive"),
        "failed": sum(1 for r in results if not r.get("ok") and r.get("status") != "inactive"),
        "items": results,
    }


def refresh_status(platform: str) -> dict:
    """刷新每个账号的实时签到状态（只读，不领取）。"""
    accounts = read_accounts(force=True)
    if not accounts:
        return {"ok": True, "items": {}}
    with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as ex:
        states = dict(zip([a["id"] for a in accounts], ex.map(lambda a: status_for(a), accounts)))
    return {"ok": True, "items": states, "today": date.today().isoformat()}


def persist_status(conn, items: dict, today: str | None = None) -> None:
    """把签到状态和明确的登录失效状态写入本工具库；网络错误不误标失效。"""
    from . import ro_common
    ro_common.write_status(conn, PLATFORM, items, today,
                           already_msg="今日已签到",
                           auth_default_msg="登录已过期，请点击重新授权",
                           auth_check=lambda st: _is_auth_message(st.get("message"), st.get("code")))

def _ms_to_date(ms) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ms) / 1000))
    except Exception:
        return ""


def _normalize_minimax_tier(tier: str) -> str:
    raw = str(tier or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    for known in ("Go", "Explore", "Build", "Scale", "Plus", "Max", "Ultra"):
        if low == known.lower():
            return known
    return raw


def _unwrap_data(body: dict, *required_keys: str) -> dict:
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    if isinstance(data, dict) and not any(k in body for k in required_keys):
        return data
    return body


def _api_error(code: int, body: dict, endpoint: str) -> str:
    body = body if isinstance(body, dict) else {}
    if code != 200:
        return f"{endpoint} 失败（HTTP {code}：{_base_msg(body) or '无响应'}）"
    if not _base_ok(body):
        status_info = body.get("statusInfo")
        br = body.get("base_resp")
        if isinstance(status_info, dict) and status_info.get("code") not in (0, "0", None):
            return (f"{endpoint} 失败（statusInfo {status_info.get('code')}："
                    f"{_base_msg(body) or '未知错误'}）")
        if isinstance(br, dict) and br.get("status_code") not in (0, "0", None):
            return (f"{endpoint} 失败（base_resp {br.get('status_code')}："
                    f"{_base_msg(body) or '未知错误'}）")
        return f"{endpoint} 失败（{_base_msg(body) or '未知错误'}）"
    return ""


def _merge_snapshot(prev, snapshot) -> dict:
    """合并部分失败的额度快照：本次失败的子查询沿用上一次成功结果，避免清空旧缓存。"""
    snap = dict(snapshot) if isinstance(snapshot, dict) else {}
    errors = snap.get("errors") if isinstance(snap.get("errors"), dict) else {}
    prev = prev if isinstance(prev, dict) else {}
    for err_key, field in (("workspace", "workspace"), ("membership", "membership"),
                           ("credits", "userResource")):
        if errors.get(err_key) and not snap.get(field):
            old = prev.get(field)
            if old:
                snap[field] = old
    return snap


def _credit_details(body: dict) -> list:
    if not isinstance(body, dict):
        return []
    details = body.get("details")
    if isinstance(details, list):
        return details
    data = body.get("data")
    if isinstance(data, dict) and isinstance(data.get("details"), list):
        return data["details"]
    return []


def _credit_number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        raw = str(value).replace(",", "").strip() if isinstance(value, str) else value
        num = float(raw)
        return num if num == num and num not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _usable_credit_detail(item) -> bool:
    if not isinstance(item, dict):
        return False
    try:
        credit_type = int(item.get("credit_type"))
    except (TypeError, ValueError):
        return False
    if credit_type not in (1, 2):
        return False
    if item.get("remaining_amount") is None and item.get("consumed_amount") is None:
        return False
    return all(_credit_number(item.get(k)) is not None for k in (
        "granted_amount", "consumed_amount", "remaining_amount"))


def _plan_from_membership(membership: dict) -> str:
    membership = membership if isinstance(membership, dict) else {}
    tier = _normalize_minimax_tier(str(membership.get("token_plan_tier") or ""))
    plan_name = str(membership.get("plan_name") or "").strip()
    sub_type = str(membership.get("subscription_type") or "").strip().lower()
    has_tp = bool(membership.get("has_token_plan")) or bool(membership.get("hasTokenPlan"))
    if tier or plan_name:
        return tier or plan_name
    if (sub_type and sub_type != "none") or has_tp:
        return "会员"
    return "免费版"


def fetch_credit_details_page(acc: dict, *, page: int = 1, page_size: int = 20,
                              include_expired: bool = True, timeout: int = 20) -> tuple[int, dict]:
    query = urllib.parse.urlencode({
        "timezone_id": _iana_timezone(),
        "page_number": max(1, int(page)),
        "page_size": max(1, min(100, int(page_size))),
        "include_expired": "true" if include_expired else "false",
    })
    return _req(acc, "GET", f"/minimax-cloud/api/v1/credit/details?{query}", timeout=timeout)


def _fetch_usage_snapshot_raw(acc: dict, timeout: int = 15) -> dict:
    code, extra = _req(
        acc, "POST", "/matrix/api/v1/user/get_user_extra_info", body={}, timeout=timeout)
    extra_error = _api_error(code, extra, "查询 MiniMax 工作区")
    extra_root = _unwrap_data(extra, "workspaces")
    workspaces = extra_root.get("workspaces") if isinstance(extra_root.get("workspaces"), list) else []
    personal = next((ws for ws in workspaces
                     if isinstance(ws, dict) and ws.get("workspace_type") == 0), None)
    membership_body = {}
    membership_error = ""
    if not extra_error:
        body = {"workspace_id": personal.get("workspace_id")} if personal and personal.get("workspace_id") is not None else {}
        code2, membership = _req(
            acc, "POST", "/matrix/api/v1/commerce/get_membership_info",
            body=body, timeout=timeout)
        membership_error = _api_error(code2, membership, "查询 MiniMax 套餐与积分")
        membership_body = _unwrap_data(
            membership, "subscription_type", "op_credit_summary", "opcredit_balance")
        if membership_error:
            membership_body = {}
        elif not isinstance(membership_body, dict) or not any(
                k in membership_body for k in ("subscription_type", "op_credit_summary", "opcredit_balance")):
            membership_error = "MiniMax 套餐响应缺少套餐或积分字段"
            membership_body = {}
    code3, details = fetch_credit_details_page(
        acc, page=1, page_size=100, include_expired=True, timeout=timeout)
    details_error = _api_error(code3, details, "查询 credit/details")
    if details_error and (extra_error or membership_error):
        raise RuntimeError(details_error if not extra_error else extra_error)
    if extra_error:
        extra_root = {}
        personal = None
    return {
        "userResource": details if not details_error else {},
        "membership": membership_body,
        "workspace": personal,
        "errors": {
            "workspace": extra_error,
            "membership": membership_error,
            "credits": details_error,
        },
    }


def _persist_imported_profile(acc: dict, profile: dict) -> bool:
    if not isinstance(profile, dict) or not profile:
        return False
    try:
        from . import store
        conn = store.connect()
        try:
            ok = store.update_imported_profile(
                conn, PLATFORM, profile,
                dedupe_key=str(acc.get("dedupe_key") or acc.get("uid") or "") or None,
                account_id=str(acc.get("account_id") or acc.get("id") or "") or None,
            )
        finally:
            conn.close()
    except Exception:
        return False
    if ok:
        clear_cache()
    return bool(ok)


def fetch_usage_snapshot(acc: dict, timeout: int = 15) -> dict:
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        raise RuntimeError(ens.get("error") or "MiniMax 登录凭据刷新失败")
    return _fetch_usage_snapshot_raw(acc, timeout=timeout)


def _plan_snapshot_components(snapshot: dict, timeout: int = 20) -> dict:
    now_ms = time.time() * 1000
    membership = snapshot.get("membership") if isinstance(snapshot.get("membership"), dict) else {}
    workspace = snapshot.get("workspace") if isinstance(snapshot.get("workspace"), dict) else {}
    details_body = snapshot.get("userResource") if isinstance(snapshot.get("userResource"), dict) else {}
    details = _credit_details(details_body)
    pkgs = []
    sum_purchased = 0.0
    sum_gifted = 0.0
    remaining_total = 0.0
    total_live = 0.0
    expiring_total = 0.0
    expiring_packages = []
    for item in details:
        if not _usable_credit_detail(item):
            continue
        ctype = int(item.get("credit_type") or 0)
        remain = max(0.0, _credit_number(item.get("remaining_amount")) or 0.0)
        granted = max(0.0, _credit_number(item.get("granted_amount")) or 0.0)
        consumed = max(0.0, _credit_number(item.get("consumed_amount")) or 0.0)
        exp_ms = _int_value(item.get("expire_at_ms"), 0)
        expired = bool(exp_ms and exp_ms <= now_ms)
        if expired:
            continue
        remaining_total += remain
        total_live += granted
        if ctype == 1:
            sum_purchased += remain
            name = "加量包"
            group = "extra"
        else:
            sum_gifted += remain
            name = "活动赠送包"
            group = "activity"
        soon = bool(exp_ms and 0 < exp_ms - now_ms <= 24 * 3600 * 1000 and remain > 0)
        pkg = {
            "group": group,
            "name": name,
            "remaining": round(remain, 2),
            "total": round(granted, 2),
            "consumed": round(consumed, 2),
            "expiresAtMs": exp_ms or None,
            "expiringSoon": soon,
            "expired": False,
        }
        pkgs.append(pkg)
        if soon:
            expiring_total += remain
            expiring_packages.append(pkg)
    summary = membership.get("op_credit_summary") if isinstance(membership.get("op_credit_summary"), dict) else {}
    summary_total = _credit_number(summary.get("total_remaining_amount"))
    if summary_total is None:
        summary_total = _credit_number(membership.get("opcredit_balance"))
    if summary_total is None:
        summary_total = _credit_number(workspace.get("opcredit_balance"))
    purchased = _credit_number(summary.get("purchased_remaining_amount"))
    if purchased is None:
        purchased = _credit_number(summary.get("purchased_credit"))
    gifted = _credit_number(summary.get("free_remaining_amount"))
    if gifted is None:
        gifted = _credit_number(summary.get("free_credit"))
    if summary_total is None:
        summary_total = remaining_total
    if purchased is None:
        purchased = sum_purchased
    if gifted is None:
        gifted = sum_gifted
    pkgs.sort(key=lambda p: p.get("expiresAtMs") or 9_999_999_999_999)
    live_with_rem = [p for p in pkgs if (p.get("remaining") or 0) > 0]
    exp_candidates = [p["expiresAtMs"] for p in (live_with_rem or pkgs) if p.get("expiresAtMs")]
    next_exp = min(exp_candidates, default=None)
    plan = _plan_from_membership(membership) if membership else ""
    unsubscribed = str(membership.get("subscription_type") or "").strip().lower() == "none"
    data = {
        "remainingCredits": round(float(summary_total or 0), 2),
        "purchasedCredits": round(float(purchased or 0), 2),
        "giftedCredits": round(float(gifted or 0), 2),
        "totalCredits": round(total_live, 2) if total_live > 0 else None,
        "packages": pkgs,
        "nextExpiryAtMs": next_exp,
        "expiring_soon": round(expiring_total, 2),
        "expiring_packages": expiring_packages,
        "plan": plan,
        "unsubscribed": unsubscribed,
        "membership": membership,
        "workspace": workspace,
    }
    return data


def _persist_quota_result(acc: dict, snapshot: dict, data: dict, status: str,
                          error: str = "") -> None:
    now = int(time.time())
    patch = {
        "status": status,
        "status_reason": error[:300] if error else "",
    }
    if not error and isinstance(snapshot, dict) and snapshot:
        patch["usage_updated_at"] = now
    if isinstance(snapshot, dict) and snapshot:
        patch["quota_raw"] = snapshot
        if data.get("plan"):
            patch["plan_type"] = data["plan"]
    elif isinstance(acc, dict) and acc.get("quota_raw"):
        patch["quota_raw"] = acc["quota_raw"]
    if isinstance(acc, dict) and not patch.get("plan_type") and acc.get("plan_type"):
        patch["plan_type"] = acc["plan_type"]
    if error:
        patch["quota_query_last_error"] = error[:300]
        patch["quota_query_last_error_at"] = now * 1000
    else:
        patch["quota_query_last_error"] = ""
        patch["quota_query_last_error_at"] = 0
    _persist_account_meta(acc, patch)


def quota(acc: dict, timeout: int = 20) -> dict:
    """查询完整额度、套餐、购买/赠送额度及全部积分包，并持久化原始快照。"""
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        auth = bool(ens.get("auth"))
        msg = ens.get("error") or ("登录已过期，请点击重新授权" if auth else "刷新 MiniMax 登录态失败，请稍后重试")
        result = {"accountId": acc.get("id"), "platform": PLATFORM, "error": msg,
                  "auth": auth, "quota": {"status": "invalid" if auth else "error",
                                           "error": msg, "updatedAt": int(time.time())}}
        _persist_quota_result(acc, {}, {}, "invalid" if auth else "quota_error", msg)
        return result
    try:
        snapshot = fetch_usage_snapshot(acc, timeout=min(timeout, 20))
        snapshot = _merge_snapshot(acc.get("quota_raw"), snapshot)
        data = _plan_snapshot_components(snapshot, timeout=timeout)
        errors = snapshot.get("errors") if isinstance(snapshot.get("errors"), dict) else {}
        error = str(errors.get("credits") or errors.get("membership") or errors.get("workspace") or "")
        status = "quota_error" if error else "normal"
        _persist_quota_result(acc, snapshot, data, status, error)
        if error and not data.get("packages") and not snapshot.get("membership"):
            raise RuntimeError(error)
        return {
            "accountId": acc.get("id"),
            "platform": PLATFORM,
            "quota": {"data": data, "status": "available",
                      "updatedAt": int(time.time())},
        }
    except Exception as exc:
        msg = str(exc) or "额度查询失败"
        auth = _is_auth_message(msg)
        msg = "登录已过期，请点击重新授权" if auth else msg
        _persist_quota_result(acc, {}, {}, "invalid" if auth else "quota_error", msg)
        return {"accountId": acc.get("id"), "platform": PLATFORM, "error": msg,
                "auth": auth,
                "quota": {"status": "invalid" if auth else "error", "error": msg,
                          "updatedAt": int(time.time())}}


def credit_packages(acc: dict, *, expired: bool = False, page: int = 1,
                    page_size: int = 20, timeout: int = _DEFAULT_TIMEOUT) -> dict:
    """分页积分包接口：按购买/赠送额度分组并转换为前端通用资源结构。"""
    ens = _ensure_token(acc)
    if not ens.get("ok"):
        return {"items": [], "hasMore": False, "error": ens.get("error") or "登录凭据刷新失败"}
    code, body = fetch_credit_details_page(
        acc, page=page, page_size=page_size, include_expired=True, timeout=timeout)
    error = _api_error(code, body, "查询积分包")
    if error:
        return {"items": [], "hasMore": False, "error": error}
    now_ms = time.time() * 1000
    items = []
    for index, detail in enumerate(_credit_details(body)):
        if not _usable_credit_detail(detail):
            continue
        exp_ms = _int_value(detail.get("expire_at_ms"), 0)
        is_expired = bool(exp_ms and exp_ms <= now_ms)
        if bool(expired) != is_expired:
            continue
        ctype = int(detail.get("credit_type") or 0)
        granted = _credit_number(detail.get("granted_amount")) or 0.0
        consumed = _credit_number(detail.get("consumed_amount")) or 0.0
        remain = _credit_number(detail.get("remaining_amount")) or 0.0
        rid = str(detail.get("credit_id") or detail.get("id") or f"{page}-{index}-{ctype}-{exp_ms}")
        items.append({
            "ResourceId": rid,
            "PackageName": "加量包" if ctype == 1 else "活动赠送包",
            "PackageCode": "extra" if ctype == 1 else "activity",
            "CapacitySizePrecise": str(granted),
            "CapacityUsedPrecise": str(consumed),
            "CapacityRemainPrecise": str(remain),
            "ExpiredTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp_ms / 1000)) if exp_ms else "",
        })
    body_data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    total_raw = next((
        value for value in (
            body.get("total_count") if isinstance(body, dict) else None,
            body.get("totalCount") if isinstance(body, dict) else None,
            body_data.get("total_count"),
            body_data.get("totalCount"),
        ) if value is not None
    ), None)
    total = _int_value(total_raw, -1) if total_raw is not None else -1
    raw_count = len(_credit_details(body))
    has_more = bool(page * page_size < total) if total >= 0 else raw_count >= page_size
    return {"items": items, "hasMore": has_more}


def refresh_account_snapshot(acc: dict, *, with_profile: bool = True,
                             timeout: int = _DEFAULT_TIMEOUT) -> dict:
    """刷新账号资料与完整额度快照；资料失败不覆盖已有的正确身份。"""
    patch: dict = {}
    errors = []
    profile_fields: dict = {}
    if with_profile:
        try:
            from . import mm_oauth
            identity = mm_oauth._identity(
                str(acc.get("access_token") or ""),
                str(acc.get("region") or "cn"),
                timeout=timeout,
            )
            uid = str(identity.get("uid") or "")
            stored_uid = str(acc.get("uid") or acc.get("dedupe_key") or "")
            if uid and stored_uid and uid != stored_uid:
                message = "MiniMax 返回的账号身份与当前账号不一致，未覆盖账号数据"
                now_ms = int(time.time() * 1000)
                preserve = {
                    "status": "quota_error",
                    "status_reason": message,
                    "quota_query_last_error": message,
                    "quota_query_last_error_at": now_ms,
                }
                if acc.get("quota_raw"):
                    preserve["quota_raw"] = acc["quota_raw"]
                if acc.get("plan_type"):
                    preserve["plan_type"] = acc["plan_type"]
                _persist_account_meta(acc, preserve)
                return {
                    "quota_raw": acc.get("quota_raw") if isinstance(acc.get("quota_raw"), dict) else {},
                    "quota": {},
                    "error": message,
                }
            if uid and not stored_uid:
                profile_fields["uid"] = uid
            if identity.get("name"):
                profile_fields["name"] = str(identity["name"])
            if identity.get("email"):
                profile_fields["email"] = str(identity["email"])
            patch["profile_raw"] = identity.get("raw") if isinstance(identity.get("raw"), dict) else {}
        except Exception as exc:
            errors.append(str(exc))
    if profile_fields:
        _persist_imported_profile(acc, profile_fields)
    snapshot: dict = {}
    data: dict = {}
    try:
        snapshot = _merge_snapshot(
            acc.get("quota_raw"), _fetch_usage_snapshot_raw(acc, timeout=timeout))
        data = _plan_snapshot_components(snapshot, timeout=timeout)
        snap_errors = snapshot.get("errors") if isinstance(snapshot.get("errors"), dict) else {}
        for value in snap_errors.values():
            if value:
                errors.append(str(value))
        patch["quota_raw"] = snapshot
        if data.get("plan"):
            patch["plan_type"] = data["plan"]
        elif acc.get("plan_type"):
            patch["plan_type"] = acc["plan_type"]
    except Exception as exc:
        errors.append(str(exc))
    error = next((x for x in errors if x), "")
    if not error and snapshot:
        patch["usage_updated_at"] = int(time.time())
    patch["status"] = "quota_error" if error else "normal"
    patch["status_reason"] = error[:300]
    patch["quota_query_last_error"] = error[:300]
    patch["quota_query_last_error_at"] = int(time.time() * 1000) if error else 0
    if not snapshot and acc.get("quota_raw"):
        patch["quota_raw"] = acc["quota_raw"]
        if acc.get("plan_type"):
            patch["plan_type"] = acc["plan_type"]
    _persist_account_meta(acc, patch)
    return {"quota_raw": snapshot, "quota": data, "error": error}


def refresh_account(account_id: str) -> dict:
    """手动刷新单个账号：临近到期或额度接口 401 时才轮换凭据，再更新资料与额度。"""
    aid = str(account_id or "").strip()
    if not aid:
        return {"ok": False, "error": "缺少账号 ID"}
    with _account_lock(aid):
        acc = find_account(aid, force=True)
        if not acc:
            return {"ok": False, "error": "账号不存在"}
        expires_at = int(acc.get("expires_at") or 0)
        needs_exchange = bool(acc.get("refresh_token")) and (
            not expires_at or expires_at <= int(time.time()) + 60)
        exchanged = False
        refresh_warnings: list[str] = []
        if needs_exchange:
            res = mm_oauth.refresh_account(acc)
            if not res.get("ok"):
                message = res.get("error") or "刷新 MiniMax 登录凭据失败"
                auth = bool(res.get("auth"))
                _persist_quota_result(acc, {}, {}, "invalid" if auth else "quota_error", message)
                return {"ok": False, "error": message, "auth": auth}
            exchanged = bool(res.get("refreshed"))
            if res.get("warning"):
                refresh_warnings.append(str(res["warning"]))
        else:
            res = {"ok": True, "refreshed": False, "warning": ""}
        refreshed = find_account(aid, force=True) or acc
        patch = refresh_account_snapshot(refreshed, with_profile=True)
        if (patch.get("error")
                and _is_auth_message(str(patch.get("error")))
                and refreshed.get("refresh_token")
                and not exchanged):
            retry = mm_oauth.refresh_account(refreshed)
            if not retry.get("ok"):
                message = retry.get("error") or "刷新 MiniMax 登录凭据失败"
                auth = bool(retry.get("auth"))
                _persist_quota_result(refreshed, {}, {}, "invalid" if auth else "quota_error", message)
                return {"ok": False, "error": message, "auth": auth}
            if not retry.get("refreshed"):
                message = (retry.get("warning") or str(patch.get("error"))
                           or "MiniMax 登录凭据已被拒绝，未能完成刷新")
                _persist_quota_result(
                    refreshed, {}, {}, "quota_error", message)
                return {"ok": False, "error": message, "auth": False}
            exchanged = bool(retry.get("refreshed"))
            if retry.get("warning"):
                refresh_warnings.append(str(retry["warning"]))
            refreshed = find_account(aid, force=True) or refreshed
            patch = refresh_account_snapshot(refreshed, with_profile=True)
        warnings = [*refresh_warnings, str(patch.get("error") or "")]
        try:
            touch_last_used(refreshed)
        except Exception:
            pass
        return {"ok": True, "account_id": aid,
                "refreshed": exchanged,
                "warning": "；".join(x for x in warnings if x)}


def refresh_all_accounts() -> dict:
    accounts = read_accounts(force=True)
    results = []
    for acc in accounts:
        res = refresh_account(str(acc.get("id") or ""))
        results.append({"account_id": acc.get("id"), **res})
    ok_count = sum(1 for item in results if item.get("ok"))
    return {
        "ok": ok_count == len(results),
        "platform": PLATFORM,
        "total": len(results),
        "refreshed": ok_count,
        "results": results,
        **({"error": f"{len(results) - ok_count} 个账号刷新失败"} if ok_count != len(results) else {}),
    }


def add_with_token(access_token: str, region: str | None = None) -> dict:
    """粘贴 access token 新增账号，并拉取用户信息与完整额度快照。"""
    token = str(access_token or "").strip()
    if not token:
        return {"ok": False, "status": "error", "error": "请粘贴 MiniMax access token"}
    reg = _region_key(region)
    try:
        from . import mm_oauth
        identity = mm_oauth._identity(token, reg)
    except Exception as exc:
        return {"ok": False, "status": "error", "error": f"校验 MiniMax token 失败：{exc}"}
    uid = mm_oauth._norm_identity(identity.get("uid"))
    email = str(identity.get("email") or "").strip()
    email_n = mm_oauth._norm_email(email)
    identity_name = str(identity.get("name") or "").strip()
    seed = uid or email_n or mm_oauth._norm_identity(identity_name)
    if not seed:
        return {"ok": False, "status": "error",
                "error": "MiniMax token 未返回可用的账号标识（UID/邮箱/昵称）"}
    account_id = f"minimax_code_{hashlib.md5(seed.encode('utf-8')).hexdigest()}"
    from . import store
    conn = store.connect()
    try:
        def _same_row(r: dict) -> bool:
            r_uid = mm_oauth._norm_identity(r.get("uid"))
            if uid and r_uid:
                return r_uid == uid
            if email_n and mm_oauth._norm_email(r.get("email")) == email_n:
                return True
            return mm_oauth._norm_identity(r.get("dedupe_key")) == seed

        existing = next((r for r in store.imported_accounts(conn, PLATFORM)
                         if _same_row(r)), None)
        if existing:
            # 本次身份只有邮箱/昵称时保留已有 UID 与展示名，避免把账号身份写空。
            uid = uid or mm_oauth._norm_identity(existing.get("uid"))
            email = email or str(existing.get("email") or "").strip()
        name = (identity_name or str((existing or {}).get("name") or "").strip()
                or email or uid or seed)
        extra = dict(existing.get("extra") or {}) if existing and isinstance(existing.get("extra"), dict) else {}
        extra.update({
            "region": reg,
            "source": "token",
            "profile_raw": identity.get("raw") if isinstance(identity.get("raw"), dict) else {},
        })
        acc_id = str((existing or {}).get("account_id") or account_id)
        item = {
            "dedupe_key": str((existing or {}).get("dedupe_key") or seed),
            "account_id": acc_id,
            "uid": uid,
            "name": name,
            "email": email,
            "access_token": token,
            "refresh_token": str((existing or {}).get("refresh_token") or ""),
            "token_type": "Bearer",
            "expires_at": _jwt_exp_seconds(token),
            "refresh_expires_at": int((existing or {}).get("refresh_expires_at") or 0),
            "extra": extra,
        }
        store.save_imported_account(conn, PLATFORM, item)
    finally:
        conn.close()
    clear_cache()
    try:
        touch_last_used({"account_id": acc_id, "dedupe_key": uid or email or name,
                         "uid": uid})
    except Exception:
        pass
    acc = find_account(acc_id, force=True) or item
    snapshot = refresh_account_snapshot(acc, with_profile=False)
    return {
        "ok": True,
        "status": "done",
        "platform": PLATFORM,
        "account_id": acc_id,
        "uid": uid,
        "name": name,
        "email": email,
        "warning": snapshot.get("error") or "",
    }


def _jwt_exp_seconds(token: str) -> int:
    try:
        import base64
        payload = str(token or "").split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        return int(data.get("exp") or 0) if isinstance(data, dict) else 0
    except Exception:
        return 0


def enrich_local_account(acc: dict, timeout: int = 10) -> dict:
    """本机导入前补全真实 UID、昵称、邮箱与初始额度；网络失败保留原记录。"""
    out = dict(acc)
    token = str(out.get("access_token") or "")
    if not token:
        return out
    region = _region_key(out.get("region"))
    try:
        from . import mm_oauth
        identity = mm_oauth._identity(token, region, timeout=timeout)
        if identity.get("uid"):
            out["uid"] = str(identity["uid"])
            out["dedupe_key"] = out["uid"]
            out["id"] = f"minimax_code_{hashlib.md5(out['uid'].encode('utf-8')).hexdigest()}"
            out["account_id"] = out["id"]
        if identity.get("name"):
            out["name"] = str(identity["name"])
        if identity.get("email"):
            out["email"] = str(identity["email"])
        extra = dict(out.get("extra") or {}) if isinstance(out.get("extra"), dict) else {}
        if isinstance(identity.get("raw"), dict):
            extra["profile_raw"] = identity["raw"]
        out["extra"] = extra
    except Exception:
        pass
    try:
        snapshot = _fetch_usage_snapshot_raw(out, timeout=timeout)
        extra = dict(out.get("extra") or {}) if isinstance(out.get("extra"), dict) else {}
        extra["quota_raw"] = snapshot
        plan = _plan_snapshot_components(snapshot).get("plan") or ""
        if plan:
            extra["plan_type"] = plan
        extra["status"] = "quota_error" if any(
            (snapshot.get("errors") or {}).values()) else "normal"
        out["extra"] = extra
    except Exception:
        pass
    return out


def accounts_with_quota(force: bool = True) -> list[dict]:
    """返回 [{id,name,plan,tags,quota}]，供汇总同步使用。"""
    out = []
    for acc in read_accounts(force=force):
        out.append({
            "id": acc["id"],
            "name": acc["name"],
            "plan": acc.get("plan_type") or None,
            "tags": list(acc.get("tags") or []),
            "quota": quota(acc),
        })
    return out

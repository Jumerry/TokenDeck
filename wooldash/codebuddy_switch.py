"""WorkBuddy Code（CodeBuddy CN / CodeBuddy 国际版）桌面端账号切换。

对齐 Cockpit 的 ``inject_codebuddy(_cn)_to_vscode`` 流程：

1. 读取客户端 ``state.vscdb`` 中 ``planning-genie.new.accessToken(cn)`` 的
   Electron safeStorage 密文，解出当前会话作为模板；
2. 构建目标账号会话（``account`` / ``auth`` / ``accounts`` 与旧版根级字段）；
3. 停止运行中的客户端，备份 ``state.vscdb`` 与共享登录文件；
4. 使用本机 safeStorage 口令（macOS 钥匙串 / Windows DPAPI + Local State）
   重新加密写入，并同步写入 ``CodeBuddyExtension`` 的共享登录文件与设备指纹 UID，
   立即刷新“当前使用”标识；
5. 写入后解密回读校验，失败恢复备份并重新拉起原客户端；成功则启动目标客户端。

只支持 macOS / Windows：Linux 下 Electron 的密钥环后端差异较大，暂不直接改写。
"""
from __future__ import annotations

import base64
import copy
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from . import (
    aesgcm, codebuddy_ext, ospaths, report, sessions, store, wb, wb_session_sync, wb_switch,
    winapi,
)
from .backup_retention import backup_base_dir

PLATFORMS = ("codebuddy_cn", "codebuddy")
_CONFIG = {
    "codebuddy_cn": {
        "app_dirs": ("CodeBuddy CN", "WorkBuddy Code CN"),
        "keychain_service": "CodeBuddy CN Safe Storage",
        "session_id": "Tencent-Cloud.genie-ide-cn",
        "secret_key": 'secret://{"extensionId":"tencent-cloud.coding-copilot","key":"planning-genie.new.accessTokencn"}',
        "fingerprint_key": "genie.auth.deviceReportFingerprint",
    },
    "codebuddy": {
        "app_dirs": ("CodeBuddy",),
        "keychain_service": "CodeBuddy Safe Storage",
        "session_id": "Tencent-Cloud.genie-ide",
        "secret_key": 'secret://{"extensionId":"tencent-cloud.coding-copilot","key":"planning-genie.new.accessToken"}',
        "fingerprint_key": "genie.auth.deviceReportFingerprint",
    },
}
_SWITCH_LOCK = threading.Lock()
_PASSWORD_CACHE: dict[str, str] = {}
# 旧版别名：重写 login/auth 时按官方客户端约定替换全部令牌与有效期字段。
_AUTH_ALIAS_KEYS = (
    "token", "access_token", "refresh_token", "token_type", "expires_at", "expires_in",
    "refreshExpiresAt", "refreshExpiresIn", "refresh_expires_at", "refresh_expires_in",
    "lastRefreshTime", "last_refresh_time",
)


class SwitchError(Exception):
    pass


def _crypto_platform() -> str:
    """当前系统标识（单独成函数便于测试覆盖 macOS safeStorage 分支）。"""
    return sys.platform


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _millis(value) -> int:
    try:
        num = int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    if num <= 0:
        return 0
    return num if num > 10 ** 11 else num * 1000


def _db_candidates(platform: str) -> list[str]:
    base = ospaths.app_support_base()
    return [os.path.join(base, name, "User", "globalStorage", "state.vscdb")
            for name in _CONFIG[platform]["app_dirs"]]


def _db_path(platform: str, user_data_dir: str | None = None) -> str:
    if user_data_dir:
        root = os.path.abspath(os.path.expanduser(str(user_data_dir)))
        candidates = [
            os.path.join(root, "User", "globalStorage", "state.vscdb"),
            os.path.join(root, "globalStorage", "state.vscdb"),
            os.path.join(root, "state.vscdb"),
        ]
        for path in candidates:
            if os.path.isfile(path):
                return path
        return candidates[0]
    candidates = _db_candidates(platform)
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]


def _shared_auth_paths(platform: str, user_data_dir: str | None = None) -> list[str]:
    """共享登录文件（CodeBuddyExtension/Data/Public/auth）；写回时保持与 state.vscdb 一致。"""
    if user_data_dir:
        return []
    names = wb.SHARED_AUTH_FILES.get(platform) or ()
    base = wb.SHARED_AUTH_DIR
    return [os.path.join(base, name) for name in names]


def _inject_extensions(platform: str, account: dict,
                       user_data_dir: str | None = None) -> dict | None:
    """CodeBuddy CN 同步写入 VS Code / JetBrains 扩展登录态（失败不阻断桌面切号）。"""
    if platform != "codebuddy_cn" or user_data_dir:
        return None
    try:
        return codebuddy_ext.inject_account(account)
    except Exception as exc:
        return {"ok": False, "written": [], "errors": [
            {"target": "extensions", "path": "", "error": str(exc)}
        ]}


def _extension_errors(res) -> list[str]:
    if not isinstance(res, dict):
        return []
    out = []
    for item in res.get("errors") or []:
        if not isinstance(item, dict):
            continue
        target = _text(item.get("target")) or "扩展"
        err = _text(item.get("error")) or "写入失败"
        out.append(f"{target} 扩展登录态写入失败：{err}")
    return out


def _mac_password(service: str) -> str:
    cached = _PASSWORD_CACHE.get(service)
    if cached:
        return cached
    if _crypto_platform() != "darwin":
        return ""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True, text=True, timeout=5,
        )
        pw = (proc.stdout or "").strip()
    except Exception as exc:
        raise SwitchError(f"读取钥匙串口令失败：{exc}") from exc
    if proc.returncode != 0 or not pw:
        raise SwitchError(
            f"未找到钥匙串口令「{service}」：请先打开 WorkBuddy Code 并登录一次后重试"
        )
    _PASSWORD_CACHE[service] = pw
    return pw


def _windows_local_state(db_path: str) -> str:
    data_root = os.path.dirname(os.path.dirname(os.path.dirname(db_path)))
    for candidate in (
        os.path.join(data_root, "Local State"),
        os.path.join(data_root, "User", "Local State"),
    ):
        if os.path.isfile(candidate):
            return candidate
    raise SwitchError("未找到 WorkBuddy Code 的 Local State，无法使用系统密钥加密登录态")


def _windows_aes_key(db_path: str) -> bytes:
    path = _windows_local_state(db_path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        raw = base64.b64decode(str((state.get("os_crypt") or {}).get("encrypted_key") or ""))
    except Exception as exc:
        raise SwitchError(f"读取 Local State 失败：{exc}") from exc
    if raw[:5] != b"DPAPI":
        raise SwitchError("Local State 中的密钥格式不受支持")
    key = winapi.dpapi_unprotect(raw[5:])
    if not key or len(key) != 32:
        raise SwitchError("DPAPI 解密 Local State 密钥失败")
    return key


def _encrypt_blob(plaintext: bytes, db_path: str, platform: str) -> bytes:
    if _crypto_platform() == "darwin":
        from . import local_crypto
        password = _mac_password(_CONFIG[platform]["keychain_service"])
        return local_crypto.electron_safe_storage_encrypt(plaintext, password)
    if os.name == "nt":
        key = _windows_aes_key(db_path)
        nonce = os.urandom(12)
        return b"v10" + nonce + aesgcm.encrypt(key, nonce, plaintext)
    raise SwitchError("当前系统暂不支持直接写入 WorkBuddy Code 客户端登录态")


def _decrypt_blob(blob: bytes, db_path: str, platform: str) -> bytes:
    if blob[:3] not in (b"v10", b"v11"):
        return blob
    if _crypto_platform() == "darwin":
        from . import local_crypto
        password = _mac_password(_CONFIG[platform]["keychain_service"])
        return local_crypto.electron_safe_storage_decrypt(blob, [password])
    if os.name == "nt" and blob[:3] == b"v10":
        key = _windows_aes_key(db_path)
        nonce, ciphertext = blob[3:15], blob[15:]
        if len(nonce) != 12:
            raise SwitchError("Windows 登录态密文长度无效")
        return aesgcm.decrypt(key, nonce, ciphertext)
    raise SwitchError("当前系统暂不支持解密 WorkBuddy Code 客户端登录态")


def _parse_stored_value(raw) -> bytes:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    text = str(raw or "").strip()
    if not text:
        return b""
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            data = obj.get("data")
            if isinstance(data, list) and obj.get("type") == "Buffer":
                try:
                    return bytes(data)
                except (TypeError, ValueError):
                    return b""
            if isinstance(obj.get("account"), dict) or isinstance(obj.get("auth"), dict):
                return text.encode("utf-8")
    try:
        decoded = base64.b64decode(text, validate=True)
        if decoded[:3] in (b"v10", b"v11"):
            return decoded
    except Exception:
        pass
    return text.encode("utf-8")


def _encode_stored_value(plaintext: bytes, db_path: str, platform: str) -> str:
    blob = _encrypt_blob(plaintext, db_path, platform)
    return json.dumps({"type": "Buffer", "data": list(blob)}, separators=(",", ":"))


def _read_secret_raw(db_path: str, secret_key: str) -> str | None:
    try:
        con = ospaths.sqlite_connect_ro(db_path, timeout=3)
        try:
            row = con.execute("SELECT value FROM ItemTable WHERE key = ?", (secret_key,)).fetchone()
        finally:
            con.close()
    except Exception as exc:
        raise SwitchError(f"读取 WorkBuddy Code state.vscdb 失败：{exc}") from exc
    return None if not row else str(row[0] or "")


def _read_session(db_path: str, platform: str) -> dict | None:
    raw = _read_secret_raw(db_path, _CONFIG[platform]["secret_key"])
    if not raw:
        return None
    blob = _parse_stored_value(raw)
    if not blob:
        return None
    try:
        plain = _decrypt_blob(blob, db_path, platform)
        obj = json.loads(plain.decode("utf-8"))
    except Exception as exc:
        raise SwitchError(f"解密 WorkBuddy Code 登录态失败：{exc}") from exc
    if not isinstance(obj, dict):
        raise SwitchError("WorkBuddy Code 登录态格式不受支持")
    return obj


def _session_uid(session: dict | None) -> str:
    if not isinstance(session, dict):
        return ""
    account = session.get("account") if isinstance(session.get("account"), dict) else {}
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    return (_text(account.get("uid")) or _text(account.get("id"))
            or _text(session.get("uid")) or _text(auth.get("uid")) or _text(account.get("uin")))


def _session_enterprise(session: dict | None) -> str:
    account = (session or {}).get("account") if isinstance((session or {}).get("account"), dict) else {}
    return _text(account.get("enterpriseId") or account.get("enterprise_id"))


def _same_identity(session: dict | None, account: dict) -> bool:
    if not isinstance(session, dict):
        return False
    return (_session_uid(session) == _text(account.get("uid"))
            and _session_enterprise(session) == _text(account.get("enterprise_id")))


def _is_current(session: dict | None, account: dict) -> bool:
    if not _same_identity(session, account):
        return False
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    access = _text(auth.get("accessToken") or auth.get("access_token") or session.get("token")
                   or str(session.get("accessToken") or "").split("+", 1)[-1])
    refresh = _text(auth.get("refreshToken") or auth.get("refresh_token")
                    or session.get("refreshToken"))
    return (access == _text(account.get("access_token"))
            and refresh == _text(account.get("refresh_token")))


def _adopt_newer_client_login(platform: str, account: dict, session: dict | None) -> bool:
    """客户端刚轮换过同一账号的登录态时，先采纳并回写账号库。

    对齐 Cockpit ``adopt_newer_login``：只接受同一账号、同一租户且完整的新凭据，
    避免切回当前账号时用账号库里的旧 refresh token 覆盖客户端刚轮换好的登录态。
    """
    if not isinstance(session, dict) or not _same_identity(session, account):
        return False
    try:
        fields = wb._desktop_auth_fields(session, platform=platform)
    except Exception:
        fields = {}
    access = _text(fields.get("access_token"))
    refresh = _text(fields.get("refresh_token"))
    if not access or not refresh:
        return False
    exp = _millis(fields.get("expires_at"))
    if not exp or exp <= int(time.time() * 1000):
        return False
    if access == _text(account.get("access_token")) and refresh == _text(account.get("refresh_token")):
        return False
    acc_last = _millis(account.get("last_refresh_time"))
    cli_last = _millis(fields.get("last_refresh_time"))
    if acc_last and cli_last:
        newer = cli_last > acc_last
    else:
        newer = exp > _millis(account.get("expires_at"))
    if not newer:
        return False
    account["access_token"] = access
    account["refresh_token"] = refresh
    account["token_type"] = _text(fields.get("token_type")) or _text(account.get("token_type")) or "Bearer"
    account["expires_at"] = exp // 1000 if exp >= 10 ** 11 else exp
    if fields.get("refresh_expires_at"):
        account["refresh_expires_at"] = int(fields.get("refresh_expires_at") or 0)
    if _text(fields.get("domain")):
        account["domain"] = _text(fields.get("domain"))
    if _text(fields.get("last_refresh_time")) or fields.get("last_refresh_time"):
        account["last_refresh_time"] = int(fields.get("last_refresh_time") or 0)
    account["auth_raw"] = copy.deepcopy(session)
    if isinstance(session.get("account"), dict):
        account["profile_raw"] = copy.deepcopy(session["account"])
    wb._persist_imported(platform, account)
    wb.clear_cache(platform)
    return True


def _profile(account: dict, base_session: dict | None,
             raw_profile: dict | None = None) -> dict:
    uid = _text(account.get("uid"))
    name = _text(account.get("name")) or _text(account.get("email")) or uid
    email = _text(account.get("email"))
    enterprise_id = _text(account.get("enterprise_id"))
    enterprise_name = _text(account.get("enterprise_name"))
    profile = copy.deepcopy(raw_profile) if isinstance(raw_profile, dict) else {}
    base_account = (base_session or {}).get("account") if isinstance((base_session or {}).get("account"), dict) else {}
    if not profile and _same_identity(base_session, account):
        profile = copy.deepcopy(base_account)
    profile.update({
        "id": uid,
        "uid": uid,
        "label": name,
        "nickname": name,
        "lastLogin": True,
    })
    if "pluginEnabled" not in profile:
        profile["pluginEnabled"] = True
    if email:
        profile["email"] = email
    if enterprise_id:
        profile["enterpriseId"] = enterprise_id
    if enterprise_name:
        profile["enterpriseName"] = enterprise_name
    ptype = _text(account.get("profile_type")) or _text(profile.get("type"))
    if not ptype:
        ptype = "enterprise" if enterprise_id else "personal"
    profile["type"] = ptype
    return profile


def _snapshot_item(platform: str, session: dict | None, uid: str) -> dict | None:
    """把切号前客户端当前登录态整理成可写回账号库的本机快照。"""
    if not uid or not isinstance(session, dict):
        return None
    try:
        fields = wb._desktop_auth_fields(session, platform=platform)
    except Exception:
        fields = {}
    access = _text(fields.get("access_token"))
    if not access:
        return None
    item = {
        "id": wb.local_account_id(platform, uid, _text(fields.get("enterprise_id"))),
        "uid": uid,
        "name": _text(fields.get("name")) or uid,
        "email": _text(fields.get("email")),
        "access_token": access,
        "refresh_token": _text(fields.get("refresh_token")),
        "token_type": _text(fields.get("token_type")) or "Bearer",
        "expires_at": int(fields.get("expires_at") or 0),
        "refresh_expires_at": int(fields.get("refresh_expires_at") or 0),
        "domain": _text(fields.get("domain")),
        "profile_type": _text(fields.get("profile_type")),
        "plan_type": _text(fields.get("plan_type")),
        "payment_type": _text(fields.get("payment_type")),
        "enterprise_id": _text(fields.get("enterprise_id")),
        "enterprise_name": _text(fields.get("enterprise_name")),
        "last_refresh_time": int(fields.get("last_refresh_time") or 0),
        "auth_raw": copy.deepcopy(session),
    }
    if isinstance(session.get("account"), dict):
        item["profile_raw"] = copy.deepcopy(session["account"])
    return item


def _auth_fields(account: dict, domain: str, now_ms: int,
                 base_auth: dict | None = None) -> dict:
    expiry = _millis(account.get("expires_at"))
    refresh_expiry = _millis(account.get("refresh_expires_at"))
    if not refresh_expiry and isinstance(base_auth, dict):
        refresh_expiry = _millis(base_auth.get("refreshExpiresAt")
                                 or base_auth.get("refresh_expires_at"))
    last_refresh = _millis(account.get("last_refresh_time"))
    if not last_refresh and isinstance(base_auth, dict):
        last_refresh = _millis(base_auth.get("lastRefreshTime"))
    last_refresh = last_refresh or now_ms
    fields = {
        "accessToken": _text(account.get("access_token")),
        "refreshToken": _text(account.get("refresh_token")),
        "tokenType": _text(account.get("token_type")) or "Bearer",
        "domain": domain,
        "expiresAt": expiry,
        "expiresIn": max(0, (expiry - now_ms) // 1000) if expiry else 0,
        "lastRefreshTime": last_refresh,
    }
    if refresh_expiry:
        fields["refreshExpiresAt"] = refresh_expiry
        fields["refreshExpiresIn"] = max(0, (refresh_expiry - now_ms) // 1000)
    return fields


def _auth(account: dict, base_session: dict | None, domain: str, now_ms: int,
          raw_auth: dict | None = None) -> dict:
    auth = {}
    base_auth = (base_session or {}).get("auth") if isinstance((base_session or {}).get("auth"), dict) else {}
    if isinstance(raw_auth, dict):
        auth = copy.deepcopy(raw_auth)
    elif _same_identity(base_session, account):
        auth = copy.deepcopy(base_auth)
    for key in _AUTH_ALIAS_KEYS:
        auth.pop(key, None)
    fallback = raw_auth if isinstance(raw_auth, dict) else (
        base_auth if _same_identity(base_session, account) else None)
    auth.update(_auth_fields(account, domain, now_ms, fallback))
    return auth


def _native_layout(session: dict | None) -> bool:
    """新版 WorkBuddy Code CN（5.x）使用嵌套 {account, auth} 布局，旧导出为 converted 扁平信封。"""
    return (isinstance(session, dict) and session.get("converted") is not True
            and isinstance(session.get("account"), dict)
            and isinstance(session.get("auth"), dict))


def _raw_identity(obj) -> tuple[str, str]:
    if not isinstance(obj, dict):
        return "", ""
    return (_text(obj.get("uid") or obj.get("id")),
            _text(obj.get("enterpriseId") or obj.get("enterprise_id")))


def _profile_matches_target(profile, account: dict) -> bool:
    """对齐 Cockpit same_profile：uid 必须存在且匹配，企业标识（含空/非空）严格一致。"""
    if not isinstance(profile, dict):
        return False
    uid = _text(account.get("uid"))
    eid = _text(account.get("enterprise_id"))
    puid, pent = _raw_identity(profile)
    return bool(uid and puid and puid == uid and pent == eid)


def _target_raw_session(account: dict) -> dict | None:
    """只接受属于目标账号（同 UID + 同租户）的原始会话快照。"""
    raw = account.get("auth_raw")
    if not isinstance(raw, dict) or not raw:
        return None
    if "account" in raw and raw.get("account") is not None:
        if not _profile_matches_target(raw.get("account"), account):
            return None
    elif any(k in raw for k in ("uid", "enterpriseId", "enterprise_id")):
        if not _profile_matches_target(raw, account):
            return None
    elif raw.get("auth") is not None:
        # 无身份字段的扁平快照只能提供过期时间提示，不能带 auth 对象。
        return None
    auth_obj = raw.get("auth")
    if auth_obj is not None and not isinstance(auth_obj, dict):
        return None
    return raw


def _build_session(platform: str, account: dict, base_session: dict | None,
                   now_ms: int | None = None) -> dict:
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    uid = _text(account.get("uid"))
    access = _text(account.get("access_token"))
    refresh = _text(account.get("refresh_token"))
    expiry = _millis(account.get("expires_at"))
    raw = _target_raw_session(account)
    layout_source = raw if raw is not None else base_session
    raw_auth = None
    raw_profile = None
    if raw is not None:
        raw_auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
        raw_profile = raw.get("account") if isinstance(raw.get("account"), dict) else None
    candidate_profile = account.get("profile_raw")
    if (isinstance(candidate_profile, dict) and candidate_profile
            and _profile_matches_target(candidate_profile, account)):
        raw_profile = candidate_profile
    base_auth = (layout_source or {}).get("auth") if isinstance((layout_source or {}).get("auth"), dict) else {}
    domain = (account.get("domain") or (raw_auth or {}).get("domain")
              or base_auth.get("domain") or wb.DEFAULT_HOST.get(platform, ""))
    profile = _profile(account, base_session, raw_profile=raw_profile)
    profile_source = raw if raw is not None else base_session
    accounts = wb_switch._profiles(profile_source, "accounts", profile)
    if platform == "codebuddy_cn" and (
            (raw is not None and _native_layout(raw))
            or (raw is None and _native_layout(base_session))):
        # 保留目标账号/当前 auth 上的 scope / sessionState 等授权字段，只替换令牌与有效期，
        # 与 Cockpit build_default_client_session_json 的 native 分支一致。
        auth = copy.deepcopy(base_auth)
        for key in _AUTH_ALIAS_KEYS:
            auth.pop(key, None)
        fallback = raw_auth if isinstance(raw_auth, dict) else (
            base_auth if _same_identity(base_session, account) else None)
        auth.update(_auth_fields(account, domain, now_ms, fallback))
        return {"account": profile, "auth": auth, "accounts": accounts}
    auth = _auth(account, base_session, domain, now_ms, raw_auth=raw_auth)
    return {
        "id": _CONFIG[platform]["session_id"],
        "token": access,
        "refreshToken": refresh,
        "expiresAt": expiry,
        "domain": domain,
        "accessToken": f"{uid}+{access}",
        "converted": True,
        "account": profile,
        "auth": auth,
        "accounts": accounts,
    }


def _read_file_set(path: str) -> dict[str, bytes]:
    out = {}
    for suffix in ("", "-wal", "-shm"):
        target = path + suffix
        try:
            if os.path.isfile(target):
                with open(target, "rb") as fh:
                    out[suffix] = fh.read()
        except OSError as exc:
            raise SwitchError(f"读取客户端数据失败：{exc}") from exc
    return out


def _restore_file_set(path: str, snapshot: dict[str, bytes]) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = path + suffix
        if suffix in snapshot:
            _write_private(target, snapshot[suffix])
        else:
            try:
                if os.path.exists(target):
                    os.remove(target)
            except OSError:
                pass


def _write_private(path: str, data: bytes) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tokendeck-{os.getpid()}-{time.time_ns()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _backup(platform: str, db_path: str, shared_paths: list[str]) -> str:
    ts = time.strftime("%Y%m%d-%H%M%S")
    root = os.path.join(backup_base_dir(), f"cb-auth-{platform}-{ts}-{time.time_ns() % 1_000_000:06d}")
    os.makedirs(root, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    for suffix in ("", "-wal", "-shm"):
        src = db_path + suffix
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(root, "state.vscdb" + suffix))
    for idx, path in enumerate(shared_paths):
        if os.path.isfile(path):
            shutil.copy2(path, os.path.join(root, f"shared-{idx}.json"))
    return root


def _prune_backups(platform: str, keep: int = 5) -> None:
    base = backup_base_dir()
    if not os.path.isdir(base):
        return
    prefix = f"cb-auth-{platform}-"
    try:
        items = [os.path.join(base, n) for n in os.listdir(base)
                 if n.startswith(prefix) and os.path.isdir(os.path.join(base, n))]
    except OSError:
        return
    items.sort(key=lambda p: (os.path.getmtime(p), os.path.basename(p)), reverse=True)
    for old in items[max(1, keep):]:
        try:
            shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass


def _update_fingerprint_uid(con: sqlite3.Connection, platform: str, old_uid: str, new_uid: str) -> None:
    if not new_uid:
        return
    key = _CONFIG[platform]["fingerprint_key"]
    row = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
    if not row or not row[0]:
        return
    parts = str(row[0]).split("\x1f")
    # 指纹第三段是当前登录 uid；即使此前已被其他工具写成旧值，也应校正为目标账号。
    if len(parts) >= 4 and parts[2] != new_uid:
        parts[2] = new_uid
        con.execute("UPDATE ItemTable SET value = ? WHERE key = ?", ("\x1f".join(parts), key))


def _write_state_db(db_path: str, platform: str, secret_value: str,
                    old_uid: str, new_uid: str) -> None:
    try:
        con = sqlite3.connect(db_path, timeout=5)
    except sqlite3.Error as exc:
        raise SwitchError(f"打开 state.vscdb 失败：{exc}") from exc
    try:
        con.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        con.execute(
            "INSERT INTO ItemTable (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_CONFIG[platform]["secret_key"], secret_value),
        )
        _update_fingerprint_uid(con, platform, old_uid, new_uid)
        con.commit()
    except sqlite3.Error as exc:
        con.rollback()
        raise SwitchError(f"写入 state.vscdb 失败：{exc}") from exc
    finally:
        con.close()


def sync_refreshed_login(platform: str, before: dict, after: dict) -> bool:
    """本工具刷新出新令牌后，若客户端当前仍使用旧凭据则回写 state.vscdb / 共享登录文件。

    对齐 Cockpit ``sync_account_to_default_client``：只有客户端当前登录仍是同一账号且
    仍是刷新前的旧令牌时才覆盖，避免顶掉客户端自行轮换的新登录态。
    """
    plat = _text(platform)
    if plat not in PLATFORMS:
        return False
    ext_written = False
    if plat == "codebuddy_cn":
        try:
            ext_result = codebuddy_ext.sync_refreshed(after, before)
            ext_written = bool(isinstance(ext_result, dict) and ext_result.get("written"))
        except Exception:
            ext_written = False
    db_path = _db_path(plat)
    if not db_path or not os.path.isfile(db_path):
        return ext_written
    try:
        current = _read_session(db_path, plat)
    except Exception:
        return ext_written
    if not isinstance(current, dict) or not _same_identity(current, before):
        return ext_written
    try:
        fields = wb._desktop_auth_fields(current, platform=plat)
    except Exception:
        return ext_written
    b_access = _text(before.get("access_token"))
    b_refresh = _text(before.get("refresh_token"))
    if not b_access or _text(fields.get("access_token")) != b_access:
        return ext_written
    if b_refresh and _text(fields.get("refresh_token")) != b_refresh:
        return ext_written
    if not b_refresh and _text(fields.get("refresh_token")):
        return ext_written
    try:
        session = _build_session(plat, after, current)
        plaintext = json.dumps(session, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        secret_value = _encode_stored_value(plaintext, db_path, plat)
    except Exception:
        return ext_written
    shared_paths = _shared_auth_paths(plat)
    try:
        db_snapshot = _read_file_set(db_path)
        shared_snapshot = {path: _read_file_set(path)
                           for path in shared_paths if os.path.isfile(path)}
    except Exception:
        return ext_written
    try:
        old_uid = _session_uid(current)
        new_uid = _text(after.get("uid")) or old_uid
        _write_state_db(db_path, plat, secret_value, old_uid, new_uid)
        written = _read_session(db_path, plat)
        if not _is_current(written, after):
            raise SwitchError("回写刷新后的 WorkBuddy Code 登录态校验失败")
        for path in shared_paths:
            if os.path.isfile(path):
                _write_private(path, plaintext)
        return True
    except Exception:
        try:
            _restore_file_set(db_path, db_snapshot)
            for path in shared_paths:
                if path in shared_snapshot:
                    _write_private(path, shared_snapshot[path].get("", b""))
        except Exception:
            pass
        return ext_written


def switch_account(platform: str, account_id: str, *, app_override: str | None = None,
                   launch: bool = True, stop_client: bool = True,
                   user_data_dir: str | None = None, sync_sessions: bool = True) -> dict:
    plat = _text(platform)
    if plat not in PLATFORMS:
        return {"ok": False, "error": "该平台暂不支持直接切换账号"}
    if not _SWITCH_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "正在切换 WorkBuddy Code 账号，请稍后重试"}
    try:
        with wb_switch._cross_process_switch_lock(plat):
            return _switch_locked(plat, account_id, app_override=app_override,
                                  launch=launch, stop_client=stop_client,
                                  user_data_dir=user_data_dir, sync_sessions=sync_sessions)
    except wb_switch.SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        _SWITCH_LOCK.release()


def _switch_locked(platform: str, account_id: str, *, app_override: str | None,
                   launch: bool, stop_client: bool,
                   user_data_dir: str | None = None, sync_sessions: bool = True) -> dict:
    acc_id = _text(account_id)
    if not acc_id:
        return {"ok": False, "error": "缺少账号 ID"}
    account = wb.find_account(platform, acc_id, force=True)
    if not account:
        return {"ok": False, "error": "未找到该账号的登录凭据，请刷新账号列表后重试"}
    uid = wb_switch._safe_uid(account.get("uid"))
    if not uid:
        return {"ok": False, "error": "目标账号缺少有效 UID，请刷新账号列表后重试"}
    raw_enterprise = _text(account.get("enterprise_id"))
    if raw_enterprise and not wb_switch._safe_uid(raw_enterprise):
        return {"ok": False, "error": "目标账号的企业标识无效，无法切换"}
    try:
        wb._ensure_token(platform, account)
    except Exception as exc:
        return {"ok": False, "error": f"刷新目标账号登录凭据失败：{exc}"}
    reason = wb_switch._reauth_block_reason(account)
    if reason:
        return {"ok": False, "error": f"目标账号登录凭据已失效，请先重新登录或重新授权后再切换（{reason}）"}
    if not _text(account.get("access_token")):
        return {"ok": False, "error": "目标账号缺少可用的 access_token，请先重新登录"}

    db_path = _db_path(platform, user_data_dir)
    if not os.path.isfile(db_path):
        return {"ok": False, "error": "未找到 WorkBuddy Code 客户端登录态，请先打开客户端并登录一次"}
    try:
        current = _read_session(db_path, platform)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    _adopt_newer_client_login(platform, account, current)
    if _is_current(current, account):
        wb.save_account_raw_snapshot(
            platform, account, current,
            current.get("account") if isinstance(current.get("account"), dict) else None)
        ext_res = _inject_extensions(platform, account, user_data_dir=user_data_dir)
        if user_data_dir is None:
            wb_switch._bind_default_instance(platform, account.get("id") or acc_id)
        try:
            conn = store.connect()
            try:
                store.touch_account_recency(conn, platform, account.get("id") or acc_id,
                                            switched=True)
            finally:
                conn.close()
        except Exception:
            pass
        return {
            "ok": True, "platform": platform, "account_id": acc_id, "uid": uid,
            "name": _text(account.get("name")) or uid,
            "already_current": True, "stopped": False, "launched": False,
            "extension_sync": ext_res,
            "warning": "；".join(_extension_errors(ext_res)),
            "message": f"当前已是「{_text(account.get('name')) or uid}」",
        }

    app_path = wb_switch._resolve_app_path(platform, app_override)
    stopped = False
    if stop_client and app_path:
        try:
            stopped = wb_switch._stop_client(platform, app_path)
        except wb_switch.SwitchError as exc:
            return {"ok": False, "error": str(exc)}

    def _abort(message: str, backup: str = "") -> dict:
        wb_switch._relaunch_if(stopped, app_path)
        data = {"ok": False, "error": message}
        if backup:
            data["backup"] = backup
        return data

    shared_paths = _shared_auth_paths(platform, user_data_dir)
    db_snapshot = {}
    shared_snapshot = {}
    try:
        db_snapshot = _read_file_set(db_path)
        shared_snapshot = {path: _read_file_set(path).get("", b"") for path in shared_paths
                           if os.path.isfile(path)}
    except SwitchError as exc:
        return _abort(str(exc))

    def _restore_login() -> bool:
        try:
            _restore_file_set(db_path, db_snapshot)
            for path in shared_paths:
                if path in shared_snapshot:
                    _write_private(path, shared_snapshot[path])
                elif os.path.exists(path):
                    os.remove(path)
            return True
        except Exception:
            return False

    try:
        backup_dir = _backup(platform, db_path, shared_paths)
    except Exception as exc:
        return _abort(f"备份 WorkBuddy Code 登录态失败：{exc}")
    try:
        current = _read_session(db_path, platform)
    except SwitchError as exc:
        return _abort(str(exc), backup_dir)
    try:
        session = _build_session(platform, account, current)
        plaintext = json.dumps(session, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except Exception as exc:
        return _abort(f"构建 WorkBuddy Code 登录态失败：{exc}", backup_dir)
    old_uid = _session_uid(current)
    old_enterprise = _session_enterprise(current)
    if old_uid and (old_uid, old_enterprise) != (uid, raw_enterprise):
        snapshot = _snapshot_item(platform, current, old_uid)
        if snapshot:
            wb_switch._save_local_snapshot(platform, snapshot)
    try:
        secret_value = _encode_stored_value(plaintext, db_path, platform)
    except Exception as exc:
        return _abort(f"加密 WorkBuddy Code 登录态失败：{exc}", backup_dir)

    journal_files = [db_path, db_path + "-wal", db_path + "-shm", *shared_paths]
    try:
        switch_journal = wb_session_sync.begin_switch_journal(platform, journal_files)
    except Exception as exc:
        return _abort(f"创建切号事务日志失败：{exc}", backup_dir)
    # 提交前重新读取目标账号：其他进程或后台续期可能已轮换凭据，必须用最新登录态重建。
    try:
        latest = wb.find_account(platform, acc_id, force=True)
    except Exception as exc:
        switch_journal.rollback()
        return _abort(f"复核目标账号登录凭据失败：{exc}", backup_dir)
    if not latest:
        switch_journal.rollback()
        return _abort("目标账号在切换期间已被删除，请刷新账号列表后重试", backup_dir)
    latest_uid = wb_switch._safe_uid(latest.get("uid"))
    latest_enterprise = _text(latest.get("enterprise_id"))
    if latest_uid != uid or latest_enterprise != raw_enterprise:
        switch_journal.rollback()
        return _abort("目标账号身份在切换期间发生变化，请重新选择账号", backup_dir)
    reason = wb_switch._reauth_block_reason(latest)
    if reason:
        switch_journal.rollback()
        return _abort(f"目标账号在切换期间登录凭据已失效（{reason}），请重新登录或重新授权后再切换", backup_dir)
    if (wb_switch._credential_fingerprint(latest)
            != wb_switch._credential_fingerprint(account)):
        try:
            wb._ensure_token(platform, latest)
        except Exception as exc:
            switch_journal.rollback()
            return _abort(f"刷新最新目标账号登录凭据失败：{exc}", backup_dir)
        reason = wb_switch._reauth_block_reason(latest)
        if reason or not _text(latest.get("access_token")):
            switch_journal.rollback()
            return _abort("目标账号最新登录凭据已失效，请先重新登录后再切换", backup_dir)
        try:
            session = _build_session(platform, latest, current)
            plaintext = json.dumps(session, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            secret_value = _encode_stored_value(plaintext, db_path, platform)
        except Exception as exc:
            switch_journal.rollback()
            return _abort(f"使用最新登录凭据重建 WorkBuddy Code 登录态失败：{exc}", backup_dir)
        account = latest

    try:
        _write_state_db(db_path, platform, secret_value, old_uid, uid)
        for path in shared_paths:
            _write_private(path, plaintext)
        written = _read_session(db_path, platform)
        if not _is_current(written, account):
            raise SwitchError("写入 WorkBuddy Code 登录态后校验失败")
        for path in shared_paths:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    obj = json.load(fh)
            except Exception as exc:
                raise SwitchError(f"写入共享登录文件后校验失败：{exc}") from exc
            if _session_uid(obj) != uid:
                raise SwitchError("写入共享登录文件后 UID 校验失败")
    except Exception as exc:
        rollback_ok = switch_journal.rollback()
        if not rollback_ok:
            rollback_ok = _restore_login()
        message = str(exc) if isinstance(exc, SwitchError) else f"校验 WorkBuddy Code 登录态失败：{exc}"
        if not rollback_ok:
            message += "；恢复原登录态失败，请从备份恢复"
        return _abort(message, backup_dir)

    if sync_sessions:
        try:
            with wb_session_sync.activate_backup(switch_journal):
                session_sync = wb_session_sync.sync_after_switch(
                    platform, uid, old_uid,
                    target_enterprise_id=raw_enterprise, source_enterprise_id=old_enterprise,
                    user_data_dir=user_data_dir)
        except Exception as exc:
            session_sync = {"ok": False, "error": str(exc)}
    else:
        session_sync = None
    if session_sync is not None and (
            not isinstance(session_sync, dict) or not session_sync.get("ok")):
        err = (session_sync or {}).get("error") if isinstance(session_sync, dict) else "未知错误"
        rollback_ok = switch_journal.rollback()
        if not rollback_ok:
            rollback_ok = _restore_login()
        message = f"切换已中止：本地会话同步失败：{err or '未知错误'}"
        if not rollback_ok:
            message += "；恢复原登录态失败，请从备份恢复"
        return _abort(message, backup_dir)
    switch_journal.commit()

    _prune_backups(platform)
    wb.save_account_raw_snapshot(
        platform, account, session,
        session.get("account") if isinstance(session.get("account"), dict) else None)
    wb.clear_cache(platform)
    try:
        report.clear_current_accounts_cache()
    except Exception:
        pass
    try:
        sessions._ACCT_CACHE.pop(platform, None)
    except Exception:
        pass
    # 切换后共享登录文件会生成 <platform>_local_<uid> 卡片；把原导入 ID 的备注/
    # 标签/额度/签到状态迁移过去，并把旧账号的本地 ID 迁回其导入 ID。
    try:
        target_local_id = wb.local_account_id(platform, uid, raw_enterprise)
        wb_switch._migrate_account_identity(platform, account.get("id"), target_local_id)
        if old_uid and (old_uid, old_enterprise) != (uid, raw_enterprise):
            source_old_id = wb.local_account_id(platform, old_uid, old_enterprise)
            source_future_id = wb_switch._find_imported_account_id(
                platform, old_uid, old_enterprise)
            if source_future_id and source_future_id != source_old_id:
                wb_switch._migrate_account_identity(platform, source_old_id, source_future_id)
    except Exception:
        pass
    try:
        conn = store.connect()
        try:
            store.touch_account_recency(conn, platform, account.get("id") or acc_id, switched=True)
        finally:
            conn.close()
    except Exception:
        pass
    warnings: list[str] = []
    ext_res = _inject_extensions(platform, account, user_data_dir=user_data_dir)
    warnings.extend(_extension_errors(ext_res))
    try:
        conn = store.connect()
        try:
            report.sync_platform(conn, platform, with_quota=False, refresh_status=False)
        finally:
            conn.close()
    except Exception as exc:
        warnings.append(f"刷新账号列表失败：{exc}")
    if user_data_dir is None:
        bind_warning = wb_switch._bind_default_instance(platform, account.get("id") or acc_id)
        if bind_warning:
            warnings.append(bind_warning)

    launched = False
    if launch:
        if app_path:
            launched, launch_warning = wb_switch._launch_client(app_path)
            if launch_warning:
                warnings.append(launch_warning)
        else:
            warnings.append("未检测到本机 WorkBuddy Code 客户端，已写入登录态但未自动启动客户端")

    name = _text(account.get("name")) or uid
    return {
        "ok": True,
        "platform": platform,
        "account_id": acc_id,
        "uid": uid,
        "name": name,
        "already_current": False,
        "stopped": stopped,
        "launched": launched,
        "backup": backup_dir,
        "session_sync": wb_switch._session_sync_summary(session_sync, uid),
        "extension_sync": ext_res,
        "warning": "；".join(warnings),
        "message": f"已切换到「{name}」并重启客户端" if launched else f"已切换到「{name}」",
    }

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

from . import aesgcm, ospaths, report, sessions, store, wb, wb_session_sync, wb_switch, winapi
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


def _db_path(platform: str) -> str:
    candidates = _db_candidates(platform)
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]


def _shared_auth_paths(platform: str) -> list[str]:
    """共享登录文件（CodeBuddyExtension/Data/Public/auth）；写回时保持与 state.vscdb 一致。"""
    names = wb.SHARED_AUTH_FILES.get(platform) or ()
    base = wb.SHARED_AUTH_DIR
    return [os.path.join(base, name) for name in names]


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
        from . import codearts_crypto
        password = _mac_password(_CONFIG[platform]["keychain_service"])
        return codearts_crypto.electron_safe_storage_encrypt(plaintext, password)
    if os.name == "nt":
        key = _windows_aes_key(db_path)
        nonce = os.urandom(12)
        return b"v10" + nonce + aesgcm.encrypt(key, nonce, plaintext)
    raise SwitchError("当前系统暂不支持直接写入 WorkBuddy Code 客户端登录态")


def _decrypt_blob(blob: bytes, db_path: str, platform: str) -> bytes:
    if blob[:3] not in (b"v10", b"v11"):
        return blob
    if _crypto_platform() == "darwin":
        from . import codearts_crypto
        password = _mac_password(_CONFIG[platform]["keychain_service"])
        return codearts_crypto.electron_safe_storage_decrypt(blob, [password])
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


def _profile(account: dict, base_session: dict | None) -> dict:
    uid = _text(account.get("uid"))
    name = _text(account.get("name")) or _text(account.get("email")) or uid
    email = _text(account.get("email"))
    enterprise_id = _text(account.get("enterprise_id"))
    enterprise_name = _text(account.get("enterprise_name"))
    profile = {}
    base_account = (base_session or {}).get("account") if isinstance((base_session or {}).get("account"), dict) else {}
    if _same_identity(base_session, account):
        profile = copy.deepcopy(base_account)
    profile.update({
        "id": uid,
        "uid": uid,
        "label": name,
        "nickname": name,
        "pluginEnabled": True,
        "lastLogin": True,
    })
    if email:
        profile["email"] = email
    if enterprise_id:
        profile["enterpriseId"] = enterprise_id
    if enterprise_name:
        profile["enterpriseName"] = enterprise_name
    profile["type"] = _text(account.get("profile_type")) or _text(profile.get("type")) or "personal"
    return profile


def _auth_fields(account: dict, domain: str, now_ms: int) -> dict:
    expiry = _millis(account.get("expires_at"))
    refresh_expiry = _millis(account.get("refresh_expires_at"))
    last_refresh = _millis(account.get("last_refresh_time")) or now_ms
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


def _auth(account: dict, base_session: dict | None, domain: str, now_ms: int) -> dict:
    auth = {}
    base_auth = (base_session or {}).get("auth") if isinstance((base_session or {}).get("auth"), dict) else {}
    if _same_identity(base_session, account):
        auth = copy.deepcopy(base_auth)
    auth.update(_auth_fields(account, domain, now_ms))
    return auth


def _native_layout(session: dict | None) -> bool:
    """新版 WorkBuddy Code CN（5.x）使用嵌套 {account, auth} 布局，旧导出为 converted 扁平信封。"""
    return (isinstance(session, dict) and session.get("converted") is not True
            and isinstance(session.get("account"), dict)
            and isinstance(session.get("auth"), dict))


def _build_session(platform: str, account: dict, base_session: dict | None,
                   now_ms: int | None = None) -> dict:
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    uid = _text(account.get("uid"))
    access = _text(account.get("access_token"))
    refresh = _text(account.get("refresh_token"))
    expiry = _millis(account.get("expires_at"))
    base_auth = (base_session or {}).get("auth") if isinstance((base_session or {}).get("auth"), dict) else {}
    domain = account.get("domain") or base_auth.get("domain") or wb.DEFAULT_HOST.get(platform, "")
    profile = _profile(account, base_session)
    accounts = [profile]
    base_accounts = (base_session or {}).get("accounts") \
        if isinstance((base_session or {}).get("accounts"), list) else []
    for row in base_accounts:
        if isinstance(row, dict) and wb_switch._same_profile(row, profile):
            merged = copy.deepcopy(row)
            merged.update(profile)
            accounts = [merged]
            break
    if platform == "codebuddy_cn" and _native_layout(base_session):
        # 保留当前 auth 上的 scope / sessionState 等授权字段，只替换令牌与有效期，
        # 与 Cockpit build_default_client_session_json 的 native 分支一致。
        auth = copy.deepcopy(base_auth)
        for key in _AUTH_ALIAS_KEYS:
            auth.pop(key, None)
        auth.update(_auth_fields(account, domain, now_ms))
        return {"account": profile, "auth": auth, "accounts": accounts}
    auth = _auth(account, base_session, domain, now_ms)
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
    if not old_uid or not new_uid or old_uid == new_uid:
        return
    key = _CONFIG[platform]["fingerprint_key"]
    row = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
    if not row or not row[0]:
        return
    parts = str(row[0]).split("\x1f")
    if len(parts) >= 4 and parts[2] == old_uid:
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


def switch_account(platform: str, account_id: str, *, app_override: str | None = None,
                   launch: bool = True, stop_client: bool = True) -> dict:
    plat = _text(platform)
    if plat not in PLATFORMS:
        return {"ok": False, "error": "该平台暂不支持直接切换账号"}
    if not _SWITCH_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "正在切换 WorkBuddy Code 账号，请稍后重试"}
    try:
        return _switch_locked(plat, account_id, app_override=app_override,
                              launch=launch, stop_client=stop_client)
    finally:
        _SWITCH_LOCK.release()


def _switch_locked(platform: str, account_id: str, *, app_override: str | None,
                   launch: bool, stop_client: bool) -> dict:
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
    failure = account.get("_wb_refresh_failure") or {}
    if failure.get("kind") == "auth" or _text(account.get("quota_error")) == "WORKBUDDY_REAUTH_REQUIRED":
        reason = _text(failure.get("message")) or _text(account.get("quota_error")) or "登录已失效"
        return {"ok": False, "error": f"目标账号登录凭据已失效，请先重新登录或重新授权后再切换（{reason}）"}
    if not _text(account.get("access_token")):
        return {"ok": False, "error": "目标账号缺少可用的 access_token，请先重新登录"}

    db_path = _db_path(platform)
    if not os.path.isfile(db_path):
        return {"ok": False, "error": "未找到 WorkBuddy Code 客户端登录态，请先打开客户端并登录一次"}
    try:
        current = _read_session(db_path, platform)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    if _is_current(current, account):
        return {
            "ok": True, "platform": platform, "account_id": acc_id, "uid": uid,
            "name": _text(account.get("name")) or uid,
            "already_current": True, "stopped": False, "launched": False,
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

    shared_paths = _shared_auth_paths(platform)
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
    session = _build_session(platform, account, current)
    plaintext = json.dumps(session, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    old_uid = _session_uid(current)
    try:
        secret_value = _encode_stored_value(plaintext, db_path, platform)
    except Exception as exc:
        return _abort(f"加密 WorkBuddy Code 登录态失败：{exc}", backup_dir)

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
        rollback_ok = _restore_login()
        message = str(exc) if isinstance(exc, SwitchError) else f"校验 WorkBuddy Code 登录态失败：{exc}"
        if not rollback_ok:
            message += "；恢复原登录态失败，请从备份恢复"
        return _abort(message, backup_dir)

    session_sync = wb_session_sync.sync_after_switch(platform, uid, old_uid)
    if session_sync is not None and (
            not isinstance(session_sync, dict) or not session_sync.get("ok")):
        err = (session_sync or {}).get("error") if isinstance(session_sync, dict) else "未知错误"
        rollback_ok = _restore_login()
        message = f"切换已中止：本地会话同步失败：{err or '未知错误'}"
        if not rollback_ok:
            message += "；恢复原登录态失败，请从备份恢复"
        return _abort(message, backup_dir)

    _prune_backups(platform)
    wb.clear_cache(platform)
    try:
        report.clear_current_accounts_cache()
    except Exception:
        pass
    try:
        sessions._ACCT_CACHE.pop(platform, None)
    except Exception:
        pass
    warnings: list[str] = []
    try:
        conn = store.connect()
        try:
            report.sync_platform(conn, platform, with_quota=False, refresh_status=False)
        finally:
            conn.close()
    except Exception as exc:
        warnings.append(f"刷新账号列表失败：{exc}")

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
        "warning": "；".join(warnings),
        "message": f"已切换到「{name}」并重启客户端" if launched else f"已切换到「{name}」",
    }

"""WorkBuddy / WorkBuddy 国际版桌面客户端账号切换。

对齐 Cockpit Tools 的桌面端切号流程（``workbuddy_account.rs`` /
``workbuddy_ai_account.rs``）：

1. 校验目标账号并确保凭据可用（失效账号拒绝写入，过期时先按本工具规则续期）；
2. 关闭正在运行的目标客户端，读取客户端当前登录文件（支持 ``$wbEncrypted``
   字段加密，保持原文件的明文/加密布局）；
3. 以当前登录文件为底构建目标账号会话（``account`` / ``auth`` / ``accounts`` /
   ``allAccounts`` 与兼容旧版的根级令牌布局）；
4. 按“切换账号时自动同步会话”开关合并来源账号的本地会话；
5. 备份原登录文件后原子替换并复核（失败自动回滚），清理 ``.logged-out`` 标记；
6. 清理缓存并重新启动客户端。

本模块只支持 WorkBuddy 国内版（``workbuddy``）与 WorkBuddy 国际版
（``workbuddy_ai``）的桌面认证文件；WorkBuddy Code 使用 VS Code 密钥库，暂不在
这里直接改写。
"""
from __future__ import annotations

import copy
import contextlib
import csv
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import threading
import time

from . import apps, proc_utils, report, sessions, store, wb, wb_desktop_crypto, wb_session_sync
from .backup_retention import backup_base_dir

SWITCH_PLATFORMS = ("workbuddy", "workbuddy_ai")
PLATFORM_LABELS = {
    "workbuddy": "WorkBuddy 国内版",
    "workbuddy_ai": "WorkBuddy 国际版",
}
_DEFAULT_SCOPE = "openid profile offline_access email"
_ROOT_TOKEN_FIELDS = ("accessToken", "access_token", "token", "refreshToken", "refresh_token")
_ROOT_LAYOUT = (
    ("accessToken", "accessToken"),
    ("access_token", "accessToken"),
    ("token", "accessToken"),
    ("refreshToken", "refreshToken"),
    ("refresh_token", "refreshToken"),
    ("tokenType", "tokenType"),
    ("token_type", "tokenType"),
    ("domain", "domain"),
    ("sessionState", "sessionState"),
    ("scope", "scope"),
    ("expiresAt", "expiresAt"),
    ("expires_at", "expiresAt"),
    ("refreshExpiresAt", "refreshExpiresAt"),
    ("expiresIn", "expiresIn"),
    ("refreshExpiresIn", "refreshExpiresIn"),
    ("lastRefreshTime", "lastRefreshTime"),
)
_IDENTITY_LAYOUT = (
    ("uid", "uid"),
    ("nickname", "nickname"),
    ("name", "nickname"),
    ("enterpriseId", "enterpriseId"),
    ("enterprise_id", "enterpriseId"),
    ("enterpriseName", "enterpriseName"),
    ("enterprise_name", "enterpriseName"),
)
_ACCOUNT_SECRET_FIELDS = ("phoneNumber", "departmentFullName", "nickname")
# 互转覆盖层可能保留另一产品的 domain（如从 WorkBuddy Code 互转过来），
# 写入桌面端认证文件时不能把跨产品域名带进目标客户端。
_FOREIGN_PRODUCT_DOMAINS = {
    "www.codebuddy.cn", "codebuddy.cn", "copilot.tencent.com",
    "www.codebuddy.ai", "codebuddy.ai",
}
_MISSING = object()
_SWITCH_LOCK = threading.Lock()
_SWITCH_FILE_LOCK_TIMEOUT = 5.0


class SwitchError(Exception):
    pass


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _field(obj, keys) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _normalize_email(value) -> str:
    text = _text(value).lower()
    return text if "@" in text else ""


def _safe_uid(value) -> str:
    raw = str(value or "").strip()
    if not raw or raw != str(value or ""):
        return ""
    if any(ch in raw for ch in ("/", "\\", "\0")) or ".." in raw or raw in (".", ".."):
        return ""
    if os.path.basename(raw) != raw:
        return ""
    return raw


def _millis(value) -> int:
    try:
        num = int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    if num <= 0:
        return 0
    if 1 <= num < 100_000_000_000:
        num *= 1000
    return num


def _normalize_token(token) -> str:
    if not isinstance(token, str):
        return ""
    text = token.strip()
    if not text:
        return ""
    if "+" in text:
        _prefix, suffix = text.split("+", 1)
        if suffix.strip():
            return suffix.strip()
    return text


def _credential_fingerprint(obj: dict) -> tuple:
    """切号提交前复核账号凭据是否被其他进程刷新或替换。"""
    return (
        _normalize_token(obj.get("access_token")),
        _normalize_token(obj.get("refresh_token")),
        _millis(obj.get("expires_at")),
        _millis(obj.get("refresh_expires_at")),
        _text(obj.get("token_type")),
    )


def _reauth_block_reason(acc: dict) -> str:
    """账号已标记重新授权/授权失效时返回原因；可正常切号时返回空字符串。"""
    failure = acc.get("_wb_refresh_failure") if isinstance(acc, dict) else None
    failure = failure if isinstance(failure, dict) else {}
    quota_error = _text(acc.get("quota_error")) if isinstance(acc, dict) else ""
    status_text = _text(acc.get("cockpit_status")).lower() if isinstance(acc, dict) else ""
    if (failure.get("kind") == "auth"
            or quota_error in (wb.REAUTH_REQUIRED, "REAUTH_REQUIRED")
            or status_text in ("reauth", "reauth_required")):
        return _text(failure.get("message")) or quota_error or status_text or "登录已失效"
    return ""


def _same_profile(row, target) -> bool:
    if not isinstance(row, dict) or not isinstance(target, dict):
        return False
    uid = _field(target, ("uid",))
    if not uid:
        return False
    return (_field(row, ("uid",)) == uid
            and _field(row, ("enterpriseId", "enterprise_id"))
            == _field(target, ("enterpriseId", "enterprise_id")))


def _profiles(raw, key: str, target: dict) -> list:
    rows = raw.get(key) if isinstance(raw, dict) else None
    if isinstance(rows, list) and any(_same_profile(row, target) for row in rows):
        out = copy.deepcopy(rows)
    else:
        out = []
    if key == "accounts":
        out = [row for row in out if not (isinstance(row, dict) and row.get("pluginEnabled") is False)]
        if target.get("pluginEnabled") is False:
            return out
    found = False
    target_type = _field(target, ("type",)).lower()
    for row in out:
        if not isinstance(row, dict):
            continue
        row_type = _field(row, ("type",)).lower()
        same_edition = not row_type or not target_type or row_type == target_type
        if not found and _same_profile(row, target) and same_edition:
            row.update(copy.deepcopy(target))
            row["lastLogin"] = True
            found = True
        else:
            row["lastLogin"] = False
    if not found:
        out.append(copy.deepcopy(target))
    return out


def _build_account_value(account: dict, profile_raw, fallback_rows) -> dict:
    obj = copy.deepcopy(profile_raw) if isinstance(profile_raw, dict) else {}
    if not obj:
        auth_raw = account.get("auth_raw")
        if isinstance(auth_raw, dict) and isinstance(auth_raw.get("account"), dict):
            obj = copy.deepcopy(auth_raw["account"])
    uid = _text(account.get("uid"))
    email = _normalize_email(account.get("email"))
    nickname = _text(account.get("name") or account.get("nickname"))
    enterprise_id = _text(account.get("enterprise_id"))
    enterprise_name = _text(account.get("enterprise_name"))
    draft = dict(obj)
    if uid:
        draft["uid"] = uid
    if email:
        draft["email"] = email
    if nickname:
        draft["nickname"] = nickname
    if enterprise_id:
        draft["enterpriseId"] = enterprise_id
    if enterprise_name:
        draft["enterpriseName"] = enterprise_name
    for row in fallback_rows or ():
        if isinstance(row, dict) and _same_profile(row, draft):
            merged = copy.deepcopy(row)
            merged.update(draft)
            draft = merged
            break
    profile_type = _text(account.get("profile_type"))
    if profile_type and not _text(draft.get("type")):
        draft["type"] = profile_type
    draft.setdefault("type", "personal")
    draft.setdefault("accountType", "")
    draft.setdefault("idp", "")
    draft.setdefault("oneidAccountId", "")
    draft.setdefault("areaInfoComplete", False)
    draft.setdefault("isCurrentOneIdEnterprise", False)
    draft.setdefault("isFirstLogin", False)
    draft["lastLogin"] = True
    draft.setdefault("pluginEnabled", True)
    draft.setdefault("deployStatus", {"statusCode": 0, "statusMsg": "", "detailMsg": ""})
    draft.setdefault("sso", {"domain": "", "domainModifiedTimes": 0})
    return draft


def _domain_for(platform: str, account: dict, auth_obj: dict) -> str:
    for candidate in (account.get("domain"), auth_obj.get("domain")):
        host = wb._clean_host(candidate) if isinstance(candidate, str) else ""
        if host and host.lower() not in _FOREIGN_PRODUCT_DOMAINS:
            return host
    return wb.DEFAULT_HOST.get(platform, "")


def _build_auth_value(account: dict, target_auth_raw, platform: str, now_ms: int) -> dict:
    root_obj = target_auth_raw if isinstance(target_auth_raw, dict) else {}
    raw_auth = root_obj.get("auth") if isinstance(root_obj.get("auth"), dict) else None
    if isinstance(raw_auth, dict):
        auth_obj = copy.deepcopy(raw_auth)
    elif "accessToken" in root_obj or "refreshToken" in root_obj:
        auth_obj = copy.deepcopy(root_obj)
    else:
        auth_obj = {}
    access = _text(account.get("access_token"))
    refresh = _text(account.get("refresh_token"))
    token_type = _text(account.get("token_type")) or "Bearer"
    domain = _domain_for(platform, account, auth_obj)
    last_refresh = (_millis(account.get("last_refresh_time"))
                    or _millis(auth_obj.get("lastRefreshTime")) or now_ms)
    auth_obj["accessToken"] = access
    auth_obj["refreshToken"] = refresh
    auth_obj["tokenType"] = token_type
    auth_obj["domain"] = domain
    auth_obj["lastRefreshTime"] = last_refresh
    expires_at = _millis(account.get("expires_at"))
    if not expires_at:
        expires_at = _millis(auth_obj.get("expiresAt"))
    if expires_at > 0:
        auth_obj["expiresAt"] = expires_at
        auth_obj["expiresIn"] = max(0, (expires_at - now_ms) // 1000)
    else:
        auth_obj.setdefault("expiresIn", 0)
    refresh_end = 0
    for source in (raw_auth, root_obj):
        if not isinstance(source, dict):
            continue
        for key in ("refreshExpiresAt", "refresh_expires_at"):
            if key in source:
                refresh_end = _millis(source.get(key))
                break
        if refresh_end:
            break
    if not refresh_end:
        refresh_end = _millis(account.get("refresh_expires_at"))
    if refresh_end > 0:
        auth_obj["refreshExpiresAt"] = refresh_end
        auth_obj["refreshExpiresIn"] = max(0, (refresh_end - now_ms) // 1000)
    auth_obj.setdefault("scope", _DEFAULT_SCOPE)
    return auth_obj


def build_client_auth_session(account: dict, base_session=None, platform: str = "workbuddy",
                              now_ms: int | None = None) -> dict:
    """构建目标账号的客户端 auth 文件对象（对齐 Cockpit 的会话模板逻辑）。"""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    target_auth_raw = account.get("auth_raw") if isinstance(account.get("auth_raw"), dict) else None
    profile_raw = account.get("profile_raw") if isinstance(account.get("profile_raw"), dict) else None
    fallback_rows: list[dict] = []
    for source in (base_session, target_auth_raw):
        if not isinstance(source, dict):
            continue
        if isinstance(source.get("account"), dict):
            fallback_rows.append(source["account"])
        for key in ("accounts", "allAccounts"):
            rows = source.get(key)
            if isinstance(rows, list):
                fallback_rows.extend(row for row in rows if isinstance(row, dict))
    account_value = _build_account_value(account, profile_raw, fallback_rows)
    auth_value = _build_auth_value(account, target_auth_raw, platform, now_ms)
    profile_source = target_auth_raw if target_auth_raw is not None else (
        base_session if isinstance(base_session, dict) else None)
    accounts = _profiles(profile_source, "accounts", account_value)
    all_accounts = _profiles(profile_source, "allAccounts", account_value)
    if isinstance(base_session, dict):
        root_obj = base_session
    elif isinstance(target_auth_raw, dict) and isinstance(target_auth_raw.get("auth"), dict):
        root_obj = target_auth_raw
    else:
        root_obj = None
    session = copy.deepcopy(root_obj) if isinstance(root_obj, dict) else {}
    for key, field in _ROOT_LAYOUT:
        if key not in session:
            continue
        previous = session.pop(key)
        if field in ("accessToken", "refreshToken") and (
                not isinstance(previous, str) or not previous.strip()):
            continue
        if field in auth_value:
            value = auth_value[field]
        elif isinstance(target_auth_raw, dict) and key in target_auth_raw:
            value = target_auth_raw[key]
        else:
            value = _MISSING
        if value is _MISSING:
            continue
        if field == "accessToken" and isinstance(previous, str) and "+" in previous and isinstance(value, str):
            value = f"{account_value.get('uid') or ''}+{value}"
        session[key] = copy.deepcopy(value)
    for key, field in _IDENTITY_LAYOUT:
        if key in session:
            session.pop(key)
            if field in account_value:
                session[key] = copy.deepcopy(account_value[field])
    if "email" in session:
        session.pop("email")
        email = _text(account_value.get("email")) or _normalize_email(account.get("email"))
        if email:
            session["email"] = email
    session["account"] = account_value
    session["auth"] = auth_value
    session["accounts"] = accounts
    session["allAccounts"] = all_accounts
    return session


def _collect_encrypted_paths(value, prefix: str = "") -> list[str]:
    out: list[str] = []
    if isinstance(value, dict):
        if "$wbEncrypted" in value:
            return [prefix]
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            out.extend(_collect_encrypted_paths(item, path))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            out.extend(_collect_encrypted_paths(item, f"{prefix}[{idx}]"))
    return out


def _unknown_encrypted_paths(raw, platform: str) -> list[str]:
    paths = _collect_encrypted_paths(raw)
    if not paths:
        return []
    allowed: set[str] = {"auth.accessToken", "auth.refreshToken"}
    if platform != "workbuddy_ai":
        allowed.update(_ROOT_TOKEN_FIELDS)
    for field in _ACCOUNT_SECRET_FIELDS:
        allowed.add(f"account.{field}")
    for array_name in ("accounts", "allAccounts"):
        rows = raw.get(array_name) if isinstance(raw, dict) else None
        if isinstance(rows, list):
            for idx in range(len(rows)):
                for field in _ACCOUNT_SECRET_FIELDS:
                    allowed.add(f"{array_name}[{idx}].{field}")
    return [path for path in paths if path not in allowed]


def _verify_session_object(obj, account: dict, platform: str) -> None:
    decoded = obj
    if wb_desktop_crypto.has_encrypted_marker(obj):
        decoded = wb_desktop_crypto.decode_session(obj, international=(platform == "workbuddy_ai"))
        if not isinstance(decoded, dict):
            raise SwitchError("校验 WorkBuddy 登录信息失败：无法解密写入内容")
        if wb_desktop_crypto.has_encrypted_marker(decoded):
            raise SwitchError("校验 WorkBuddy 登录信息失败：存在无法识别的加密字段")
    if not isinstance(decoded, dict):
        raise SwitchError("校验 WorkBuddy 登录信息失败：写入内容不是 JSON 对象")
    auth = decoded.get("auth")
    written_token = _text(auth.get("accessToken")) if isinstance(auth, dict) else ""
    expected = _text(account.get("access_token"))
    if not expected or written_token != expected:
        raise SwitchError("校验 WorkBuddy 登录信息失败，未写入目标账号")
    for field in ("accessToken", "access_token", "token"):
        if field in decoded:
            if _normalize_token(decoded.get(field)) != expected:
                raise SwitchError("校验 WorkBuddy 登录信息失败，根级令牌与目标账号不一致")
    for key in ("account", "auth", "accounts", "allAccounts"):
        if key not in decoded:
            raise SwitchError(f"校验 WorkBuddy 登录信息失败，缺少官方字段 {key}")


def _decode_account_copy(account: dict, platform: str) -> dict:
    decoded = copy.deepcopy(account)
    for key in ("auth_raw", "profile_raw"):
        raw = decoded.get(key)
        if not isinstance(raw, dict) or not wb_desktop_crypto.has_encrypted_marker(raw):
            continue
        if key == "profile_raw":
            wrapper = {"account": raw}
            bad = [p for p in _collect_encrypted_paths(wrapper)
                   if p not in {f"account.{f}" for f in _ACCOUNT_SECRET_FIELDS}]
            if bad:
                raise SwitchError("目标账号包含不受支持的加密字段，已停止切换")
            value = wb_desktop_crypto.decode_session(
                wrapper, international=(platform == "workbuddy_ai"))
            if not isinstance(value, dict) or not isinstance(value.get("account"), dict):
                raise SwitchError("无法解密目标账号资料，请重试")
            decoded[key] = value["account"]
        else:
            bad = _unknown_encrypted_paths(raw, platform)
            if bad:
                raise SwitchError("目标账号包含不受支持的加密字段，已停止切换")
            value = wb_desktop_crypto.decode_session(
                raw, international=(platform == "workbuddy_ai"))
            if not isinstance(value, dict) or wb_desktop_crypto.has_encrypted_marker(value):
                raise SwitchError("无法解密目标账号登录信息，请重试")
            decoded[key] = value
    return decoded


def _auth_path(platform: str, config_dir: str | None = None) -> str:
    if config_dir:
        base = os.path.expanduser(str(config_dir))
        name = "workbuddy-desktop.info" if platform == "workbuddy" else "workbuddy-desktop-ai.info"
        return os.path.join(base, "auth", name)
    paths = [p for p in wb._local_auth_paths(platform) if p]
    if not paths:
        raise SwitchError("无法定位 WorkBuddy 本地登录文件路径")
    return paths[0]


def _read_bytes(path: str) -> bytes | None:
    try:
        if os.path.islink(path):
            raise SwitchError(f"拒绝通过符号链接访问登录文件：{path}")
    except OSError:
        pass
    if not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SwitchError(f"读取登录文件失败：{exc}") from exc


def _atomic_write_private(path: str, data: bytes) -> None:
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
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _compare_replace(path: str, expected: bytes | None, content: bytes) -> None:
    current = _read_bytes(path)
    if current != expected:
        raise SwitchError("登录信息在切换期间已被修改，请重试")
    try:
        _atomic_write_private(path, content)
    except OSError as exc:
        raise SwitchError(f"写入登录信息失败：{exc}") from exc


@contextlib.contextmanager
def _cross_process_switch_lock(platform: str):
    """按平台串行化跨进程切号，避免两个 TokenDeck 实例基于旧凭据同时提交。"""
    lock_path = os.path.abspath(f"{store.DB_PATH}.switch-{platform}.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        # Windows 的 msvcrt.locking 需要锁定文件内的 1 个字节，空文件先补一个字节。
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        deadline = time.monotonic() + _SWITCH_FILE_LOCK_TIMEOUT
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise SwitchError("账号库正被其他进程切换占用，请稍后重试")
                time.sleep(0.05)
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _relaunch_if(stopped: bool, app_path: str | None) -> None:
    if stopped and app_path:
        try:
            apps._open_external(app_path, as_app=True)
        except Exception:
            pass


def _prune_auth_backups(platform: str, keep: int = 5) -> None:
    base = backup_base_dir()
    prefix = f"wb-auth-{platform}-"
    if not os.path.isdir(base):
        return
    try:
        items = [os.path.join(base, name) for name in os.listdir(base)
                 if name.startswith(prefix) and os.path.isdir(os.path.join(base, name))]
    except OSError:
        return
    items.sort(key=lambda p: (os.path.getmtime(p), os.path.basename(p)), reverse=True)
    for old in items[max(1, keep):]:
        try:
            shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass


def _backup_switch(platform: str, auth_path: str, existing: bytes | None,
                   marker_before: bytes | None, account: dict, source_uid: str) -> str:
    try:
        ts = time.strftime("%Y%m%d-%H%M%S")
        root = os.path.join(
            backup_base_dir(),
            f"wb-auth-{platform}-{ts}-{time.time_ns() % 1_000_000:06d}",
        )
        os.makedirs(root, exist_ok=True)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        if existing is not None:
            _atomic_write_private(os.path.join(root, os.path.basename(auth_path)), existing)
        if marker_before is not None:
            _atomic_write_private(
                os.path.join(root, os.path.basename(auth_path) + ".logged-out"), marker_before)
        meta = {
            "platform": platform,
            "account_id": str(account.get("id") or ""),
            "target_uid": _text(account.get("uid")),
            "source_uid": source_uid,
            "at": int(time.time()),
        }
        _atomic_write_private(
            os.path.join(root, "meta.json"),
            json.dumps(meta, ensure_ascii=False).encode("utf-8"),
        )
        _prune_auth_backups(platform)
        return root
    except Exception as exc:
        raise SwitchError(f"备份当前 WorkBuddy 登录信息失败，已停止切换：{exc}") from exc


def _save_local_snapshot(platform: str, item: dict) -> bool:
    """把仅存在于客户端本机登录态里的账号保存或更新到本工具账号库。"""
    uid = _text(item.get("uid"))
    eid = _text(item.get("enterprise_id"))
    token = _text(item.get("access_token"))
    if not uid or not token:
        return False
    try:
        conn = store.connect()
        try:
            rows = store.imported_accounts(conn, platform)
            existing = wb.find_matching_account(
                rows, uid, eid, dedupe_key=wb.identity_dedupe_key(uid, eid))
            refresh = _text(item.get("refresh_token"))
            exp = int(item.get("expires_at") or 0)
            rexp = int(item.get("refresh_expires_at") or 0)
            token_type = _text(item.get("token_type")) or "Bearer"
            domain = _text(item.get("domain"))
            if existing:
                extra = existing.get("extra") if isinstance(existing.get("extra"), dict) else {}
                old_eid = _text(existing.get("enterprise_id") or extra.get("enterprise_id"))
                item_eid = _text(item.get("enterprise_id"))
                # 同一 UID 可能对应不同企业租户；租户不一致时不能用本机另一租户的凭据覆盖。
                if old_eid and item_eid and old_eid != item_eid:
                    return False
                old_tok = _text(existing.get("access_token"))
                old_ref = _text(existing.get("refresh_token"))
                old_exp = int(existing.get("expires_at") or 0)
                if old_tok == token and (not refresh or old_ref == refresh):
                    return False
                if old_exp and exp and exp < old_exp:
                    return False
                payload = {
                    "access_token": token,
                    "token_type": token_type,
                    "expires_at": exp,
                    "domain": domain,
                }
                if refresh:
                    payload["refresh_token"] = refresh
                    if rexp:
                        payload["refresh_expires_at"] = rexp
                extra_patch = {}
                for key in ("enterprise_id", "enterprise_name", "profile_type",
                            "plan_type", "payment_type"):
                    value = _text(item.get(key))
                    if value:
                        extra_patch[key] = value
                extra_patch["reauth_required"] = False
                extra_patch["quota_error"] = ""
                extra_patch["quota_error_message"] = ""
                last_refresh = int(item.get("last_refresh_time") or 0)
                if last_refresh:
                    extra_patch["last_refresh_time"] = last_refresh
                for rk in ("auth_raw", "profile_raw"):
                    if isinstance(item.get(rk), dict):
                        extra_patch[rk] = copy.deepcopy(item[rk])
                if extra_patch:
                    payload["extra"] = extra_patch
                return bool(store.update_imported_token(
                    conn, platform, payload,
                    dedupe_key=str(existing.get("dedupe_key") or wb.identity_dedupe_key(uid, eid)),
                    account_id=str(existing.get("account_id") or "")))
            extra = {
                "source": "local_snapshot",
                "domain": domain,
                "profile_type": _text(item.get("profile_type")),
                "plan_type": _text(item.get("plan_type")),
                "payment_type": _text(item.get("payment_type")),
                "enterprise_id": _text(item.get("enterprise_id")),
                "enterprise_name": _text(item.get("enterprise_name")),
                "last_refresh_time": int(item.get("last_refresh_time") or 0),
                "refresh_expires_at": rexp,
            }
            for rk in ("auth_raw", "profile_raw"):
                if isinstance(item.get(rk), dict):
                    extra[rk] = copy.deepcopy(item[rk])
            store.save_imported_account(conn, platform, {
                "dedupe_key": wb.identity_dedupe_key(uid, eid),
                "account_id": str(item.get("id") or wb.local_account_id(platform, uid, eid)),
                "uid": uid,
                "name": str(item.get("name") or uid),
                "email": _text(item.get("email")),
                "access_token": token,
                "refresh_token": refresh,
                "token_type": token_type,
                "expires_at": exp,
                "refresh_expires_at": rexp,
                "extra": extra,
            })
            return True
        finally:
            conn.close()
    except Exception:
        return False


def _snapshot_source_account(platform: str, uid: str = "", enterprise_id: str = "") -> bool:
    """切换前把仅存在于客户端当前登录文件里的来源账号保存到本工具账号库。"""
    try:
        local = wb._local_client_accounts(platform, force=True)
    except Exception:
        local = []
    if not local:
        return False
    want = (str(uid or "").strip(), str(enterprise_id or "").strip())
    if want[0]:
        chosen = next((a for a in local if wb.account_identity(a) == want), None)
    else:
        chosen = local[0]
    if chosen is None:
        return False
    return _save_local_snapshot(platform, chosen)


def _extract_identity_tokens(data, platform: str) -> tuple[str, str, str, str]:
    if not isinstance(data, dict):
        return "", "", "", ""
    try:
        fields = wb._desktop_auth_fields(data, platform=platform)
        uid = _safe_uid(fields.get("uid"))
        eid = _safe_uid(fields.get("enterprise_id")) if fields.get("enterprise_id") else ""
        access = _text(fields.get("access_token"))
        refresh = _text(fields.get("refresh_token"))
        if access:
            return uid, eid, access, refresh
    except Exception:
        pass
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    auth = data.get("auth") if isinstance(data.get("auth"), dict) else {}
    uid = _safe_uid(account.get("uid") or data.get("uid"))
    eid = _safe_uid(account.get("enterpriseId") or account.get("enterprise_id"))
    access = _text(auth.get("accessToken") or auth.get("access_token")
                   or data.get("accessToken") or data.get("access_token")
                   or data.get("token"))
    refresh = _text(auth.get("refreshToken") or auth.get("refresh_token")
                    or data.get("refreshToken") or data.get("refresh_token"))
    return uid, eid, _normalize_token(access), refresh


def _extract_identity(data, platform: str) -> tuple[str, str]:
    uid, eid, _access, _refresh = _extract_identity_tokens(data, platform)
    return uid, eid


def _read_current_session(auth_path: str, platform: str) -> dict | None:
    """读取客户端当前完整登录会话（已解密），用于保存原始会话字段快照。"""
    try:
        raw = _read_bytes(auth_path)
    except SwitchError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if wb_desktop_crypto.has_encrypted_marker(data):
        decoded = wb_desktop_crypto.decode_session(
            data, international=(platform == "workbuddy_ai"))
        if not isinstance(decoded, dict):
            return None
        data = decoded
    return data


def _read_current_identity(auth_path: str, platform: str) -> tuple[str, str, str, str]:
    """读取客户端当前登录文件中的 uid / 企业标识 / 令牌（兼容加密字段与旧版布局）。"""
    try:
        raw = _read_bytes(auth_path)
    except SwitchError:
        return "", "", "", ""
    if raw is None:
        return "", "", "", ""
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return "", "", "", ""
    if not isinstance(data, dict):
        return "", "", "", ""
    if wb_desktop_crypto.has_encrypted_marker(data):
        decoded = wb_desktop_crypto.decode_session(
            data, international=(platform == "workbuddy_ai"))
        if not isinstance(decoded, dict):
            return "", "", "", ""
        data = decoded
    return _extract_identity_tokens(data, platform)


def _switch_backup_path(auth_path: str) -> str:
    """官方/历史切号备份文件（workbuddy-desktop.info -> workbuddy-desktop.info.bak）。"""
    return auth_path + ".bak"


def _switch_identity_meta_key(platform: str, auth_path: str) -> str:
    return f"wb_switch_identity:{platform}:{os.path.basename(auth_path)}"


def _remember_switch_identity(platform: str, auth_path: str, uid: str, enterprise_id: str) -> None:
    """记录最近一次成功切号身份，供掉线（.logged-out + 主文件缺失）时识别迁移源。"""
    if not uid and not enterprise_id:
        return
    old_backup_sha = ""
    try:
        backup = _read_bytes(_switch_backup_path(auth_path))
        if backup is not None:
            old_backup_sha = hashlib.sha256(backup).hexdigest()
    except Exception:
        old_backup_sha = ""
    try:
        conn = store.connect()
        try:
            store.meta_set(conn, _switch_identity_meta_key(platform, auth_path),
                           json.dumps({"uid": uid, "enterprise_id": enterprise_id,
                                       "old_backup_sha256": old_backup_sha},
                                      ensure_ascii=False))
        finally:
            conn.close()
    except Exception:
        pass


def _bind_default_instance(platform: str, account_id: str) -> str:
    """切号后记录默认实例绑定的账号（对齐 Cockpit ``update_default_settings``）。

    仅对支持多实例的平台生效（`workbuddy_ai` 没有实例配置）；返回警告文本，
    无警告返回空串。失败不影响切号结果。
    """
    acc_id = str(account_id or "").strip()
    if not acc_id:
        return ""
    try:
        from . import instances
        instances.bind_default_account(platform, acc_id)
    except Exception as exc:
        return f"更新默认实例绑定账号失败：{exc}"
    return ""


def _read_remembered_switch_identity(platform: str, auth_path: str) -> dict:
    try:
        conn = store.connect()
        try:
            raw = store.meta_get(conn, _switch_identity_meta_key(platform, auth_path))
        finally:
            conn.close()
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_switch_source_identity(platform: str, auth_path: str) -> tuple[str, str, str, str]:
    """读取切号前的来源身份（即使存在 .logged-out 标记或主文件已消失）。

    对齐 Cockpit ``import_switch_source_from_auth_file``：
    - 主登录文件存在时仍读取其中的 uid/enterprise（401 掉线后本地会话迁移不能整段跳过）；
    - 主文件缺失且存在 .logged-out 时，回退到 ``.info.bak``；若该备份就是上次切号前
      留下的旧备份，则以记录的上次切号身份为准，避免把旧备份误认成新的登录来源。
    """
    if os.path.exists(auth_path):
        return _read_current_identity(auth_path, platform)
    marker_path = auth_path + ".logged-out"
    if not os.path.exists(marker_path):
        return "", "", "", ""
    prior = _read_remembered_switch_identity(platform, auth_path)
    backup_path = _switch_backup_path(auth_path)
    if os.path.exists(backup_path):
        try:
            raw = _read_bytes(backup_path)
        except SwitchError:
            raw = None
        if raw is not None:
            digest = hashlib.sha256(raw).hexdigest()
            if _text(prior.get("old_backup_sha256")) == digest and (prior.get("uid") or prior.get("enterprise_id")):
                uid = _safe_uid(prior.get("uid"))
                eid = _safe_uid(prior.get("enterprise_id")) if prior.get("enterprise_id") else ""
                return uid, eid, "", ""
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = None
            if isinstance(data, dict):
                if wb_desktop_crypto.has_encrypted_marker(data):
                    decoded = wb_desktop_crypto.decode_session(
                        data, international=(platform == "workbuddy_ai"))
                    data = decoded if isinstance(decoded, dict) else None
                if isinstance(data, dict):
                    uid, eid, access, refresh = _extract_identity_tokens(data, platform)
                    if uid or eid:
                        return uid, eid, access, refresh
    if prior.get("uid") or prior.get("enterprise_id"):
        uid = _safe_uid(prior.get("uid"))
        eid = _safe_uid(prior.get("enterprise_id")) if prior.get("enterprise_id") else ""
        return uid, eid, "", ""
    return "", "", "", ""


def _resolve_app_path(platform: str, override: str | None) -> str | None:
    return apps._usable_override(override) or apps.detect_app(platform, force=True)


def _process_entries() -> list[tuple[int, str, str]]:
    if os.name == "nt":
        script = ("Get-CimInstance Win32_Process | "
                  "Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        entries: list[tuple[int, str, str]] = []
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True, text=True, timeout=8, creationflags=creationflags,
            )
            data = json.loads(proc.stdout or "[]")
        except Exception:
            data = []
        if isinstance(data, dict):
            data = [data]
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("ProcessId") or 0)
            except (TypeError, ValueError):
                continue
            if pid > 0:
                entries.append((pid, str(item.get("ExecutablePath") or ""),
                                str(item.get("CommandLine") or "")))
        if entries:
            return entries
        # PowerShell 不可用时退回 tasklist（只有映像名与 PID，仍可按进程名匹配）
        try:
            proc = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=8, creationflags=creationflags,
            )
            for row in csv.reader(io.StringIO(proc.stdout or "")):
                if len(row) < 2:
                    continue
                try:
                    pid = int(str(row[1]).strip())
                except ValueError:
                    continue
                if pid > 0:
                    entries.append((pid, str(row[0]).strip(), ""))
        except Exception:
            pass
        return entries
    try:
        proc = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True,
                              text=True, timeout=4)
    except Exception:
        return []
    out = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        out.append((pid, "", parts[1]))
    return out


def _find_running_pids(app_path: str | None, platform: str = "") -> list[int]:
    if not app_path:
        return []
    abs_path = os.path.abspath(app_path)
    real_path = os.path.realpath(app_path) if os.path.exists(app_path) else abs_path
    needles = {p.lower().rstrip("/\\") for p in (abs_path, real_path) if p}
    pids: list[int] = []
    if os.name == "nt":
        exe = os.path.normcase(abs_path).lower()
        base_dir = os.path.dirname(exe).rstrip("\\/") + os.sep
        is_exe = exe.endswith(".exe")
        exe_names: set[str] = set()
        if is_exe:
            exe_names.add(os.path.basename(exe))
        elif platform == "workbuddy":
            exe_names.update(("workbuddy.exe", "workbuddy-app.exe"))
        elif platform == "workbuddy_ai":
            exe_names.update(("workbuddyai.exe", "workbuddyai-app.exe"))
        elif platform == "minimaxcode":
            exe_names.update(("minimax code.exe", "minimaxcode.exe"))
        elif platform == "codebuddy_cn":
            exe_names.update(("codebuddycn.exe", "workbuddy code cn.exe"))
        elif platform == "codebuddy":
            exe_names.update(("codebuddy.exe",))
        elif platform == "trae_cn":
            exe_names.update(("trae cn.exe",))
        for pid, exe_path, cmdline in _process_entries():
            low_exe = os.path.normcase(exe_path).lower()
            low_cmd = cmdline.lower()
            if not low_exe and not low_cmd:
                continue
            if "--type=" in low_cmd or "crashpad" in low_exe or "helper" in os.path.basename(low_exe):
                continue
            first = low_cmd.strip().strip('"').split()[0].strip('"') if low_cmd.strip() else ""
            exe_base = os.path.basename(low_exe)
            first_base = os.path.basename(first) if first else ""
            if (is_exe and (low_exe == exe or (base_dir and low_exe.startswith(base_dir))
                            or first == exe)) or exe_base in exe_names or first_base in exe_names:
                pids.append(pid)
        return pids
    for pid, _exe_path, cmdline in _process_entries():
        low = cmdline.lower()
        if not any(needle and (needle + "/" in low or needle in low) for needle in needles):
            continue
        if ("/contents/frameworks/" in low or " --type=" in low or "crashpad" in low
                or "electron_browser_workbuddy_storage" in low):
            continue
        first = low.split()[0].strip('"') if low.split() else ""
        if "helper" in os.path.basename(first):
            continue
        pids.append(pid)
    return pids


def _pid_alive(pid: int) -> bool:
    return proc_utils.pid_alive(pid)


def _wait_pids_gone(pids: list[int], timeout: float) -> list[int]:
    deadline = time.time() + max(0.0, timeout)
    while True:
        remaining = [pid for pid in pids if _pid_alive(pid)]
        if not remaining or time.time() >= deadline:
            return remaining
        time.sleep(0.15)


def _terminate_pids(pids: list[int], timeout: float = 10.0) -> None:
    if not pids:
        return
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        for pid in pids:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=5, creationflags=creationflags)
            except Exception:
                pass
        remaining = _wait_pids_gone(pids, timeout)
        if remaining:
            for pid in remaining:
                try:
                    subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=5, creationflags=creationflags)
                except Exception:
                    pass
            remaining = _wait_pids_gone(pids, 2.0)
    else:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
        remaining = _wait_pids_gone(pids, timeout)
        if remaining:
            for pid in remaining:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            remaining = _wait_pids_gone(pids, 2.0)
    if remaining:
        raise SwitchError("无法关闭目标客户端，请手动退出后重试")


def _stop_client(platform: str, app_path: str | None) -> bool:
    if not app_path:
        return False
    pids = _find_running_pids(app_path, platform)
    if not pids:
        return False
    _terminate_pids(pids, timeout=10.0)
    return True


def _migrate_account_identity(platform: str, old_id, new_id) -> None:
    """切换导致当前账号卡片 ID 变化时，迁移备注 / 标签 / 缓存额度 / 签到状态。"""
    old = _text(old_id)
    new = _text(new_id)
    if not old or not new or old == new:
        return
    try:
        conn = store.connect()
        try:
            store.migrate_account_identity(conn, platform, old, new)
        finally:
            conn.close()
    except Exception:
        pass


def _find_imported_account_id(platform: str, uid: str, enterprise_id: str = "") -> str:
    if not uid:
        return ""
    try:
        conn = store.connect()
        try:
            row = wb.find_matching_account(
                store.imported_accounts(conn, platform), uid,
                str(enterprise_id or "").strip())
            if row:
                return _text(row.get("account_id"))
        finally:
            conn.close()
    except Exception:
        pass
    return ""


def _launch_client(app_path: str) -> tuple[bool, str]:
    try:
        apps._open_external(app_path, as_app=True)
        return True, ""
    except Exception as exc:
        return False, f"启动客户端失败：{exc}"


def _rollback_switch(auth_path: str, marker_path: str, existing: bytes | None,
                     marker_before: bytes | None, written_content: bytes) -> bool:
    ok = True
    try:
        current = _read_bytes(auth_path)
        if current == written_content:
            if existing is None:
                try:
                    os.remove(auth_path)
                except FileNotFoundError:
                    pass
            else:
                _atomic_write_private(auth_path, existing)
        elif current != existing:
            ok = False
    except Exception:
        ok = False
    try:
        current_marker = _read_bytes(marker_path)
        if marker_before is not None:
            if current_marker != marker_before:
                _atomic_write_private(marker_path, marker_before)
    except Exception:
        ok = False
    return ok


def _session_sync_summary(result, target_uid: str) -> dict:
    if not isinstance(result, dict):
        return {}
    return {
        "ok": bool(result.get("ok", True)),
        "changed": bool(result.get("changed")),
        "moved_total": int(result.get("moved_total") or 0),
        "from": result.get("from") or [],
        "to": result.get("to") or target_uid,
        "backup": result.get("backup") or "",
    }


def switch_account(platform: str, account_id: str, *, app_override: str | None = None,
                   launch: bool = True, stop_client: bool = True,
                   config_dir: str | None = None,
                   sync_sessions: bool = True) -> dict:
    """把本工具账号库中的目标 WorkBuddy 账号写入本机客户端并重启客户端。"""
    plat = _text(platform)
    if plat not in SWITCH_PLATFORMS:
        if plat in wb.SUPPORTED:
            return {"ok": False, "error": "当前仅支持 WorkBuddy 国内版 / WorkBuddy 国际版直接切号，WorkBuddy Code 请在客户端内切换"}
        return {"ok": False, "error": "该平台不支持切换账号"}
    if not _SWITCH_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "正在切换 WorkBuddy 账号，请稍后重试"}
    try:
        with _cross_process_switch_lock(plat):
            return _switch_locked(plat, account_id, app_override=app_override,
                                  launch=launch, stop_client=stop_client,
                                  config_dir=config_dir, sync_sessions=sync_sessions)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        _SWITCH_LOCK.release()


def _switch_locked(platform: str, account_id: str, *, app_override: str | None,
                   launch: bool, stop_client: bool,
                   config_dir: str | None = None,
                   sync_sessions: bool = True) -> dict:
    acc_id = _text(account_id)
    if not acc_id:
        return {"ok": False, "error": "缺少账号 ID"}
    account = wb.find_account(platform, acc_id, force=True)
    if not account:
        return {"ok": False, "error": "未找到该账号的登录凭据，请刷新账号列表后重试"}
    uid = _safe_uid(account.get("uid"))
    if not uid:
        return {"ok": False, "error": "目标账号缺少有效 UID，请刷新账号列表或重新登录后重试"}
    raw_enterprise = _text(account.get("enterprise_id"))
    if raw_enterprise and not _safe_uid(raw_enterprise):
        return {"ok": False, "error": "目标账号的企业标识无效，无法切换"}

    try:
        wb._ensure_token(platform, account)
    except Exception as exc:
        return {"ok": False, "error": f"刷新目标账号登录凭据失败：{exc}"}
    reason = _reauth_block_reason(account)
    if reason:
        return {"ok": False, "error": f"目标账号登录凭据已失效，请先重新登录或重新授权后再切换（{reason}）"}
    if not _text(account.get("access_token")):
        return {"ok": False, "error": "目标账号缺少可用的 access_token，请先重新登录"}

    try:
        auth_path = _auth_path(platform, config_dir)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    marker_path = auth_path + ".logged-out"

    if not os.path.exists(marker_path):
        try:
            current_uid, current_eid, current_access, _current_refresh = _read_current_identity(auth_path, platform)
        except Exception:
            current_uid, current_eid, current_access = "", "", ""
        # 同一 UID 可能同时拥有个人与企业租户身份，必须连同企业标识一起判断；
        # 同时比较 access_token，避免同账号续期后仍误判为已是当前而跳过写入。
        if (current_uid and current_uid == uid and current_eid == raw_enterprise
                and _normalize_token(current_access) == _normalize_token(account.get("access_token"))):
            try:
                cur_session = _read_current_session(auth_path, platform)
                if cur_session:
                    wb.save_account_raw_snapshot(
                        platform, account, cur_session,
                        cur_session.get("account") if isinstance(cur_session.get("account"), dict) else None)
            except Exception:
                pass
            if config_dir is None:
                _bind_default_instance(platform, account.get("id") or acc_id)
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
                "ok": True, "platform": platform, "account_id": account.get("id") or acc_id,
                "uid": uid, "name": account.get("name") or uid,
                "already_current": True,
                "message": f"当前已是「{account.get('name') or uid}」",
            }

    app_path = _resolve_app_path(platform, app_override)
    stopped = False
    if stop_client and app_path:
        try:
            stopped = _stop_client(platform, app_path)
        except SwitchError as exc:
            return {"ok": False, "error": str(exc)}

    def _abort(message: str, backup: str = "", extra: dict | None = None) -> dict:
        _relaunch_if(stopped, app_path)
        data = {"ok": False, "error": message}
        if backup:
            data["backup"] = backup
        if extra:
            data.update(extra)
        return data

    wb.clear_cache(platform)
    try:
        existing = _read_bytes(auth_path)
        marker_before = _read_bytes(marker_path)
    except SwitchError as exc:
        return _abort(str(exc))
    existing_json = None
    if existing is not None:
        try:
            existing_json = json.loads(existing.decode("utf-8"))
        except Exception as exc:
            return _abort(f"现有 WorkBuddy 登录信息不是有效 JSON，已停止覆盖：{exc}")
        if not isinstance(existing_json, dict):
            return _abort("现有 WorkBuddy 登录信息格式不受支持，已停止覆盖")

    encrypt = (
        (existing_json is not None and wb_desktop_crypto.has_encrypted_marker(existing_json))
        or wb_desktop_crypto.has_encrypted_marker(account.get("auth_raw"))
        or wb_desktop_crypto.has_encrypted_marker(account.get("profile_raw"))
    )
    raw_auth_template = account.get("auth_raw") if isinstance(account.get("auth_raw"), dict) else None
    decoded_existing = existing_json
    if existing_json is not None and wb_desktop_crypto.has_encrypted_marker(existing_json):
        bad_paths = _unknown_encrypted_paths(existing_json, platform)
        if bad_paths:
            return _abort("现有登录信息包含不受支持的加密字段，已停止覆盖，请更新官方客户端或本工具后重试")
        decoded_existing = wb_desktop_crypto.decode_session(
            existing_json, international=(platform == "workbuddy_ai"))
        if not isinstance(decoded_existing, dict):
            return _abort("无法解密现有 WorkBuddy 登录信息，请确认已安装并登录官方客户端后重试")
        if wb_desktop_crypto.has_encrypted_marker(decoded_existing):
            return _abort("现有登录信息包含无法识别的加密字段，已停止覆盖")

    def _prepare_login_content(target_account: dict):
        decoded = _decode_account_copy(target_account, platform)
        now_ms = int(time.time() * 1000)
        # WorkBuddy 国际版对齐 Cockpit workbuddy_ai_account::switch：直接用目标账号保存的
        # 完整会话作为基础布局，不与来源登录文件混合。
        base_for_build = decoded_existing
        if platform == "workbuddy_ai":
            target_raw = decoded.get("auth_raw")
            if isinstance(target_raw, dict) and isinstance(target_raw.get("auth"), dict):
                base_for_build = None
        try:
            session = build_client_auth_session(
                decoded, base_for_build, platform=platform, now_ms=now_ms)
        except Exception as exc:
            raise SwitchError(f"构建 WorkBuddy 登录信息失败：{exc}") from exc
        if encrypt:
            try:
                if platform == "workbuddy_ai":
                    out = wb_desktop_crypto.encode_for_edition(session, True)
                else:
                    template = existing_json if existing_json is not None else raw_auth_template
                    out = wb_desktop_crypto.encode_session(session, template=template)
            except Exception as exc:
                raise SwitchError(f"写入加密登录信息失败：{exc}") from exc
        else:
            out = session
        try:
            _verify_session_object(out, decoded, platform)
            encoded = json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8")
        except SwitchError:
            raise
        except Exception as exc:
            raise SwitchError(f"构建 WorkBuddy 登录信息失败：{exc}") from exc
        return decoded, session, encoded

    try:
        decoded_account, session_obj, content = _prepare_login_content(account)
    except SwitchError as exc:
        return _abort(str(exc))

    try:
        source_uid, source_eid, _source_access, _source_refresh = _read_switch_source_identity(
            platform, auth_path)
    except Exception:
        source_uid, source_eid = _extract_identity(decoded_existing, platform)
    warnings: list[str] = []
    if (config_dir is None and marker_before is None and source_uid
            and (source_uid, source_eid) != (uid, raw_enterprise)):
        try:
            _snapshot_source_account(platform, source_uid, source_eid)
        except Exception:
            pass

    try:
        backup_dir = _backup_switch(
            platform, auth_path, existing, marker_before, decoded_account, source_uid)
    except SwitchError as exc:
        return _abort(str(exc))
    # 登录文件与后续会话迁移共用一份持久 journal，进程崩溃后仍可恢复原登录态。
    try:
        switch_journal = wb_session_sync.begin_switch_journal(
            platform, [auth_path, marker_path])
    except Exception as exc:
        return _abort(f"创建切号事务日志失败：{exc}", backup_dir)
    # 提交前重新读取目标账号；其他进程/后台刷新可能已经轮换凭据，必须用最新令牌重新准备。
    try:
        latest = wb.find_account(platform, acc_id, force=True)
    except Exception as exc:
        switch_journal.rollback()
        return _abort(f"复核目标账号登录凭据失败：{exc}", backup_dir)
    if not latest:
        switch_journal.rollback()
        return _abort("目标账号在切换期间已被删除，请刷新账号列表后重试", backup_dir)
    latest_uid = _safe_uid(latest.get("uid"))
    latest_eid = _text(latest.get("enterprise_id"))
    if latest_uid != uid or latest_eid != raw_enterprise:
        switch_journal.rollback()
        return _abort("目标账号身份在切换期间发生变化，请重新选择账号", backup_dir)
    reason = _reauth_block_reason(latest)
    if reason:
        switch_journal.rollback()
        return _abort(f"目标账号在切换期间登录凭据已失效（{reason}），请重新登录或重新授权后再切换", backup_dir)

    if _credential_fingerprint(latest) != _credential_fingerprint(account):
        try:
            wb._ensure_token(platform, latest)
        except Exception as exc:
            switch_journal.rollback()
            return _abort(f"刷新最新目标账号登录凭据失败：{exc}", backup_dir)
        reason = _reauth_block_reason(latest)
        if reason or not _text(latest.get("access_token")):
            switch_journal.rollback()
            return _abort("目标账号最新登录凭据已失效或缺少 access_token，请先重新登录后再切换", backup_dir)
        try:
            decoded_account, session_obj, content = _prepare_login_content(latest)
        except SwitchError as exc:
            switch_journal.rollback()
            return _abort(str(exc), backup_dir)
        account = latest
    try:
        _compare_replace(auth_path, existing, content)
    except SwitchError as exc:
        switch_journal.rollback()
        return _abort(str(exc), backup_dir)

    try:
        if marker_before is not None:
            current_marker = _read_bytes(marker_path)
            if current_marker != marker_before:
                raise SwitchError("WorkBuddy 登出标记在切换期间发生变化，请重试")
            try:
                os.remove(marker_path)
            except FileNotFoundError:
                pass
        elif os.path.exists(marker_path):
            raise SwitchError("登录状态在切换期间发生变化，请重试")
        written = _read_bytes(auth_path)
        if written != content:
            raise SwitchError("写入 WorkBuddy 登录信息后校验失败")
        written_obj = json.loads(written.decode("utf-8"))
        _verify_session_object(written_obj, decoded_account, platform)
        if os.path.exists(marker_path):
            raise SwitchError("清理 WorkBuddy 登出标记失败")
    except Exception as exc:
        rollback_ok = switch_journal.rollback()
        message = str(exc) if isinstance(exc, SwitchError) else f"校验 WorkBuddy 登录信息失败：{exc}"
        if not rollback_ok:
            message += "；恢复原登录信息失败，请从备份恢复"
        return _abort(message, backup_dir)

    # 登录文件已成功切换后再迁移本地会话：写入失败（例如并发修改）时不会出现
    # 会话已迁移、登录态却仍是原账号的不一致状态。
    session_sync = None
    if sync_sessions:
        try:
            with wb_session_sync.activate_backup(switch_journal):
                session_sync = wb_session_sync.sync_after_switch(
                    platform, uid, source_uid,
                    target_enterprise_id=raw_enterprise, source_enterprise_id=source_eid,
                    config_dir=config_dir)
        except Exception as exc:
            session_sync = {"ok": False, "error": str(exc)}
    if session_sync is not None and (
            not isinstance(session_sync, dict) or not session_sync.get("ok")):
        err = (session_sync or {}).get("error") if isinstance(session_sync, dict) else "未知错误"
        rollback_ok = switch_journal.rollback()
        message = f"切换已中止：本地会话同步失败：{err or '未知错误'}"
        if not rollback_ok:
            message += "；恢复原登录信息失败，请从备份恢复"
        return _abort(message, backup_dir)
    switch_journal.commit()

    wb.clear_cache(platform)
    _remember_switch_identity(platform, auth_path, uid, raw_enterprise)
    try:
        wb.save_account_raw_snapshot(
            platform, account, session_obj,
            session_obj.get("account") if isinstance(session_obj.get("account"), dict) else None,
        )
    except Exception:
        pass
    try:
        report.clear_current_accounts_cache()
    except Exception:
        pass
    try:
        sessions._ACCT_CACHE.pop(platform, None)
    except Exception:
        pass
    # 当前账号切换后本地只读账号会使用 <platform>_local_<uid> 的 ID；把原库内
    # 导入 ID 的备注/标签/额度缓存/签到状态迁移过去，避免切号后卡片信息丢失。
    try:
        target_local_id = wb.local_account_id(platform, uid, raw_enterprise)
        _migrate_account_identity(platform, account.get("id"), target_local_id)
        if source_uid and (source_uid, source_eid) != (uid, raw_enterprise):
            source_old_id = wb.local_account_id(platform, source_uid, source_eid)
            source_future_id = _find_imported_account_id(platform, source_uid, source_eid)
            if source_future_id and source_future_id != source_old_id:
                _migrate_account_identity(platform, source_old_id, source_future_id)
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
    if config_dir is None:
        bind_warning = _bind_default_instance(platform, account.get("id") or acc_id)
        if bind_warning:
            warnings.append(bind_warning)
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
            launched, launch_warning = _launch_client(app_path)
            if launch_warning:
                warnings.append(launch_warning)
        else:
            warnings.append("未检测到本机客户端应用，已写入登录信息但未自动启动客户端")
    name = str(account.get("name") or uid)
    if launched:
        message = f"已切换到「{name}」并重启客户端"
    elif launch:
        message = f"已切换到「{name}」"
    else:
        message = f"已切换到「{name}」"
    result = {
        "ok": True,
        "platform": platform,
        "account_id": account.get("id") or acc_id,
        "uid": uid,
        "name": name,
        "already_current": False,
        "stopped": stopped,
        "launched": launched,
        "backup": backup_dir,
        "session_sync": _session_sync_summary(session_sync, uid),
        "warning": "；".join(warnings),
        "message": message,
    }
    return result

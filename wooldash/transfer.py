"""账号导入 / 导出：支持从本机 Cockpit Tools 直接导入（解密其本地账号文件）与 JSON 互导。

设计要点（对齐 cockpit-tools 的导入导出体验）：
- 只读 `~/.cockpit_tools/`，绝不修改 Cockpit 的文件。
- 从 Cockpit 导入 TRAE 账号时，用本机 `secure-account-storage.key` 解开
  AES-256-GCM 信封，拿到 access_token / refresh_token / 设备信息。
- 去重：按平台 + uid（JWT 里的用户 id）归并；同账号出现多条时，按「登录态有效性」
  打分取最有效的一条（令牌未过期 > 有刷新令牌 > 访问令牌到期时间更晚 > 刷新令牌到期更晚 > 最近使用）。
- 本地已有同 uid 账号时：如果导入的登录态更有效（或本地已失效），更新登录态；
  否则保留本地原有的更有效登录态，不重复建卡。
"""
from __future__ import annotations

import base64
import copy
import glob
import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime

from . import accounts, aesgcm, store, trae

COCKPIT_DIR = os.path.expanduser("~/.cockpit_tools")
TRAE_DIR = os.path.join(COCKPIT_DIR, "trae_accounts")
KEY_FILE = os.path.join(COCKPIT_DIR, "secure-account-storage.key")
EXPORT_DIR = os.path.expanduser("~/Downloads/TokenDeck 导出")
SECRET_FIELDS = ("access_token", "refresh_token", "device_key", "access_key", "secret_key", "security_token", "login_context")
_CACHE: dict[str, tuple] = {}


# ---------------- 基础工具 ----------------

def _cred_text(v) -> str:
    """清理导入凭据文本：去掉首尾空白，过滤界面脱敏占位串（••••）。"""
    t = str(v or "").strip()
    return "" if not t or t.startswith("•") else t

def _jwt_claims(token: str | None) -> dict:
    if not token or token.count(".") != 2:
        return {}
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        data = json.loads(base64.urlsafe_b64decode(seg))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _jwt_exp(token: str | None) -> int:
    try:
        return int(_jwt_claims(token).get("exp") or 0)
    except (TypeError, ValueError):
        return 0


def _read_key() -> str | None:
    try:
        with open(KEY_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _normalize_ms(value) -> int:
    """统一成秒级时间戳（cockpit 里有的字段是毫秒）。"""
    try:
        v = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if v > 10 ** 12:
        return v // 1000
    return v


def _normalize_ts(value) -> int:
    if isinstance(value, str) and value.strip() and not value.strip().isdigit():
        return int(trae._parse_iso_ts(value) or 0)
    return _normalize_ms(value)


def _effective_score(c: dict, now: int):
    """登录态有效性评分：令牌未过期 > 可刷新 > 访问令牌到期更晚 > 刷新令牌到期更晚 > 最近使用。"""
    live = 1 if (c.get("access_token") and (c.get("expires_at") or 0) > now) else 0
    refreshable = 1 if c.get("refresh_token") else 0
    return (live, refreshable, int(c.get("expires_at") or 0), int(c.get("refresh_expires_at") or 0),
            int(c.get("last_used") or 0))


def _trae_platform_from_record(payload, raw, default: str = "trae_cn") -> str:
    """仅接收 TRAE 国内版记录；历史上的 SOLO 与国际版记录返回空串并跳过。"""
    default = default if default in trae.PLATFORMS else trae.PLATFORM
    if isinstance(payload, dict):
        for key in ("platform", "platformId", "platform_id", "provider_key"):
            v = str(payload.get(key) or "").strip().lower().replace("-", "_")
            if v in trae.PLATFORMS:
                return v
            if v in trae.LEGACY_PLATFORMS:
                return ""
    if isinstance(raw, dict):
        for key in ("platformId", "platform_id", "platform", "provider_key"):
            v = str(raw.get(key) or "").strip().lower().replace("-", "_")
            if v in trae.PLATFORMS:
                return v
            if v in trae.LEGACY_PLATFORMS:
                return ""
        plat_meta = raw.get("platform") if isinstance(raw.get("platform"), dict) else {}
        v = str(plat_meta.get("platformId") or plat_meta.get("platform_id") or "").strip().lower().replace("-", "_")
        if v in trae.PLATFORMS:
            return v
        if v in trae.LEGACY_PLATFORMS:
            return ""
    raw_obj = raw if isinstance(raw, dict) else {}
    cid = ""
    for key in ("authClientId", "clientId", "ClientID"):
        cid = str(raw_obj.get(key) or "").strip()
        if cid:
            break
    if not cid:
        ex = raw_obj.get("exchangeResponse") if isinstance(raw_obj.get("exchangeResponse"), dict) else {}
        cid = str(ex.get("ClientID") or ((ex.get("Result") or {}).get("ClientID") if isinstance(ex.get("Result"), dict) else "") or "").strip()
    if cid == trae.LEGACY_SOLO_CLIENT_ID:
        return ""
    hints = [raw_obj.get(k) for k in ("authDomain", "loginHost", "apiHost", "host", "platformName")]
    if isinstance(payload, dict):
        hints.extend([payload.get("host"), payload.get("auth_domain")])
    text = " ".join(str(x or "") for x in hints).strip().lower()
    if not text:
        return default
    cn = any(token in text for token in (
        "trae.cn", "trae.com.cn", "trae cn", "trae-cn", "trae_cn",
    ))
    return default if cn else ""


def _parse_trae_storage_root(item: dict, platform: str = "trae_cn") -> dict | None:
    """解析原始 TRAE 客户端 storage.json（含 iCube 密文 auth/server/entitlement）。"""
    if not isinstance(item, dict):
        return None
    auth_obj = None
    server_raw = None
    ent_raw = None
    usertag_raw = None
    for key, val in item.items():
        if not isinstance(key, str):
            continue
        if key.startswith("iCubeAuthInfo://") and key != "iCubeAuthInfo://usertag" and not key.startswith("iCubeAuthInfo://icube-dc"):
            if isinstance(val, dict):
                auth_obj = val
            elif val not in (None, ""):
                plain = trae._icube_decrypt_text(str(val))
                if plain:
                    try:
                        obj = json.loads(plain.decode("utf-8"))
                        if isinstance(obj, dict):
                            auth_obj = obj
                    except Exception:
                        pass
        elif key.startswith("iCubeServerData://"):
            server_raw = trae._storage_object_value(val)
            if server_raw is None:
                server_raw = val
        elif key.startswith("iCubeEntitlementInfo://"):
            ent_raw = trae._storage_object_value(val)
            if ent_raw is None:
                ent_raw = val
        elif key == "iCubeAuthInfo://usertag":
            usertag_raw = val
    if not isinstance(auth_obj, dict):
        return None
    access = _cred_text(auth_obj.get("token") or auth_obj.get("accessToken") or auth_obj.get("access_token"))
    refresh = _cred_text(auth_obj.get("refreshToken") or auth_obj.get("refresh_token"))
    if not access and not refresh:
        return None
    acct = auth_obj.get("account") if isinstance(auth_obj.get("account"), dict) else {}
    uid = str(auth_obj.get("userId") or auth_obj.get("user_id") or acct.get("uid") or acct.get("id") or "")
    if not uid and access:
        uid = str(_jwt_claims(access).get("data", {}).get("id") or "")
    if not uid:
        return None
    email = str(acct.get("email") or auth_obj.get("email") or "")
    if email.lower() in ("unknown", "none", "null"):
        email = ""
    name = str(acct.get("username") or acct.get("name") or acct.get("nickname") or email or uid)
    dkp = auth_obj.get("deviceKeyPair") if isinstance(auth_obj.get("deviceKeyPair"), dict) else {}
    di = auth_obj.get("deviceInfo") if isinstance(auth_obj.get("deviceInfo"), dict) else {}
    device_id = str(di.get("DeviceID") or auth_obj.get("device_id") or "")
    machine_id = str(di.get("MachineID") or auth_obj.get("machine_id") or "")
    dev_key = str(dkp.get("privateKeyPEM") or "")
    plat = _trae_platform_from_record({}, auth_obj, platform)
    exp = trae._parse_iso_ts(auth_obj.get("expiredAt") or auth_obj.get("expiresAt")) or _jwt_exp(access)
    rexp = trae._parse_iso_ts(auth_obj.get("refreshExpiredAt") or auth_obj.get("refreshExpiresAt")) or _jwt_exp(refresh)
    raw_extra = {
        "api_host": str(auth_obj.get("host") or acct.get("host") or ""),
        "login_host": str(auth_obj.get("loginHost") or ""),
        "login_region": str(auth_obj.get("loginRegion") or ""),
        "device_type": str(di.get("OSInfo") or ""),
        "os_version": str(di.get("OSVersion") or ""),
        "device_brand": str(di.get("DeviceBrand") or ""),
        "device_model": str(di.get("DeviceModel") or ""),
        "client_id": str(auth_obj.get("authClientId") or ""),
        "trae_auth_raw": copy.deepcopy(auth_obj),
        "trae_profile_raw": copy.deepcopy(acct),
        "trae_server_raw": server_raw,
        "trae_entitlement_raw": ent_raw,
        "trae_usertag_raw": usertag_raw,
    }
    raw_extra = {k: v for k, v in raw_extra.items() if v not in (None, "")}
    return {
        "platform": plat,
        "uid": uid, "name": name, "email": email,
        "access_token": access, "refresh_token": refresh or None,
        "token_type": str(auth_obj.get("tokenType") or auth_obj.get("token_type") or "Bearer"),
        "device_id": device_id, "machine_id": machine_id, "device_key": dev_key,
        "expires_at": int(exp or 0), "refresh_expires_at": int(rexp or 0),
        "plan": str(auth_obj.get("plan") or auth_obj.get("planType") or ""),
        "plan_reset_at": int(trae._parse_iso_ts(auth_obj.get("planResetAt")
                                                or auth_obj.get("plan_reset_at")) or 0),
        "status_reason": str(auth_obj.get("statusReason") or ""),
        "last_used": 0, "extra": raw_extra,
    }


def _parse_cockpit_file(path: str, key_b64: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            envelope = json.load(fh)
        payload = json.loads(aesgcm.decrypt_cockpit_envelope(envelope, key_b64))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("trae_auth_raw") or {}
    ex = ((raw.get("exchangeResponse") or {}).get("Result")) or {}
    di = raw.get("deviceInfo") or {}
    dkp = raw.get("deviceKeyPair") or {}
    access = str(payload.get("access_token") or raw.get("accessToken") or raw.get("token") or "")
    refresh = str(payload.get("refresh_token") or raw.get("refreshToken") or ex.get("RefreshToken") or "")
    if not access and not refresh:
        return None
    uid = str(payload.get("user_id") or raw.get("userId") or _jwt_claims(access).get("data", {}).get("id") or "")
    if not uid:
        return None
    email = str(payload.get("email") or "")
    if email.lower() in ("unknown", "none", "null"):
        email = ""
    nickname = str(payload.get("nickname") or (raw.get("account") or {}).get("username") or email or uid)
    expires = int(payload.get("expires_at") or 0) or _normalize_ms(raw.get("expiresAt")) or _jwt_exp(access)
    refresh_exp = int(_normalize_ms(ex.get("RefreshExpireAt") or raw.get("refreshExpiredAt")) or 0)
    plat = _trae_platform_from_record(payload, raw, "trae_cn")
    raw_extra = {
        "api_host": str(raw.get("host") or raw.get("apiHost") or ""),
        "login_host": str(raw.get("loginHost") or ""),
        "login_region": str(raw.get("loginRegion") or ""),
        "client_id": str(raw.get("authClientId") or ""),
        "usertag": str(payload.get("trae_usertag_raw") or raw.get("userTag") or ""),
        "trae_auth_raw": copy.deepcopy(raw) if isinstance(raw, dict) else None,
        "trae_profile_raw": copy.deepcopy(payload.get("trae_profile_raw")),
        "trae_server_raw": payload.get("trae_server_raw"),
        "trae_entitlement_raw": payload.get("trae_entitlement_raw"),
        "trae_usage_raw": copy.deepcopy(payload.get("trae_usage_raw")),
        "trae_usertag_raw": payload.get("trae_usertag_raw") or raw.get("userTag") or "",
    }
    raw_extra = {k: v for k, v in raw_extra.items() if v not in (None, "")}
    return {
        "cockpit_id": str(payload.get("id") or os.path.splitext(os.path.basename(path))[0]),
        "source_file": path,
        "platform": plat,
        "uid": uid,
        "name": nickname,
        "email": email,
        "plan": str(payload.get("plan_type") or ""),
        "access_token": access,
        "refresh_token": refresh or None,
        "token_type": str(payload.get("token_type") or raw.get("tokenType") or "Bearer"),
        "device_id": str(di.get("DeviceID") or ""),
        "machine_id": str(di.get("MachineID") or ""),
        "device_key": str(dkp.get("privateKeyPEM") or ""),
        "expires_at": int(expires or 0),
        "refresh_expires_at": int(refresh_exp or 0),
        "plan_reset_at": int(_normalize_ts(payload.get("plan_reset_at")) or 0),
        "last_used": int(payload.get("last_used") or 0),
        "created_at": int(payload.get("created_at") or 0),
        "extra": raw_extra,
    }


def read_cockpit_trae_accounts(force: bool = False) -> list[dict]:
    key = _read_key()
    if not key or not os.path.isdir(TRAE_DIR):
        return []
    out: list[dict] = []
    paths = sorted(glob.glob(os.path.join(TRAE_DIR, "*.json")))
    if _CACHE:
        live = set(paths)
        for stale in [p for p in _CACHE if os.path.dirname(p) == TRAE_DIR and p not in live]:
            _CACHE.pop(stale, None)
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            _CACHE.pop(path, None)
            continue
        stamp = (st.st_mtime_ns, st.st_size, key)
        hit = _CACHE.get(path)
        if not force and hit and hit[0] == stamp:
            item = hit[1]
        else:
            item = _parse_cockpit_file(path, key)
            _CACHE[path] = (stamp, item)
        if item and item.get("platform") in trae.PLATFORMS:
            out.append(item)
    return out


def _public_view(c: dict, existing: dict | None, now: int) -> dict:
    exp = int(c.get("expires_at") or 0)
    rexp = int(c.get("refresh_expires_at") or 0)
    return {
        "cockpit_id": c["cockpit_id"],
        "uid": c["uid"],
        "name": c["name"],
        "email": c["email"],
        "plan": c["plan"],
        "expires_at": exp,
        "access_expired": bool(exp and exp <= now),
        "refresh_expires_at": rexp,
        "has_refresh": bool(c.get("refresh_token")),
        "last_used": c.get("last_used") or 0,
        "exists": bool(existing),
        "existing_name": existing.get("name") if existing else None,
        "existing_invalid": bool(existing and existing.get("status") == "invalid"),
    }


def list_importable(conn: sqlite3.Connection, platform: str = "trae_cn", source: str = "local") -> dict:
    """列出可导入的账号（不含任何密钥）。默认只读官方客户端本地登录；source=cockpit 时才列 Cockpit 账号。"""
    now = int(time.time())
    is_cockpit_source = source == "cockpit"
    info = {"platform": platform, "source": "cockpit" if is_cockpit_source else "local",
            "supported": platform in trae.PLATFORMS,
            "dir": TRAE_DIR if is_cockpit_source else (trae.local_storage_dir(platform) if platform in trae.PLATFORMS else ""),
            "key_found": bool(_read_key()) if is_cockpit_source else False,
            "items": [], "total": 0, "deduped": 0}
    if platform not in trae.PLATFORMS:
        return _list_importable_direct(conn, platform, info)
    if not is_cockpit_source:
        raw = trae.read_local_accounts(force=True, platform_id=platform)
        info["dir"] = trae.local_storage_dir(platform)
        info["key_found"] = bool(raw)
    else:
        raw = [c for c in read_cockpit_trae_accounts() if c.get("platform") == platform]
    info["total"] = len(raw)
    groups: dict[str, list[dict]] = {}
    for c in raw:
        groups.setdefault(c["uid"], []).append(c)
    picked = [max(v, key=lambda x: _effective_score(x, now)) for v in groups.values()]
    info["deduped"] = len(raw) - len(picked)
    picked.sort(key=lambda x: (-_effective_score(x, now)[0], -(x.get("expires_at") or 0)))
    for c in picked:
        info["items"].append(_public_view(c, accounts.get_by_uid(conn, platform, c["uid"]), now))
    return info


def _acct_score(a: dict, now: int):
    exp = int(a.get("expires_at") or 0)
    live = 1 if (a.get("access_token") and (not exp or exp > now)) else 0
    refreshable = 1 if a.get("refresh_token") else 0
    return (live, refreshable, 1 if a.get("access_token") else 0, exp,
            int(a.get("refresh_expires_at") or 0))


def _match_selected_accounts(platform: str, items: list[dict], ids) -> list[dict]:
    """按用户勾选精确筛选候选账号。

    优先按账号 ID（WorkBuddy 系包含租户后缀）匹配，避免同 UID 多租户被一起选中；
    仅当没有任何 ID 命中时才按 UID 回退，兼容旧调用方直接传 UID 的情形。
    """
    wanted = {str(i).strip() for i in (ids or []) if str(i).strip()}
    if not wanted:
        return list(items)
    from . import wb as wb_mod
    is_wb = platform in wb_mod.SUPPORTED
    exact: list[dict] = []
    for a in items:
        uid = str(a.get("uid") or "")
        keys = {str(a.get("id") or ""), str(a.get("account_id") or ""),
                str(a.get("dedupe_key") or "")}
        if is_wb:
            eid = wb_mod.account_identity(a)[1]
            keys.add(wb_mod.identity_dedupe_key(uid, eid))
            keys.add(wb_mod.local_account_id(platform, uid, eid))
        keys.discard("")
        if keys & wanted:
            exact.append(a)
    if exact:
        return exact
    return [a for a in items if str(a.get("uid") or "") in wanted]


def _direct_accounts(platform: str, force: bool = True, source: str = "local") -> list[dict]:
    """读取 WorkBuddy / WorkBuddy Code / MiniMax Code / 商汤小浣熊 / 豆包的候选导入账号。

    WorkBuddy 系与商汤小浣熊、豆包默认只读官方客户端本地登录；source="cockpit" 时仅 WorkBuddy / MiniMax
    按需读取 Cockpit 文件供一次性导入。
    """
    from . import doubao as doubao_mod, mm as mm_mod, wb as wb_mod, xiaohuanxiong as xhx_mod
    if platform == doubao_mod.PLATFORM:
        if source != "local":
            return []
        return doubao_mod.read_local_accounts(force=force)
    if platform == xhx_mod.PLATFORM:
        if source != "local":
            return []
        return xhx_mod.read_local_accounts(force=force)
    if platform == mm_mod.PLATFORM:
        if source == "cockpit":
            return mm_mod.read_cockpit_accounts(force=force)
        return mm_mod.read_local_accounts(force=force)
    if platform in wb_mod.SUPPORTED:
        if source == "cockpit":
            return wb_mod.read_cockpit_accounts(platform, force=force)
        return wb_mod.read_local_accounts(platform, force=force)
    return []


def _direct_dir(platform: str, source: str = "local") -> str:
    from . import doubao as doubao_mod, mm as mm_mod, wb as wb_mod, xiaohuanxiong as xhx_mod
    if platform == doubao_mod.PLATFORM:
        return doubao_mod.local_auth_dir() if source == "local" else ""
    if platform == xhx_mod.PLATFORM:
        return xhx_mod.local_auth_dir() if source == "local" else ""
    if platform == mm_mod.PLATFORM:
        return os.path.join(COCKPIT_DIR, mm_mod.ACCOUNT_DIR) if source == "cockpit" else mm_mod.local_auth_dir()
    if platform in wb_mod.SUPPORTED:
        if source == "cockpit":
            return os.path.join(COCKPIT_DIR, wb_mod.PLATFORM_DIRS.get(platform, ""))
        return wb_mod.SHARED_AUTH_DIR
    return ""


def _list_importable_direct(conn: sqlite3.Connection, platform: str, info: dict) -> dict:
    from . import doubao as doubao_mod, mm as mm_mod, wb as wb_mod, xiaohuanxiong as xhx_mod, store
    if not (platform == mm_mod.PLATFORM or platform in wb_mod.SUPPORTED
            or platform == xhx_mod.PLATFORM or platform == doubao_mod.PLATFORM):
        return info
    now = int(time.time())
    source = info.get("source") or "local"
    info["source"] = source
    info["supported"] = (source == "cockpit" and platform in (mm_mod.PLATFORM, *wb_mod.SUPPORTED)) \
        or platform in wb_mod.SUPPORTED \
        or platform == mm_mod.PLATFORM \
        or (platform == xhx_mod.PLATFORM and source == "local") \
        or (platform == doubao_mod.PLATFORM and source == "local")
    if not info["supported"]:
        info["dir"] = ""
        info["key_found"] = False
        info["unsupported_reason"] = "official_local_reader_not_supported"
        return info
    info["dir"] = _direct_dir(platform, source)
    if platform == xhx_mod.PLATFORM:
        info["dir"] = xhx_mod.local_auth_dir()
    if platform == doubao_mod.PLATFORM:
        info["dir"] = doubao_mod.local_auth_dir()
    if source == "local" and platform in wb_mod.SUPPORTED:
        dirs = []
        for auth_path in wb_mod._local_auth_paths(platform):
            parent = os.path.dirname(auth_path)
            if parent and os.path.isdir(parent) and parent not in dirs:
                dirs.append(parent)
        if dirs:
            info["dirs"] = dirs
            info["dir"] = "；".join(dirs)
    raw = _direct_accounts(platform, force=True, source=source)
    info["key_found"] = (bool(_read_key()) or bool(raw)) if source == "cockpit" else bool(raw)
    info["total"] = len(raw)
    groups: dict[str, list[dict]] = {}
    for a in raw:
        key = str(a.get("uid") or a.get("id") or "")
        if platform in wb_mod.SUPPORTED and a.get("uid"):
            key = wb_mod.identity_dedupe_key(*wb_mod.account_identity(a))
        if platform == xhx_mod.PLATFORM:
            key = xhx_mod.subject_of(a) or key
        if key:
            groups.setdefault(key, []).append(a)
    picked = [max(v, key=lambda x: _acct_score(x, now)) for v in groups.values()]
    info["deduped"] = len(raw) - len(picked)
    try:
        existing = {r["account_id"]: r for r in (store.load_accounts(conn).get(platform) or [])}
    except Exception:
        existing = {}
    live_by_uid = {}
    if platform in wb_mod.SUPPORTED:
        try:
            for a in wb_mod.read_accounts(platform, force=True):
                uid, eid = wb_mod.account_identity(a)
                if uid:
                    live_by_uid[wb_mod.identity_dedupe_key(uid, eid)] = a
        except Exception:
            live_by_uid = {}
    elif platform == doubao_mod.PLATFORM:
        try:
            for a in doubao_mod.read_accounts(force=True):
                uid = str(a.get("uid") or "")
                keys = [str(a.get("id") or ""), str(a.get("account_id") or ""),
                        uid, str(a.get("dedupe_key") or "")]
                for k in keys:
                    if k and k not in live_by_uid:
                        live_by_uid[k] = a
        except Exception:
            live_by_uid = {}
    elif platform == mm_mod.PLATFORM:
        try:
            for a in mm_mod.read_accounts(force=True):
                uid = str(a.get("uid") or "")
                if uid:
                    live_by_uid[uid] = a
                for k in (a.get("id"), a.get("account_id"), a.get("dedupe_key")):
                    if k and str(k) not in live_by_uid:
                        live_by_uid[str(k)] = a
        except Exception:
            live_by_uid = {}
    elif platform == xhx_mod.PLATFORM:
        try:
            for a in xhx_mod.read_accounts(force=True):
                uid = str(a.get("uid") or "")
                keys = [str(a.get("id") or ""), str(a.get("account_id") or ""),
                        uid, str(a.get("dedupe_key") or ""), str(a.get("subject") or "")]
                sub = xhx_mod.subject_of(a)
                if sub:
                    keys.append(sub)
                for k in keys:
                    if k and k not in live_by_uid:
                        live_by_uid[k] = a
        except Exception:
            live_by_uid = {}
    for a in picked:
        aid = str(a.get("id") or a.get("uid") or "")
        exp = int(a.get("expires_at") or 0)
        uid = str(a.get("uid") or "")
        if platform in wb_mod.SUPPORTED:
            live_key = wb_mod.identity_dedupe_key(uid, wb_mod.account_identity(a)[1])
            ex = existing.get(aid) or live_by_uid.get(live_key)
        elif platform == doubao_mod.PLATFORM:
            ex = existing.get(aid) or live_by_uid.get(uid) or live_by_uid.get(aid)
        else:
            ex = existing.get(aid) or live_by_uid.get(uid)
        if platform == xhx_mod.PLATFORM and ex:
            subj = xhx_mod.subject_of(a)
            cand_name = str(a.get("name") or "")
            if not cand_name or cand_name in {uid, aid, subj}:
                try:
                    ex_name = ex.get("name") or ""
                except Exception:
                    ex_name = ""
                if ex_name:
                    a = {**a, "name": ex_name}
        ex_state = "invalid" if ex and ((ex.get("quota") or {}).get("status") == "invalid") else ""
        info["items"].append({
            "cockpit_id": aid, "uid": uid,
            "name": a.get("name") or aid, "email": a.get("email") or "",
            "plan": "", "expires_at": exp,
            "access_expired": bool(exp and exp <= now),
            "refresh_expires_at": int(a.get("refresh_expires_at") or 0),
            "has_refresh": bool(a.get("refresh_token")), "last_used": 0,
            "exists": bool(ex), "existing_name": ex.get("name") if ex else None,
            "existing_invalid": ex_state == "invalid",
        })
    return info


# ---------------- 合并 / 导入 ----------------

def _merge_one(conn: sqlite3.Connection, c: dict, now: int, source: str,
               platform: str | None = None) -> dict:
    """把一条候选账号并入托管库：不存在则新增；已存在则比较登录态有效性后决定更新还是保留。"""
    uid = c["uid"]
    plat = platform if platform in trae.PLATFORMS else (c.get("platform") if c.get("platform") in trae.PLATFORMS else trae.PLATFORM)
    existing = accounts.get_by_uid(conn, plat, uid)
    extra = dict(c.get("extra") or {}) if isinstance(c.get("extra"), dict) else {}
    extra.update({
        "source": source,
        "cockpit_id": (c.get("cockpit_id") if str(source).startswith("cockpit") else extra.get("cockpit_id")),
        "api_host": extra.get("api_host") or f"https://{trae.platform_info(plat)['auth_domain']}",
        "plan_type": c.get("plan") or extra.get("plan_type") or "",
        "refresh_expires_at": int(c.get("refresh_expires_at") or extra.get("refresh_expires_at") or 0),
    })
    if c.get("platform") and c.get("platform") in trae.PLATFORMS:
        extra.setdefault("platform_inferred", c.get("platform"))
    payload = {
        "platform": plat, "uid": uid, "name": c.get("name") or uid, "email": c.get("email") or "",
        "access_token": c.get("access_token"), "refresh_token": c.get("refresh_token"),
        "token_type": c.get("token_type") or "Bearer",
        "expires_at": int(c.get("expires_at") or 0),
        "refresh_expires_at": int(c.get("refresh_expires_at") or 0),
        "plan_type": c.get("plan") or extra.get("plan_type") or "",
        "plan_reset_at": int(_normalize_ts(c.get("plan_reset_at")
                                           or extra.get("plan_reset_at")) or 0),
        "status_reason": c.get("status_reason") or extra.get("status_reason") or "",
        "status": c.get("status") or "ok",
        "last_used": int(c.get("last_used") or 0),
        "device_id": c.get("device_id") or "", "machine_id": c.get("machine_id") or "",
        "device_key": c.get("device_key") or "",
        "extra": extra,
    }
    if existing:
        # JSON 导入可能只带 access token：保留旧 refresh/设备信息，避免覆盖后无法续期。
        for key in ("refresh_token", "device_id", "machine_id", "device_key"):
            if not payload.get(key) and existing.get(key):
                payload[key] = existing.get(key)
    if not existing:
        acc = accounts.upsert_account(conn, payload)
        return {"id": acc["id"], "uid": uid, "name": acc["name"], "action": "imported"}
    try:
        old_extra = json.loads(existing.get("extra") or "{}")
    except (TypeError, ValueError):
        old_extra = {}
    if isinstance(old_extra, dict):
        merged_extra = {**old_extra, **{k: v for k, v in extra.items() if v not in (None, "")}}
        payload["extra"] = merged_extra
    ex_token = existing.get("access_token") or ""
    ex_exp = _jwt_exp(ex_token)
    ex_score = (1 if ex_exp > now else 0, 1 if existing.get("refresh_token") else 0, ex_exp, 0, 0)
    in_score = _effective_score(c, now)
    # 本地已失效 / 本地没有完整登录态 / 导入的登录态明显更有效 → 用导入的覆盖登录态
    better = (existing.get("status") == "invalid" or not ex_token
              or in_score[:3] > ex_score[:3])
    if better:
        acc = accounts.upsert_account(conn, payload)
        return {"id": acc["id"], "uid": uid, "name": acc["name"], "action": "updated"}
    return {"id": existing["id"], "uid": uid, "name": existing.get("name"), "action": "kept"}


def _refresh_after_import(conn: sqlite3.Connection, ids: list[str]) -> dict:
    """导入后用真实接口刷新一次积分与今日签到状态；失败不影响导入结果。"""
    out = {}
    today = datetime.now().date().isoformat()
    for acc_id in ids:
        acc = accounts.get_account(conn, acc_id)
        if not acc or not (acc.get("access_token") or acc.get("refresh_token")):
            continue
        try:
            detail = trae.refresh_account_credits(conn, acc_id, acc)
            fields = {}
            if detail.get("plan"):
                try:
                    extra = json.loads(acc.get("extra") or "{}")
                except (TypeError, ValueError):
                    extra = {}
                extra["plan_type"] = detail.get("plan")
                fields["extra"] = json.dumps(extra, ensure_ascii=False)
            if detail.get("checked_in"):
                accounts.mark_checked_in(conn, acc_id, today)
            elif fields or acc.get("status") == "invalid":
                fields.update({"status": "ok", "last_error": None})
            if fields:
                accounts.update_account(conn, acc_id, **fields)
            out[acc_id] = {"ok": True, "total": detail.get("total")}
        except Exception as exc:  # 登录态可能已失效，保留导入结果并记录
            msg = str(exc)[:200]
            from . import cockpit as cockpit_mod
            bad = isinstance(exc, trae.TraeAuthError) or cockpit_mod.is_auth_error(msg)
            try:
                if bad:
                    accounts.update_account(conn, acc_id, status="invalid", last_error=msg)
                else:
                    accounts.update_account(conn, acc_id, last_error=msg)
            except Exception:
                pass
            out[acc_id] = {"ok": False, "auth": bad, "error": msg}
    try:
        from . import report
        plats = set()
        for aid in ids:
            row = accounts.get_account(conn, aid)
            if row and row.get("platform"):
                plats.add(row["platform"])
        for plat in (plats or set(trae.PLATFORMS)):
            try:
                report.sync_platform(conn, plat)
            except Exception:
                pass
    except Exception:
        pass
    return out


def _refresh_summary(refresh: dict) -> dict:
    """把导入后的刷新结果分成成功 / 需重新登录 / 其它失败，避免把网络错误算成登录失效。"""
    q_ok = sum(1 for v in refresh.values() if v.get("ok"))
    q_invalid = sum(1 for v in refresh.values() if not v.get("ok") and v.get("auth"))
    q_failed = len(refresh) - q_ok - q_invalid
    return {"refreshed": bool(refresh), "accounts": len(refresh),
            "available": q_ok, "invalid": q_invalid, "failed": q_failed}


def _refresh_direct_after_import(conn: sqlite3.Connection, platform: str) -> dict:
    """WorkBuddy / MiniMax 账号落库后立即刷新额度与登录状态；刷新失败不回滚导入结果。"""
    from . import mm as mm_mod, report, ro_common, store
    summary = {"refreshed": False, "accounts": 0, "available": 0, "invalid": 0, "failed": 0, "unknown": 0}
    try:
        ro_common.clear_cache(platform)
        # mm 的签到状态由 sync_platform 内部刷新；其余平台在下面显式补一次，避免重复请求。
        info = report.sync_platform(conn, platform, with_quota=True, refresh_quota=True,
                                    refresh_status=(platform == mm_mod.PLATFORM))
        summary["accounts"] = int(info.get("accounts") or 0)
        # 额度接口已能验证 token；再补一次只读签到/活跃状态，并复用统一的失效状态落库逻辑。
        if platform != mm_mod.PLATFORM:
            try:
                sts = ro_common.refresh_status(platform)
                ro_common.persist_status(conn, platform, sts.get("items") or {},
                                         datetime.now().date().isoformat())
            except Exception:
                pass
        # 状态刷新后再汇总，确保额度正常但签到接口鉴权失败的账号也计入失效。
        from . import cockpit as cockpit_mod
        rows = store.load_accounts(conn).get(platform) or []
        for row in rows:
            q = row.get("quota") or {}
            st = str(q.get("status") or "").lower()
            if st in cockpit_mod.QUOTA_INVALID_STATUSES:
                summary["invalid"] += 1
            elif st in cockpit_mod.QUOTA_FAILED_STATUSES:
                summary["failed"] += 1
            elif st in ("available", "ok", "success") or q.get("remaining") is not None:
                summary["available"] += 1
            else:
                summary["unknown"] += 1
        summary["refreshed"] = True
    except Exception as exc:
        summary["error"] = str(exc)[:200]
    return summary


def import_from_cockpit(conn: sqlite3.Connection, platform: str = "trae_cn", ids: list[str] | None = None,
                        source: str = "local") -> dict:
    if platform not in trae.PLATFORMS:
        return _import_direct(conn, platform, ids, source=source)
    now = int(time.time())
    if source == "cockpit":
        raw = [c for c in read_cockpit_trae_accounts(force=True) if c.get("platform") == platform]
    else:
        raw = trae.read_local_accounts(force=True, platform_id=platform)
    if ids:
        wanted = set(str(i) for i in ids)
        raw = [c for c in raw if c["cockpit_id"] in wanted or c["uid"] in wanted]
    if not raw:
        return {"ok": False, "error": "本机没有可导入的 TRAE 账号（未安装或尚未登录）"}
    # 同一账号在 Cockpit 里可能存了多条：按 uid 归并，只取最有效的一条
    groups: dict[str, list[dict]] = {}
    for c in raw:
        groups.setdefault(c["uid"], []).append(c)
    picked = [max(v, key=lambda x: _effective_score(x, now)) for v in groups.values()]
    deduped = len(raw) - len(picked)
    results = []
    touched: list[str] = []
    for c in picked:
        r = _merge_one(conn, c, now, "cockpit" if source == "cockpit" else "local", platform=platform)
        results.append(r)
        if r["action"] in ("imported", "updated"):
            touched.append(r["id"])
    refresh = _refresh_after_import(conn, touched) if touched else {}
    for r in results:
        r["refresh"] = refresh.get(r["id"])
    count = lambda a: sum(1 for r in results if r["action"] == a)  # noqa: E731
    quota_summary = _refresh_summary(refresh)
    return {"ok": True, "platform": platform, "imported": count("imported"), "updated": count("updated"),
            "kept": count("kept"), "deduped": deduped, "results": results,
            "quota_summary": quota_summary}


def _direct_cockpit_import(conn: sqlite3.Connection, platform: str, raw: list[dict], ids: list[str] | None,
                           now: int) -> dict | None:
    """把用户明确选择的 Cockpit 账号复制到本工具自己的账号库。"""
    from . import mm as mm_mod, store, wb as wb_mod
    is_wb = platform in wb_mod.SUPPORTED
    picked = raw
    if ids:
        picked = _match_selected_accounts(platform, raw, ids)
    if not picked:
        return {"ok": False, "error": "没有找到选中的 Cockpit 账号"}

    existing_rows = store.imported_accounts(conn, platform)
    by_key: dict[str, dict] = {}
    for r in existing_rows:
        for k in (str(r.get("dedupe_key") or ""), str(r.get("account_id") or "")):
            if k:
                by_key[k] = r

    # 合并视图里可能还有官方客户端本地账号、OAuth 账号、互转副本；用于稳定账号 ID 和避免覆盖更新的授权。
    live_by_key: dict[str, dict] = {}
    live_accounts: list[dict] = []
    try:
        live_accounts = wb_mod.read_accounts(platform, force=True) if is_wb else mm_mod.read_accounts(force=True)
        for a in live_accounts:
            for k in (str(a.get("uid") or ""), str(a.get("id") or ""), str(a.get("dedupe_key") or "")):
                if k:
                    live_by_key.setdefault(k, a)
    except Exception:
        live_by_key = {}

    results = []
    for a in picked:
        uid = str(a.get("uid") or "")
        aid = str(a.get("id") or uid)
        eid = str(a.get("enterprise_id") or "").strip() if is_wb else ""
        token = str(a.get("access_token") or "")
        refresh_tok = str(a.get("refresh_token") or "")
        if not uid and not aid:
            continue
        if not token and not refresh_tok:
            continue

        dedupe_key = (wb_mod.identity_dedupe_key(uid, eid) if is_wb else (uid or aid))
        if is_wb and uid:
            prev = wb_mod.find_matching_account(existing_rows, uid, eid)
            if prev is None:
                cand = by_key.get(aid)
                if cand is not None and wb_mod.account_identity(cand) == (uid, eid):
                    prev = cand
        else:
            prev = by_key.get(dedupe_key) or by_key.get(aid)
        if is_wb and uid:
            cur = wb_mod.find_matching_account(live_accounts, uid, eid, ids=[aid])
        else:
            cur = live_by_key.get(dedupe_key) or live_by_key.get(uid) or live_by_key.get(aid)
        account_id = str((prev or {}).get("account_id") or (cur or {}).get("id") or aid)
        # 同一 UID 在不同租户下可能拿到相同的 Cockpit 账号 ID：追加租户后缀避免卡片 ID 冲突。
        clash = by_key.get(account_id)
        if is_wb and eid and clash is not None and wb_mod.account_identity(clash) != (uid, eid):
            account_id = f"{account_id}@{eid}"
        nm = a.get("name") or (prev or {}).get("name") or (cur or {}).get("name") or uid or aid

        prev_extra = {}
        if prev and isinstance(prev.get("extra"), dict):
            prev_extra = dict(prev.get("extra") or {})
        old_access = str((prev or {}).get("access_token") or "")
        old_refresh = str((prev or {}).get("refresh_token") or "")
        old_exp = int((prev or {}).get("expires_at") or 0)
        old_rexp = int((prev or {}).get("refresh_expires_at") or 0)
        new_exp = int(a.get("expires_at") or 0)
        new_rexp = int(a.get("refresh_expires_at") or 0)
        cur_src = str((cur or {}).get("source") or "")
        cur_valid = bool(cur and (str(cur.get("access_token") or "") and
                                  (not new_exp or int(cur.get("expires_at") or 0) > now)))

        same_token = bool(prev and old_access == token and old_refresh == refresh_tok and old_exp == new_exp)
        stored_is_newer = bool(prev and (old_exp, old_rexp) > (new_exp, new_rexp) and old_access)
        # 本工具独立 OAuth 有效时，不用 Cockpit 快照覆盖它；失效 OAuth 仍允许 Cockpit 副本兜底。
        protect_oauth = bool(cur and cur_src in ("oauth", "own") and cur_valid and not same_token)

        if same_token or stored_is_newer or protect_oauth:
            results.append({"id": account_id, "uid": uid, "name": str(nm), "action": "kept"})
            continue

        extra = prev_extra
        extra.update({
            "source": "cockpit_import",
            "cockpit_imported_at": now,
        })
        if platform == mm_mod.PLATFORM:
            extra["region"] = str(a.get("region") or extra.get("region") or "cn")
            for key in (
                "plan_type", "quota_raw", "auth_raw", "profile_raw", "status",
                "status_reason", "quota_query_last_error", "quota_query_last_error_at",
                "usage_updated_at", "last_checkin_time", "checkin_streak",
                "checkin_rewards", "checkin_dates", "streak_bonus_days",
                "streak_bonus_credit", "last_used", "last_switched_at", "auth_file", "tags",
            ):
                if a.get(key) is not None:
                    extra[key] = a[key]
        else:
            extra["domain"] = str(a.get("domain") or extra.get("domain") or "")
            extra["refresh_expires_at"] = new_rexp
            for mk in ("profile_type", "plan_type", "payment_type", "enterprise_id", "enterprise_name"):
                if a.get(mk) and not extra.get(mk):
                    extra[mk] = str(a.get(mk))
            if platform in wb_mod.SUPPORTED:
                if isinstance(a.get("auth_raw"), dict):
                    extra["auth_raw"] = a["auth_raw"]
                if isinstance(a.get("profile_raw"), dict):
                    extra["profile_raw"] = a["profile_raw"]
                if a.get("last_refresh_time"):
                    extra["last_refresh_time"] = int(a.get("last_refresh_time") or 0)
                extra["reauth_required"] = False
                extra["quota_error"] = ""
                extra["quota_error_message"] = ""
        item = {
            "dedupe_key": dedupe_key,
            "account_id": account_id,
            "uid": uid,
            "name": str(nm),
            "email": str(a.get("email") or (prev or {}).get("email") or ""),
            "access_token": token,
            "refresh_token": refresh_tok,
            "token_type": str(a.get("token_type") or "Bearer"),
            "expires_at": new_exp,
            "refresh_expires_at": new_rexp,
            "extra": extra,
        }
        store.save_imported_account(conn, platform, item)
        by_key[dedupe_key] = {"account_id": account_id, "uid": uid, "name": item["name"],
                              "dedupe_key": dedupe_key, "access_token": token,
                              "refresh_token": refresh_tok, "expires_at": new_exp,
                              "refresh_expires_at": new_rexp, "extra": extra}
        by_key[account_id] = by_key[dedupe_key]
        existing_rows.append(by_key[dedupe_key])
        results.append({"id": account_id, "uid": uid, "name": item["name"],
                        "action": "updated" if prev else "imported"})

    if is_wb:
        wb_mod.clear_cache(platform)
    else:
        mm_mod.clear_cache()
    quota_summary = _refresh_direct_after_import(conn, platform)
    once = lambda n: sum(1 for r in results if r["action"] == n)  # noqa: E731
    return {"ok": True, "platform": platform, "source": "cockpit",
            "imported": once("imported"), "updated": once("updated"), "kept": once("kept"),
            "deduped": 0, "results": results, "quota_summary": quota_summary,
            "note": "已导入到本工具账号库"}


def _import_direct(conn: sqlite3.Connection, platform: str, ids: list[str] | None = None,
                   source: str = "local") -> dict:
    from . import doubao as doubao_mod, mm as mm_mod, wb as wb_mod, xiaohuanxiong as xhx_mod, store
    if not (platform == mm_mod.PLATFORM or platform in wb_mod.SUPPORTED
            or platform == xhx_mod.PLATFORM or platform == doubao_mod.PLATFORM):
        return {"ok": False, "error": "该平台暂不支持导入账号"}
    if platform == xhx_mod.PLATFORM and source != "local":
        return {"ok": False, "error": "商汤小浣熊请从本机读取导入"}
    if platform == doubao_mod.PLATFORM and source != "local":
        return {"ok": False, "error": "豆包请从本机豆包电脑版读取导入"}
    if source == "cockpit" and (platform in wb_mod.SUPPORTED or platform == mm_mod.PLATFORM):
        raw = (wb_mod.read_cockpit_accounts(platform, force=True) if platform in wb_mod.SUPPORTED
               else mm_mod.read_cockpit_accounts(force=True))
        if not raw:
            return {"ok": False, "error": "Cockpit 中没有可导入的账号（未安装或尚未登录）"}
        return _direct_cockpit_import(conn, platform, raw, ids, int(time.time()))
    now = int(time.time())
    raw = _direct_accounts(platform, force=True, source=source)
    if not raw:
        msg = ("本机官方客户端没有可导入的账号（尚未登录或未同步）"
               if platform in wb_mod.SUPPORTED else "本机没有可导入的账号（尚未登录或未同步）")
        return {"ok": False, "error": msg}
    if platform == mm_mod.PLATFORM:
        # 客户端 auth.json 不含真实身份/额度；导入前像 Cockpit 一样补一次用户信息与额度。
        raw = [mm_mod.enrich_local_account(dict(a)) for a in raw]
    groups: dict[str, list[dict]] = {}
    for a in raw:
        key = str(a.get("uid") or a.get("id") or "")
        if platform in wb_mod.SUPPORTED and a.get("uid"):
            key = wb_mod.identity_dedupe_key(*wb_mod.account_identity(a))
        if platform == xhx_mod.PLATFORM:
            key = xhx_mod.subject_of(a) or key
        if key:
            groups.setdefault(key, []).append(a)
    picked = [max(v, key=lambda x: _acct_score(x, now)) for v in groups.values()]
    deduped = len(raw) - len(picked)
    if ids:
        picked = _match_selected_accounts(platform, picked, ids)
    if not picked:
        return {"ok": False, "error": "没有找到选中的本机账号"}
    if platform == xhx_mod.PLATFORM:
        # 浏览器 cookie / auth.json 拿到的 uid 可能是 JWT sub，与历史网页授权账号的数字 ID 不同；
        # 用 JWT sub 映射回已存在的原生账号 ID，避免本机导入生成重复账号。
        try:
            canon_by_subj: dict[str, tuple[str, str]] = {}
            for ca in xhx_mod.read_accounts(force=True):
                subj = xhx_mod.subject_of(ca)
                cid = str(ca.get("uid") or ca.get("id") or "")
                if subj and cid:
                    canon_by_subj[subj] = (cid, str(ca.get("name") or "").strip())
            normalized = []
            for a in picked:
                subj = xhx_mod.subject_of(a)
                canon, canon_name = canon_by_subj.get(subj) if subj else ("", "")
                if canon:
                    a = dict(a)
                    raw_name = str(a.get("name") or "").strip()
                    raw_ids = {"", str(a.get("uid") or ""), str(a.get("id") or ""), subj}
                    if canon_name and raw_name in raw_ids:
                        a["name"] = canon_name
                    if str(a.get("uid") or a.get("id") or "") != canon:
                        a["id"] = canon
                        a["account_id"] = canon
                        a["uid"] = canon
                        a["dedupe_key"] = canon
                normalized.append(a)
            picked = normalized
        except Exception:
            pass
    if platform in wb_mod.SUPPORTED and source != "cockpit":
        # 显式“从本机导入”后把当前客户端登录态保存到本工具账号库（与 Cockpit 导入本地账号
        # 一致），避免官方客户端退出登录/清理登录文件后已导入账号随之消失。
        existing_rows = store.imported_accounts(conn, platform)
        changed_local = False
        enrich_cache: dict[str, dict] = {}
        for a in picked:
            token = str(a.get("access_token") or "")
            refresh_tok = str(a.get("refresh_token") or "")
            if not token:
                continue
            uid = str(a.get("uid") or "").strip()
            eid = str(a.get("enterprise_id") or "").strip()
            # 对齐 Cockpit import_workbuddy_from_local：用 access_token 拉一次账号资料，
            # 仅补齐本机登录态缺失的字段，不覆盖客户端已经更新的令牌。
            enrich = enrich_cache.get(token)
            if enrich is None:
                enrich = {}
                try:
                    enrich = wb_mod.build_login_from_token(platform, token) or {}
                except Exception:
                    enrich = {}
                enrich_cache[token] = enrich
            enrich_uid = str(enrich.get("uid") or "").strip()
            if uid and enrich_uid and enrich_uid != uid:
                enrich = {}
            uid = uid or enrich_uid
            if not uid:
                continue
            eid = eid or str(enrich.get("enterprise_id") or "").strip()
            if not eid and enrich.get("enterprise_id"):
                eid = str(enrich.get("enterprise_id") or "").strip()
            aid = str(a.get("id") or wb_mod.local_account_id(platform, uid, eid))
            legacy_id = wb_mod.local_account_id(platform, uid, "")
            old = wb_mod.find_matching_account(
                existing_rows, uid, eid,
                ids=[aid] + ([] if eid else [legacy_id]),
                dedupe_key=wb_mod.identity_dedupe_key(uid, eid))
            old_tok = str((old or {}).get("access_token") or "")
            old_ref = str((old or {}).get("refresh_token") or "")
            old_exp = int((old or {}).get("expires_at") or 0)
            new_exp = int(a.get("expires_at") or 0)
            if old and old_tok == token and old_ref == refresh_tok and old_exp == new_exp:
                # 凭据未变化时仍补齐原始会话快照/资料字段（如新增的 auth_raw），不覆盖来源标记。
                extra_patch = {}
                for rk in ("auth_raw", "profile_raw"):
                    if isinstance(a.get(rk), dict) and isinstance((old.get("extra") or {}).get(rk), dict) is False:
                        extra_patch[rk] = a[rk]
                if extra_patch:
                    store.update_imported_extra(conn, platform, extra_patch,
                                                dedupe_key=str(old.get("dedupe_key") or uid),
                                                account_id=str(old.get("account_id") or ""))
                continue
            if old and old_tok and old_exp > new_exp and now - old_exp < 0:
                # 库内副本更新鲜且仍有效：保留库内凭据，只记录原始快照补充信息。
                continue
            extra = dict((old or {}).get("extra") or {}) if isinstance((old or {}).get("extra"), dict) else {}
            enterprise_name = str(
                a.get("enterprise_name") or enrich.get("enterprise_name")
                or extra.get("enterprise_name") or "")
            extra.update({
                "source": extra.get("source") if extra.get("source") in ("oauth", "own") else "local_import",
                "domain": str(a.get("domain") or extra.get("domain") or ""),
                "refresh_expires_at": int(a.get("refresh_expires_at") or 0),
                "profile_type": str(a.get("profile_type") or extra.get("profile_type") or ""),
                "plan_type": str(a.get("plan_type") or extra.get("plan_type") or ""),
                "payment_type": str(a.get("payment_type") or extra.get("payment_type") or ""),
                "enterprise_id": str(eid or extra.get("enterprise_id") or ""),
                "enterprise_name": enterprise_name,
                "last_refresh_time": int(a.get("last_refresh_time") or extra.get("last_refresh_time") or 0),
                "reauth_required": False,
                "quota_error": "",
                "quota_error_message": "",
            })
            for rk in ("auth_raw", "profile_raw"):
                if isinstance(a.get(rk), dict) and a.get(rk):
                    extra[rk] = a[rk]
            if not isinstance(extra.get("profile_raw"), dict) and isinstance(enrich.get("profile_raw"), dict):
                extra["profile_raw"] = enrich["profile_raw"]
            account_id = str((old or {}).get("account_id") or aid)
            store.save_imported_account(conn, platform, {
                "dedupe_key": wb_mod.identity_dedupe_key(uid, eid),
                "account_id": account_id,
                "uid": uid,
                "name": str((old or {}).get("name") or a.get("name")
                            or enrich.get("name") or uid),
                "email": str(a.get("email") or enrich.get("email")
                             or (old or {}).get("email") or ""),
                "access_token": token,
                "refresh_token": refresh_tok,
                "token_type": str(a.get("token_type") or "Bearer"),
                "expires_at": new_exp,
                "refresh_expires_at": int(a.get("refresh_expires_at") or 0),
                "extra": extra,
            })
            changed_local = True
        if changed_local:
            wb_mod.clear_cache(platform)
    if platform in (mm_mod.PLATFORM, xhx_mod.PLATFORM, doubao_mod.PLATFORM) and source != "cockpit":
        existing_rows = store.imported_accounts(conn, platform)
        for a in picked:
            uid = str(a.get("uid") or "")
            aid = str(a.get("id") or a.get("account_id") or "")
            if not aid and uid:
                aid = (f"minimax_code_{hashlib.md5(uid.encode('utf-8')).hexdigest()}"
                       if platform == mm_mod.PLATFORM else uid)
            if not aid:
                continue
            old = next((r for r in existing_rows
                        if str(r.get("uid") or "") == uid or str(r.get("dedupe_key") or "") == uid
                        or str(r.get("account_id") or "") == aid), None)
            if old is None and platform == xhx_mod.PLATFORM:
                subj = xhx_mod.subject_of(a)
                if subj:
                    old = next((r for r in existing_rows
                                if (xhx_mod._jwt_subject(r.get("access_token") or "")
                                    or xhx_mod._jwt_subject(r.get("refresh_token") or "")) == subj),
                               None)
            if old is None and platform == doubao_mod.PLATFORM:
                a_extra = a.get("extra") if isinstance(a.get("extra"), dict) else {}
                ck = str(a_extra.get("cookie_key") or "")
                cu = str(a_extra.get("cookie_uid") or "")
                if ck or cu:
                    old = next((r for r in existing_rows
                                if isinstance(r.get("extra"), dict)
                                and ((ck and str(r["extra"].get("cookie_key") or "") == ck)
                                     or (cu and str(r["extra"].get("cookie_uid") or "") == cu))),
                               None)
            rexp = int(a.get("refresh_expires_at") or 0)
            if not rexp and old:
                rexp = int(old.get("refresh_expires_at") or 0)
            extra = dict((old or {}).get("extra") or {}) if isinstance((old or {}).get("extra"), dict) else {}
            src = "local" if platform == mm_mod.PLATFORM else str(a.get("source") or "local")
            if src not in ("local", "web", "json", "imported"):
                src = "local"
            extra.update({"region": a.get("region") or "cn", "source": src})
            if platform == doubao_mod.PLATFORM:
                a_extra = a.get("extra") if isinstance(a.get("extra"), dict) else {}
                for key in ("cookie_key", "cookie_uid", "profile", "profile_label",
                            "profile_raw", "avatar", "sec_user_id", "uid_tt_hash"):
                    val = a_extra.get(key)
                    if val is not None and val != "":
                        extra[key] = val
            if platform == mm_mod.PLATFORM:
                incoming_extra = a.get("extra") if isinstance(a.get("extra"), dict) else {}
                extra.update({k: v for k, v in incoming_extra.items() if v is not None})
                for key in (
                    "plan_type", "quota_raw", "auth_raw", "profile_raw", "status",
                    "status_reason", "quota_query_last_error", "quota_query_last_error_at",
                    "usage_updated_at", "last_checkin_time", "checkin_streak",
                    "checkin_rewards", "checkin_dates", "streak_bonus_days",
                    "streak_bonus_credit", "auth_file",
                ):
                    if a.get(key) is not None:
                        extra[key] = a[key]
            save_name = a.get("name") or (old or {}).get("name") or uid or aid
            save_dedupe = str((old or {}).get("dedupe_key") or uid or aid)
            save_aid = str((old or {}).get("account_id") or aid)
            save_uid = str((old or {}).get("uid") or uid)
            if platform == xhx_mod.PLATFORM:
                subj = xhx_mod.subject_of(a)
                if str(a.get("name") or "") in ("", uid, aid, subj) and (old or {}).get("name"):
                    save_name = (old or {}).get("name")
                if old is not None and subj:
                    t_aid = str(old.get("account_id") or "")
                    t_uid = str(old.get("uid") or "")
                    save_aid = t_aid if (t_aid and t_aid != subj) else (aid or t_aid or uid)
                    save_uid = t_uid if (t_uid and t_uid != subj) else (uid or t_uid or save_aid)
                    save_dedupe = str(old.get("dedupe_key") or save_dedupe)
            if platform == doubao_mod.PLATFORM:
                old_uid = str((old or {}).get("uid") or (old or {}).get("account_id") or "")
                if doubao_mod._is_fallback_uid(uid) and old_uid:
                    save_uid = old_uid
                    save_aid = str((old or {}).get("account_id") or old_uid)
                    save_dedupe = str((old or {}).get("dedupe_key") or save_dedupe)
                elif not doubao_mod._is_fallback_uid(uid) and uid:
                    save_uid = uid
                    save_aid = aid or uid
                    # 已有导入行时保留其 dedupe_key，避免升级为真实 UID 时新增一行而非覆盖原行。
                    if old is None:
                        save_dedupe = uid
                a_name = str(a.get("name") or "")
                a_label = str((a.get("extra") or {}).get("profile_label") or "") if isinstance(a.get("extra"), dict) else ""
                old_name = str((old or {}).get("name") or "")
                old_label = (str((old or {}).get("extra", {}).get("profile_label") or "")
                             if isinstance((old or {}).get("extra"), dict) else "")
                if (a_name in ("", uid, aid, old_uid, a_label, "豆包账号")
                        and old_name and old_name not in ("", old_uid, aid, str(old_label or ""), "豆包账号")):
                    save_name = old_name
            store.save_imported_account(conn, platform, {
                "dedupe_key": save_dedupe,
                "account_id": save_aid,
                "uid": save_uid,
                "name": save_name,
                "email": a.get("email") or (old or {}).get("email") or "",
                "access_token": a.get("access_token") or "",
                "refresh_token": a.get("refresh_token") or "",
                "token_type": a.get("token_type") or "Bearer",
                "expires_at": int(a.get("expires_at") or 0),
                "refresh_expires_at": rexp,
                "extra": extra,
            })
        if platform == mm_mod.PLATFORM:
            mm_mod.clear_cache()
            for a in picked:
                uid = str(a.get("uid") or "")
                aid = str(a.get("id") or a.get("account_id") or "")
                if not aid and uid:
                    aid = f"minimax_code_{hashlib.md5(uid.encode('utf-8')).hexdigest()}"
                if not (aid or uid):
                    continue
                try:
                    mm_mod.touch_last_used({"account_id": aid, "dedupe_key": uid or aid,
                                            "uid": uid})
                except Exception:
                    pass
        elif platform == doubao_mod.PLATFORM:
            doubao_mod.clear_cache()
        else:
            xhx_mod.clear_cache()
    before = {r["account_id"] for r in (store.load_accounts(conn).get(platform) or [])}
    quota_summary = _refresh_direct_after_import(conn, platform)
    after_rows = store.load_accounts(conn).get(platform) or []
    if quota_summary.get("error") and not after_rows:
        return {"ok": False, "error": "读取本机账号失败，请确认已登录本机客户端后重试"}
    after = {r["account_id"]: r for r in after_rows}
    results = []
    failed = 0
    for a in picked:
        aid = str(a.get("id") or a.get("uid") or "")
        row = after.get(aid)
        if row is None:
            # 同 UID 合并后本地沿用了已有账号 ID，按名字兜底匹配
            row = next((r for r in after.values() if r.get("name") == (a.get("name") or "")), None)
            if row:
                aid = row["account_id"]
        if row is None:
            action = "failed"
            failed += 1
        elif aid not in before:
            action = "imported"
        else:
            action = "kept"
        results.append({"id": aid, "uid": str(a.get("uid") or ""), "name": a.get("name") or aid, "action": action})
    once = lambda n: sum(1 for r in results if r["action"] == n)  # noqa: E731
    return {"ok": failed == 0, "platform": platform, "imported": once("imported"), "updated": once("updated"),
            "kept": once("kept"), "failed": failed, "deduped": deduped, "results": results,
            "quota_summary": quota_summary,
            **({"error": "部分账号未能同步到本地账号列表"} if failed else {})}


def _import_payload_direct(conn: sqlite3.Connection, platform: str, items: list) -> dict:
    from . import mm as mm_mod, store, wb as wb_mod
    now = int(time.time())
    cands: list[dict] = []
    snapshots: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        auth_raw = it.get("auth_raw") if isinstance(it.get("auth_raw"), dict) else {}
        auth_inner = auth_raw.get("auth") if isinstance(auth_raw.get("auth"), dict) else {}
        profile_raw = it.get("profile_raw") if isinstance(it.get("profile_raw"), dict) else {}
        raw_account = auth_raw.get("account") if isinstance(auth_raw.get("account"), dict) else {}
        if not profile_raw and raw_account:
            profile_raw = raw_account

        def pick_text(*vals) -> str:
            for val in vals:
                text = _cred_text(val)
                if text:
                    return text
            return ""

        def pick_val(*vals):
            for val in vals:
                if val is not None and val != "":
                    return val
            return None

        access = pick_text(
            it.get("access_token"), it.get("accessToken"), it.get("token"),
            auth_inner.get("accessToken"), auth_inner.get("access_token"),
            auth_raw.get("accessToken"), auth_raw.get("access_token"), auth_raw.get("token"))
        refresh_tok = pick_text(
            it.get("refresh_token"), it.get("refreshToken"),
            auth_inner.get("refreshToken"), auth_inner.get("refresh_token"),
            auth_raw.get("refreshToken"), auth_raw.get("refresh_token"))
        uid = str(pick_text(
            it.get("uid"), it.get("user_id"), auth_raw.get("uid"),
            profile_raw.get("uid"), raw_account.get("uid"), raw_account.get("id"),
            auth_inner.get("uid")) or "")
        aid = str(pick_text(it.get("id"), it.get("account_id")) or "")
        name = str(pick_text(
            it.get("name"), it.get("nickname"), profile_raw.get("nickname"),
            profile_raw.get("label"), it.get("email"), uid, aid) or "")
        exp_val = pick_val(
            it.get("expires_at"), it.get("expiresAt"),
            auth_inner.get("expiresAt"), auth_inner.get("expires_at"),
            auth_raw.get("expiresAt"), auth_raw.get("expires_at"))
        exp = _normalize_ms(exp_val) or _jwt_exp(access)
        if not exp:
            for obj in (auth_inner, auth_raw):
                try:
                    inc = int(obj.get("expiresIn") or obj.get("expires_in") or 0)
                    if inc > 0:
                        exp = now + inc
                        break
                except (TypeError, ValueError):
                    continue
        rexp_val = pick_val(
            it.get("refresh_expires_at"), it.get("refreshExpiresAt"),
            auth_inner.get("refreshExpiresAt"), auth_inner.get("refresh_expires_at"),
            auth_raw.get("refreshExpiresAt"), auth_raw.get("refresh_expires_at"))
        refresh_exp = _normalize_ms(rexp_val) or _jwt_exp(refresh_tok)
        if not refresh_exp:
            for obj in (auth_inner, auth_raw):
                try:
                    inc = int(obj.get("refreshExpiresIn") or obj.get("refresh_expires_in") or 0)
                    if inc > 0:
                        refresh_exp = now + inc
                        break
                except (TypeError, ValueError):
                    continue
        domain = pick_text(it.get("domain"), auth_inner.get("domain"), auth_raw.get("domain"))
        token_type = pick_text(
            it.get("token_type"), it.get("tokenType"), auth_inner.get("tokenType"),
            auth_inner.get("token_type"), auth_raw.get("tokenType"),
            auth_raw.get("token_type")) or "Bearer"
        profile_type = pick_text(
            it.get("profile_type"), profile_raw.get("type"), raw_account.get("type"))
        plan_type = pick_text(
            it.get("plan_type"), profile_raw.get("planType"),
            profile_raw.get("editionType"), auth_inner.get("planType"),
            auth_raw.get("planType"))
        payment_type = pick_text(it.get("payment_type"))
        last_refresh = _normalize_ms(pick_val(
            it.get("last_refresh_time"), it.get("lastRefreshTime"),
            auth_inner.get("lastRefreshTime"), auth_raw.get("lastRefreshTime")))
        eid = ""
        if platform in wb_mod.SUPPORTED:
            eid = wb_mod._account_enterprise(it, auth_raw, auth_inner, profile_raw,
                                             "enterprise_id", "enterpriseId")
        if access or refresh_tok:
            tok_hash = hashlib.sha1((access or refresh_tok).encode("utf-8")).hexdigest()[:12]
            if platform in wb_mod.SUPPORTED:
                dedupe_key = wb_mod.identity_dedupe_key(uid, eid) or aid or ("tok_" + tok_hash)
            else:
                dedupe_key = uid or aid or ("tok_" + tok_hash)
            account_id = aid or (uid if uid else "imp_" + tok_hash)
            extra = {}
            if platform == mm_mod.PLATFORM:
                extra["region"] = str(it.get("region") or "cn")
                for key in (
                    "plan_type", "quota_raw", "auth_raw", "profile_raw", "status",
                    "status_reason", "quota_query_last_error", "quota_query_last_error_at",
                    "usage_updated_at", "last_checkin_time", "checkin_streak",
                    "checkin_rewards", "checkin_dates", "streak_bonus_days",
                    "streak_bonus_credit", "last_used", "last_switched_at", "auth_file", "tags",
                ):
                    value = it.get(key)
                    if value is None and isinstance(raw_account, dict):
                        value = raw_account.get(key)
                    if value is not None:
                        extra[key] = value
                if not isinstance(extra.get("auth_raw"), dict) and auth_raw:
                    extra["auth_raw"] = auth_raw
                if not isinstance(extra.get("profile_raw"), dict) and profile_raw:
                    extra["profile_raw"] = profile_raw
            else:
                extra["domain"] = domain
                extra["refresh_expires_at"] = int(refresh_exp or 0)
                for mk, val in (("profile_type", profile_type),
                                ("plan_type", plan_type),
                                ("payment_type", payment_type)):
                    if val:
                        extra[mk] = str(val)
                if last_refresh:
                    extra["last_refresh_time"] = int(last_refresh)
                if eid:
                    extra["enterprise_id"] = eid
                ename = wb_mod._account_enterprise(it, auth_raw, auth_inner, profile_raw,
                                                   "enterprise_name", "enterpriseName")
                if ename:
                    extra["enterprise_name"] = ename
                if platform in wb_mod.SUPPORTED:
                    if auth_raw:
                        extra["auth_raw"] = auth_raw
                    if profile_raw:
                        extra["profile_raw"] = profile_raw
            cands.append({
                "dedupe_key": dedupe_key, "account_id": account_id, "uid": uid,
                "name": name or account_id, "email": str(it.get("email") or ""),
                "access_token": access, "refresh_token": refresh_tok,
                "token_type": token_type,
                "expires_at": exp, "refresh_expires_at": int(refresh_exp or 0), "extra": extra,
            })
        elif uid or aid or name:
            snap = {"uid": uid, "id": aid, "name": name}
            if platform in wb_mod.SUPPORTED:
                snap["enterprise_id"] = eid
                snap["enterprise_explicit"] = any(
                    key in obj
                    for obj in (it, auth_raw, auth_inner, profile_raw, raw_account)
                    if isinstance(obj, dict)
                    for key in ("enterprise_id", "enterpriseId")
                )
            snapshots.append(snap)
    if not cands and not snapshots:
        return {"ok": False, "error": "没有解析到有效账号：需要包含 access_token 等登录凭据，或输入本工具导出的账号 JSON"}

    groups: dict[str, list[dict]] = {}
    for c in cands:
        groups.setdefault(c["dedupe_key"], []).append(c)
    picked = [max(v, key=lambda x: _acct_score(x, now)) for v in groups.values()]
    deduped = len(cands) - len(picked)

    if platform == mm_mod.PLATFORM:
        existing_accs = mm_mod.read_accounts(force=True)
    else:
        existing_accs = wb_mod.read_accounts(platform, force=True)
    by_key: dict[str, dict] = {}
    for a in existing_accs:
        for k in (str(a.get("uid") or ""), str(a.get("id") or ""), str(a.get("dedupe_key") or "")):
            if k:
                by_key.setdefault(k, a)
        if platform in wb_mod.SUPPORTED:
            auid, aeid = wb_mod.account_identity(a)
            if auid:
                by_key.setdefault(wb_mod.identity_dedupe_key(auid, aeid), a)

    results = []
    for c0 in picked:
        c = dict(c0)
        if platform in wb_mod.SUPPORTED:
            c.setdefault("extra", {})["source"] = "json"
        if platform in wb_mod.SUPPORTED:
            cur = wb_mod.find_matching_account(
                existing_accs, c.get("uid") or "", wb_mod.account_enterprise(c),
                ids=[c["account_id"]], dedupe_key=c["dedupe_key"])
        else:
            cur = by_key.get(c["dedupe_key"]) or by_key.get(c["account_id"]) or by_key.get(c["uid"] or "")
        if cur is None:
            if platform in wb_mod.SUPPORTED:
                c_eid = wb_mod.account_enterprise(c)
                clash = by_key.get(c["account_id"])
                if clash is not None and wb_mod.account_identity(clash) != (
                        str(c.get("uid") or ""), c_eid):
                    if c_eid:
                        c["account_id"] = f"{c['account_id']}@{c_eid}"
            store.save_imported_account(conn, platform, c)
            by_key[c["account_id"]] = c
            by_key[c["dedupe_key"]] = c
            existing_accs.append(c)
            results.append({"id": c["account_id"], "uid": c["uid"], "name": c["name"], "action": "imported"})
        else:
            c["account_id"] = str(cur.get("id") or c.get("account_id") or "")
            c_score = _acct_score({**c, "source": "json"}, now)
            cur_score = _acct_score(cur, now)
            if c_score > cur_score or (c.get("refresh_token") and c.get("expires_at", 0) >= int(cur.get("expires_at") or 0)
                                       and str(c.get("access_token") or "") != str(cur.get("access_token") or "")):
                if platform in wb_mod.SUPPORTED:
                    extra = c.setdefault("extra", {})
                    for rk in ("auth_raw", "profile_raw"):
                        if not isinstance(extra.get(rk), dict) and isinstance(cur.get(rk), dict):
                            extra[rk] = cur[rk]
                store.save_imported_account(conn, platform, c)
                by_key[c["account_id"]] = c
                by_key[c["dedupe_key"]] = c
                existing_accs.append(c)
                results.append({"id": c["account_id"], "uid": c["uid"], "name": c["name"], "action": "updated"})
            else:
                results.append({"id": c["account_id"], "uid": c["uid"], "name": cur.get("name") or c["name"], "action": "kept"})

    # 仅粘贴了不含凭据的导出快照：确认这些账号在本地已存在即可
    if not cands:
        matched = 0
        for sn in snapshots:
            hit = None
            if platform in wb_mod.SUPPORTED:
                sn_id = str(sn.get("id") or "")
                id_matches = [a for a in existing_accs
                              if sn_id and str(a.get("id") or "") == sn_id]
                if len(id_matches) == 1:
                    hit = id_matches[0]
                elif sn.get("enterprise_explicit"):
                    hit = wb_mod.find_matching_account(
                        existing_accs, sn.get("uid") or "", sn.get("enterprise_id") or "")
                elif sn.get("uid"):
                    uid_matches = [a for a in existing_accs
                                   if str(a.get("uid") or "") == str(sn.get("uid") or "")]
                    hit = uid_matches[0] if len(uid_matches) == 1 else None
            else:
                hit = (by_key.get(sn.get("uid") or "") or by_key.get(sn.get("id") or "")
                       or next((a for a in existing_accs if a.get("name") == sn.get("name")), None))
            if hit:
                matched += 1
                results.append({"id": hit.get("id"), "uid": hit.get("uid") or "", "name": hit.get("name"), "action": "kept"})
        if not matched:
            return {"ok": False, "error": "输入的 JSON 不含登录凭据（access_token），且本机也没有匹配的账号，无法导入"}

    quota_summary = _refresh_direct_after_import(conn, platform) if (cands or results) else None
    once = lambda n: sum(1 for r in results if r["action"] == n)  # noqa: E731
    return {"ok": True, "platform": platform, "imported": once("imported"), "updated": once("updated"),
            "kept": once("kept"), "deduped": deduped, "results": results,
            "quota_summary": quota_summary}


def import_payload(conn: sqlite3.Connection, platform: str, obj) -> dict:
    """导入导出的 JSON（支持本工具格式、cockpit 风格账号数组与原始 TRAE storage.json）。"""
    if platform not in trae.PLATFORMS:
        from . import doubao as doubao_mod, mm as mm_mod, wb as wb_mod, xiaohuanxiong as xhx_mod
        if platform == doubao_mod.PLATFORM:
            if isinstance(obj, str):
                _items = [obj]
            elif isinstance(obj, dict):
                _items = obj.get("accounts") if isinstance(obj.get("accounts"), list) else [obj]
            elif isinstance(obj, list):
                _items = obj
            else:
                _items = []
            return _import_payload_doubao(conn, _items)
        if isinstance(obj, dict):
            _items = obj.get("accounts") if isinstance(obj.get("accounts"), list) else [obj]
        elif isinstance(obj, list):
            _items = obj
        else:
            _items = []
        if platform == xhx_mod.PLATFORM:
            return _import_payload_xiaohuanxiong(conn, _items)
        if not (platform == mm_mod.PLATFORM or platform in wb_mod.SUPPORTED):
            return {"ok": False, "error": "该平台暂不支持导入 JSON"}
        if isinstance(obj, dict):
            items = obj.get("accounts") if isinstance(obj.get("accounts"), list) else [obj]
        elif isinstance(obj, list):
            items = obj
        else:
            return {"ok": False, "error": "JSON 格式无法识别"}
        return _import_payload_direct(conn, platform, items)
    if isinstance(obj, dict):
        items = obj.get("accounts") if isinstance(obj.get("accounts"), list) else [obj]
    elif isinstance(obj, list):
        items = obj
    else:
        return {"ok": False, "error": "JSON 格式无法识别"}
    now = int(time.time())
    cands: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        declared_platform = str(it.get("platform") or "").strip()
        if declared_platform and declared_platform not in trae.PLATFORMS:
            continue
        target_plat = it.get("platform") if it.get("platform") in trae.PLATFORMS else platform
        if any(isinstance(k, str) and (k.startswith("iCubeAuthInfo://") or k.startswith("iCubeServerData://")) for k in it.keys()):
            parsed = _parse_trae_storage_root(it, target_plat)
            if parsed and parsed.get("platform") in trae.PLATFORMS:
                parsed["cockpit_id"] = it.get("cockpit_id") or it.get("id")
                cands.append(parsed)
                continue
        extra = it.get("extra") if isinstance(it.get("extra"), dict) else {}
        raw = it.get("trae_auth_raw") or extra.get("trae_auth_raw")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = None
        auth = raw if isinstance(raw, dict) else {}
        access = _cred_text(it.get("access_token") or auth.get("accessToken") or auth.get("token"))
        refresh = _cred_text(it.get("refresh_token") or auth.get("refreshToken"))
        claims = _jwt_claims(access).get("data")
        token_uid = claims.get("id") if isinstance(claims, dict) else None
        uid = str(it.get("uid") or it.get("user_id") or token_uid or "")
        if not uid or (not access and not refresh):
            continue
        pl = str(it.get("plan") or it.get("plan_type") or "")
        expires = it.get("expires_at")
        refresh_expires = it.get("refresh_expires_at")
        exp = _normalize_ms(expires) or trae._parse_iso_ts(expires) or _jwt_exp(access)
        dkp = auth.get("deviceKeyPair") if isinstance(auth.get("deviceKeyPair"), dict) else {}
        device_key = str(it.get("device_key") or dkp.get("privateKeyPEM") or "")
        raw_extra = dict(extra)
        for key, src in (("trae_auth_raw", auth or extra.get("trae_auth_raw")),
                         ("trae_profile_raw", it.get("trae_profile_raw") or extra.get("trae_profile_raw")),
                         ("trae_server_raw", it.get("trae_server_raw") or extra.get("trae_server_raw")),
                         ("trae_entitlement_raw", it.get("trae_entitlement_raw") or extra.get("trae_entitlement_raw")),
                         ("trae_usage_raw", it.get("trae_usage_raw") or extra.get("trae_usage_raw")),
                         ("trae_usertag_raw", it.get("trae_usertag_raw") or extra.get("trae_usertag_raw")),
                         ("api_host", it.get("api_host") or extra.get("api_host") or auth.get("host")),
                         ("login_host", extra.get("login_host") or auth.get("loginHost")),
                         ("login_region", extra.get("login_region") or auth.get("loginRegion")),
                         ("client_id", extra.get("client_id") or auth.get("authClientId"))):
            if src not in (None, "") and key not in raw_extra:
                raw_extra[key] = src
        plat_guess = _trae_platform_from_record(it, auth, target_plat)
        if plat_guess not in trae.PLATFORMS:
            continue
        di = auth.get("deviceInfo") if isinstance(auth.get("deviceInfo"), dict) else {}
        cands.append({
            "cockpit_id": it.get("cockpit_id") or it.get("id"), "uid": uid,
            "platform": plat_guess,
            "name": str(it.get("name") or it.get("nickname") or uid), "email": str(it.get("email") or ""),
            "plan": pl, "plan_reset_at": _normalize_ts(it.get("plan_reset_at")
                                                       or extra.get("plan_reset_at")),
            "access_token": access, "refresh_token": refresh or None,
            "token_type": str(it.get("token_type") or auth.get("tokenType") or "Bearer"),
            "device_id": str(it.get("device_id") or di.get("DeviceID") or ""),
            "machine_id": str(it.get("machine_id") or di.get("MachineID") or ""),
            "device_key": device_key, "expires_at": exp,
            "refresh_expires_at": (_normalize_ms(refresh_expires)
                                   or trae._parse_iso_ts(refresh_expires)
                                   or _normalize_ms(auth.get("refreshExpiredAt"))),
            "status": str(it.get("status") or ("invalid" if extra.get("reauth_required") else "ok")),
            "status_reason": str(it.get("status_reason") or extra.get("status_reason") or ""),
            "last_used": _normalize_ms(it.get("last_used") or extra.get("last_used")),
            "extra": raw_extra,
        })
    if not cands:
        return {"ok": False, "error": "没有解析到有效的 TRAE 账号（需要包含 uid 和 access_token/refresh_token）"}
    groups: dict[tuple[str, str], list[dict]] = {}
    for c in cands:
        groups.setdefault((c.get("platform") or platform, c["uid"]), []).append(c)
    picked = [max(v, key=lambda x: _effective_score(x, now)) for v in groups.values()]
    results, touched = [], []
    for c in picked:
        r = _merge_one(conn, c, now, "json", platform=c.get("platform") or platform)
        results.append(r)
        if r["action"] in ("imported", "updated"):
            touched.append(r["id"])
    refresh = _refresh_after_import(conn, touched) if touched else {}
    for r in results:
        r["refresh"] = refresh.get(r["id"])
    count = lambda a: sum(1 for r in results if r["action"] == a)  # noqa: E731
    quota_summary = _refresh_summary(refresh)
    return {"ok": True, "platform": platform, "imported": count("imported"), "updated": count("updated"),
            "kept": count("kept"), "deduped": len(cands) - len(picked), "results": results,
            "quota_summary": quota_summary}


# ---------------- 导出 ----------------

def _export_filename(platform: str) -> str:
    return f"{platform}_accounts_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"


def _import_payload_xiaohuanxiong(conn: sqlite3.Connection, items: list) -> dict:
    """JSON 导入小浣熊 token / cookie（支持本工具导出格式或手写 access_token / xhx_token）。"""
    from . import store, xiaohuanxiong as xhx_mod
    results = []
    imported = updated = kept = skipped = 0
    after_items = []

    def _cred_rank(access, refresh, exp, rexp, now_ts: int) -> tuple:
        access_s, refresh_s = str(access or ""), str(refresh or "")
        exp_i, rexp_i = int(exp or 0), int(rexp or 0)
        live = bool(access_s) and (not exp_i or exp_i > now_ts)
        ref_live = bool(refresh_s) and (not rexp_i or rexp_i > now_ts)
        if live:
            return (2, exp_i, 1 if ref_live else 0, rexp_i)
        if ref_live:
            return (1, exp_i, 1 if access_s else 0, rexp_i)
        return (0, exp_i, 1 if access_s else 0, 1 if refresh_s else 0)

    # 预先按 uid / account_id / dedupe_key / JWT 主体建立索引，避免逐条查询造成 O(N^2)。
    by_key: dict[str, dict] = {}

    def _index_row(row: dict) -> None:
        for k in (row.get("dedupe_key"), row.get("account_id"), row.get("uid")):
            if k:
                by_key[str(k)] = row
        subj = xhx_mod.subject_of({"access_token": row.get("access_token") or "",
                                   "refresh_token": row.get("refresh_token") or ""})
        if subj:
            by_key["subj:" + subj] = row

    for r in store.imported_accounts(conn, xhx_mod.PLATFORM):
        for k in (r.get("dedupe_key"), r.get("account_id"), r.get("uid")):
            if k:
                by_key.setdefault(str(k), r)
        subj = xhx_mod.subject_of({"access_token": r.get("access_token") or "",
                                   "refresh_token": r.get("refresh_token") or ""})
        if subj:
            by_key.setdefault("subj:" + subj, r)
    for raw in items:
        if isinstance(raw, dict):
            # 导出摘要/快照如果没有凭据则跳过
            payload = raw
        elif isinstance(raw, str):
            payload = raw
        else:
            skipped += 1
            continue
        acc = xhx_mod.parse_token_input(payload)
        if not acc:
            skipped += 1
            results.append({"id": "", "uid": "", "name": "", "action": "skipped",
                            "error": "缺少可用的 access_token / xhx_token"})
            continue
        uid = acc["uid"]
        old = by_key.get(uid) or by_key.get(acc["id"])
        if old is None:
            subj = xhx_mod.subject_of(acc)
            if subj:
                old = by_key.get("subj:" + subj)
            if old is not None:
                canon = str(old.get("uid") or old.get("account_id") or uid).strip()
                if canon:
                    uid = canon
                    acc["id"] = canon
                    acc["uid"] = canon
        dedupe_key = str((old or {}).get("dedupe_key") or uid)
        dedupe_key = str((old or {}).get("dedupe_key") or uid)
        if not acc.get("refresh_token") and old:
            acc["refresh_token"] = str(old.get("refresh_token") or "")
        rexp = int(acc.get("refresh_expires_at") or 0)
        if not rexp and old:
            rexp = int(old.get("refresh_expires_at") or 0)
        source = str((payload.get("source") if isinstance(payload, dict) else "") or acc.get("source") or "web")
        if source not in ("local", "web", "json", "imported"):
            source = "web"
        save_name = acc.get("name") or (old or {}).get("name") or uid
        subj = xhx_mod.subject_of(acc)
        if old:
            if str(acc.get("name") or "") in ("", uid, str(acc.get("id") or ""), subj) and old.get("name"):
                save_name = old.get("name")
        now_ts = int(time.time())
        if old:
            old_rank = _cred_rank(old.get("access_token"), old.get("refresh_token"),
                                  old.get("expires_at"), old.get("refresh_expires_at"), now_ts)
            new_rank = _cred_rank(acc.get("access_token"), acc.get("refresh_token"),
                                  acc.get("expires_at"), rexp, now_ts)
            if old_rank > new_rank:
                kept += 1
                results.append({"id": str(old.get("account_id") or acc["id"]), "uid": uid,
                                "name": old.get("name") or save_name, "action": "kept"})
                continue
        # 已有数值规范账号 ID 时保留；旧行仍是 JWT sub 且新凭据更优时升级为数值 ID。
        t_aid = str((old or {}).get("account_id") or "")
        t_uid = str((old or {}).get("uid") or "")
        save_aid = t_aid if (t_aid and t_aid != subj) else (acc["id"] or t_aid or uid)
        save_uid = t_uid if (t_uid and t_uid != subj) else (uid or t_uid or save_aid)
        dedupe_key = str((old or {}).get("dedupe_key") or dedupe_key or save_uid or save_aid)
        old_extra = (old or {}).get("extra")
        extra = dict(old_extra) if isinstance(old_extra, dict) else {}
        extra.update({"region": "cn", "source": source})
        saved = {
            "dedupe_key": dedupe_key,
            "account_id": save_aid,
            "uid": save_uid,
            "name": save_name,
            "email": acc.get("email") or (old or {}).get("email") or "",
            "access_token": acc.get("access_token") or "",
            "refresh_token": acc.get("refresh_token") or "",
            "token_type": "Bearer",
            "expires_at": int(acc.get("expires_at") or 0),
            "refresh_expires_at": rexp,
            "extra": extra,
        }
        store.save_imported_account(conn, xhx_mod.PLATFORM, saved)
        if old:
            old.update(saved)
            _index_row(old)
            updated += 1
            action = "updated"
        else:
            _index_row(saved)
            imported += 1
            action = "imported"
        results.append({"id": save_aid, "uid": save_uid,
                        "name": save_name or acc.get("name") or uid, "action": action})
        after_items.append(acc)
    if not after_items and not kept:
        return {"ok": False, "error": "没有解析到有效账号：需要包含 access_token / xhx_token 或本工具导出的账号 JSON",
                "results": results, "imported": 0, "updated": 0, "kept": 0, "platform": xhx_mod.PLATFORM}
    if not after_items:
        return {"ok": True, "platform": xhx_mod.PLATFORM, "imported": imported, "updated": updated,
                "kept": kept, "skipped": skipped, "results": results,
                "quota_summary": {"refreshed": False, "accounts": 0, "available": 0,
                                  "invalid": 0, "failed": 0}}
    xhx_mod.clear_cache()
    quota_summary = _refresh_direct_after_import(conn, xhx_mod.PLATFORM)
    return {"ok": True, "platform": xhx_mod.PLATFORM, "imported": imported, "updated": updated,
            "kept": kept, "skipped": skipped, "results": results, "quota_summary": quota_summary}


def _import_payload_doubao(conn: sqlite3.Connection, items: list) -> dict:
    """JSON 导入豆包 Cookie（支持 TokenDeck 导出、Cookie 数组、Cookie 头字符串）。"""
    from . import doubao as doubao_mod, store
    now_ts = int(time.time())
    results: list[dict] = []
    imported = updated = kept = skipped = 0
    after_items: list[dict] = []
    by_key: dict[str, dict] = {}

    def _index_row(row: dict) -> None:
        for k in ("dedupe_key", "account_id", "uid"):
            if row.get(k):
                by_key.setdefault(str(row[k]), row)
        extra = row.get("extra")
        if isinstance(extra, str):
            try:
                extra = json.loads(extra or "{}")
            except (TypeError, ValueError):
                extra = {}
        if isinstance(extra, dict):
            if extra.get("cookie_key"):
                by_key.setdefault("ck:" + str(extra["cookie_key"]), row)
            if extra.get("cookie_uid"):
                by_key.setdefault("cu:" + str(extra["cookie_uid"]), row)

    for row in store.imported_accounts(conn, doubao_mod.PLATFORM):
        _index_row(row)

    def _rank(acc: dict) -> tuple:
        cookies = doubao_mod.parse_cookie_header(acc.get("access_token") or "")
        exp = int(acc.get("expires_at") or 0)
        live = 1 if (not exp or exp > now_ts) else 0
        real = 0 if doubao_mod._is_fallback_uid(acc.get("uid")) else 1
        return (live, real, exp, 1 if cookies.get("sessionid") else 0)

    for raw in items:
        source = "json"
        if isinstance(raw, dict):
            src = str(raw.get("source") or "json")
            if src in ("local", "web", "json", "imported"):
                source = src
        acc = doubao_mod.parse_token_input(raw, source=source)
        if not acc:
            skipped += 1
            results.append({"id": "", "uid": "", "name": "", "action": "skipped",
                            "error": "缺少可用的豆包 Cookie（需要 sessionid 等登录 Cookie）"})
            continue
        if doubao_mod._is_fallback_uid(acc.get("uid")) or not acc.get("name"):
            try:
                acc = doubao_mod.enrich_account(acc, timeout=6)
            except Exception:
                pass
        uid = str(acc.get("uid") or "")
        aid = str(acc.get("account_id") or uid)
        extra_in = acc.get("extra") if isinstance(acc.get("extra"), dict) else {}
        ck = str(extra_in.get("cookie_key") or "")
        cu = str(extra_in.get("cookie_uid") or "")
        old = (by_key.get(uid) or by_key.get(aid)
               or (by_key.get("ck:" + ck) if ck else None)
               or (by_key.get("cu:" + cu) if cu else None))
        old_extra = (old or {}).get("extra") if isinstance((old or {}).get("extra"), dict) else {}
        old_uid = str((old or {}).get("uid") or (old or {}).get("account_id") or "")
        old_header = str((old or {}).get("access_token") or "")
        if old and old_header == str(acc.get("access_token") or "") and old_uid == uid:
            kept += 1
            results.append({"id": str(old.get("account_id") or aid), "uid": old_uid or uid,
                            "name": (old or {}).get("name") or acc.get("name") or uid,
                            "action": "kept"})
            continue
        if old and _rank(old) > _rank(acc):
            kept += 1
            results.append({"id": str(old.get("account_id") or aid), "uid": old_uid or uid,
                            "name": (old or {}).get("name") or acc.get("name") or uid,
                            "action": "kept"})
            continue
        extra = dict(old_extra)
        extra.update({k: v for k, v in extra_in.items() if v not in (None, "")})
        extra.setdefault("region", "cn")
        extra["source"] = source
        real_new = not doubao_mod._is_fallback_uid(uid)
        if real_new:
            save_uid = uid
            save_aid = aid or uid
            # 已有导入行时沿用其 dedupe_key，确保 upsert 覆盖原行而不是新增重复行。
            save_dedupe = (str(old.get("dedupe_key")) if old and old.get("dedupe_key") else uid)
        elif old and old_uid:
            save_uid = old_uid
            save_aid = str(old.get("account_id") or old_uid)
            save_dedupe = str(old.get("dedupe_key") or save_aid)
        else:
            save_uid = uid
            save_aid = aid or uid
            save_dedupe = str((old or {}).get("dedupe_key") or save_aid)
        acc_name = str(acc.get("name") or "")
        old_name = str((old or {}).get("name") or "")
        a_label = str(extra_in.get("profile_label") or "")
        old_label = str(old_extra.get("profile_label") or "")
        if (acc_name in ("", uid, aid, a_label, "豆包账号")
                and old_name and old_name not in ("", old_uid, old_label, "豆包账号")):
            save_name = old_name
        else:
            save_name = acc_name or old_name or a_label or "豆包账号"
        saved = {
            "dedupe_key": save_dedupe,
            "account_id": save_aid,
            "uid": save_uid,
            "name": save_name,
            "email": acc.get("email") or (old or {}).get("email") or "",
            "access_token": acc.get("access_token") or "",
            "refresh_token": "",
            "token_type": "Cookie",
            "expires_at": int(acc.get("expires_at") or 0),
            "refresh_expires_at": 0,
            "extra": extra,
        }
        store.save_imported_account(conn, doubao_mod.PLATFORM, saved)
        row = {"account_id": save_aid, "dedupe_key": save_dedupe, "uid": save_uid,
               "name": save_name, "email": saved["email"],
               "access_token": saved["access_token"], "expires_at": saved["expires_at"],
               "extra": extra}
        if old:
            old.update(row)
            for k in (save_dedupe, save_aid, save_uid):
                if k:
                    by_key[k] = old
            if ck:
                by_key["ck:" + ck] = old
            if cu:
                by_key["cu:" + cu] = old
            updated += 1
            action = "updated"
        else:
            _index_row(row)
            for k in (save_dedupe, save_aid, save_uid):
                if k:
                    by_key[k] = row
            imported += 1
            action = "imported"
        results.append({"id": save_aid, "uid": save_uid, "name": save_name, "action": action})
        after_items.append(saved)
    if not after_items and not kept:
        return {"ok": False,
                "error": "没有解析到有效账号：需要包含豆包 Cookie（sessionid 等）或本工具导出的账号 JSON",
                "results": results, "imported": 0, "updated": 0, "kept": 0,
                "platform": doubao_mod.PLATFORM}
    if not after_items:
        return {"ok": True, "platform": doubao_mod.PLATFORM, "imported": imported,
                "updated": updated, "kept": kept, "skipped": skipped, "results": results,
                "quota_summary": {"refreshed": False, "accounts": 0, "available": 0,
                                  "invalid": 0, "failed": 0}}
    doubao_mod.clear_cache()
    quota_summary = _refresh_direct_after_import(conn, doubao_mod.PLATFORM)
    return {"ok": True, "platform": doubao_mod.PLATFORM, "imported": imported,
            "updated": updated, "kept": kept, "skipped": skipped, "results": results,
            "quota_summary": quota_summary}


def _export_item_keys(item: dict) -> set[str]:
    return {str(item.get("id") or "").strip(), str(item.get("uid") or "").strip()} - {""}


def _export_item_id(item: dict) -> str:
    return str(item.get("id") or item.get("uid") or "").strip()


def _filter_export_items(items: list[dict], ids) -> tuple[list[dict], dict]:
    """按请求的账号 ID / UID 选择导出项，并生成不写入导出文件的报告。"""
    explicit = ids is not None
    if isinstance(ids, str):
        wanted = [x.strip() for x in ids.replace("，", ",").split(",") if x.strip()]
    elif isinstance(ids, (list, tuple, set)):
        wanted = [str(x).strip() for x in ids if str(x).strip()]
    else:
        wanted = []
    wanted = list(dict.fromkeys(wanted))
    if not wanted:
        if explicit:
            excluded = [_export_item_id(it) for it in items if _export_item_id(it)]
            return [], {
                "requestedIds": [],
                "exportedIds": [],
                "excludedIds": excluded,
                "failedIds": [],
                "exported": 0,
            }
        exported_ids = [_export_item_id(it) for it in items if _export_item_id(it)]
        return items, {
            "requestedIds": [],
            "exportedIds": exported_ids,
            "excludedIds": [],
            "failedIds": [],
            "exported": len(items),
        }
    wanted_set = set(wanted)
    matched: list[dict] = []
    selected: set[int] = set()
    for idx, item in enumerate(items):
        if _export_item_keys(item) & wanted_set:
            matched.append(item)
            selected.add(idx)
    matched_keys: set[str] = set()
    for item in matched:
        matched_keys |= _export_item_keys(item)
    excluded = [_export_item_id(it) for idx, it in enumerate(items)
                if idx not in selected and _export_item_id(it)]
    failed = [wid for wid in wanted if wid not in matched_keys]
    return matched, {
        "requestedIds": wanted,
        "exportedIds": [_export_item_id(it) for it in matched if _export_item_id(it)],
        "excludedIds": excluded,
        "failedIds": failed,
        "exported": len(matched),
    }


def export_accounts(conn: sqlite3.Connection, platform: str, ids=None) -> dict:
    """导出某平台的账号 JSON。托管平台导出可重新导入的完整数据（含凭据）；只读平台导出脱敏快照。"""
    now_iso = datetime.now().isoformat(timespec="seconds")
    if platform in trae.PLATFORMS:
        rows = [store.decrypt_managed_row(dict(r)) for r in conn.execute(
            "SELECT * FROM my_accounts WHERE platform = ? ORDER BY created_at", (platform,)).fetchall()]
        items = []
        for r in rows:
            try:
                extra = json.loads(r.get("extra") or "{}")
            except (TypeError, ValueError):
                extra = {}
            try:
                cd = json.loads(r.get("credits_json") or "null") or {}
            except (TypeError, ValueError):
                cd = {}
            items.append({
                "id": r.get("id"), "kind": "trae", "platform": platform,
                "uid": r.get("uid"), "name": r.get("name"),
                "email": r.get("email") or "", "plan": cd.get("plan") or extra.get("plan_type") or "",
                "access_token": r.get("access_token"), "refresh_token": r.get("refresh_token"),
                "token_type": r.get("token_type") or "Bearer",
                "expires_at": int(r.get("expires_at") or 0),
                "refresh_expires_at": int(r.get("refresh_expires_at") or 0),
                "plan_type": r.get("plan_type") or extra.get("plan_type") or "",
                "plan_reset_at": int(r.get("plan_reset_at") or extra.get("plan_reset_at") or 0),
                "device_id": r.get("device_id") or "", "machine_id": r.get("machine_id") or "",
                "device_key": r.get("device_key") or "",
                "trae_auth_raw": extra.get("trae_auth_raw"),
                "trae_profile_raw": extra.get("trae_profile_raw"),
                "trae_entitlement_raw": extra.get("trae_entitlement_raw"),
                "trae_usage_raw": extra.get("trae_usage_raw"),
                "trae_server_raw": extra.get("trae_server_raw"),
                "trae_usertag_raw": extra.get("trae_usertag_raw") or extra.get("usertag") or "",
                "status": r.get("status"),
                "status_reason": r.get("status_reason") or "",
                "quota_query_last_error": r.get("quota_query_last_error") or "",
                "quota_query_last_error_at": int(r.get("quota_query_last_error_at") or 0),
                "usage_updated_at": int(r.get("usage_updated_at") or 0),
                "last_used": int(r.get("last_used") or 0),
                "last_switched_at": int(r.get("last_switched_at") or 0),
                "credits": r.get("credits"),
                "last_checkin_date": r.get("last_checkin_date"),
                "last_checkin_status": r.get("last_checkin_status"),
                "user_id": r.get("uid"),
                "extra": extra,
            })
        items, report = _filter_export_items(items, ids)
        doc = {"format": "tokenwool-accounts-v1", "exported_at": now_iso, "platform": platform,
               "platform_label": trae.platform_info(platform).get("label") or "TRAE",
               "count": len(items), "accounts": items}
        return {"filename": _export_filename(platform), "count": len(items), "sensitive": True,
                "platform": platform, "json": json.dumps(doc, ensure_ascii=False, indent=2),
                **report}
    # 非托管平台：导出可重新导入的完整账号（含登录凭据）；其它未适配平台导出额度快照
    from . import doubao as doubao_mod, mm as mm_mod, wb as wb_mod, xiaohuanxiong as xhx_mod
    if platform == doubao_mod.PLATFORM:
        accs = doubao_mod.read_accounts(force=True)
        snap = {r["account_id"]: r for r in (store.load_accounts(conn).get(platform) or [])}
        items = []
        for a in accs:
            aid = a.get("id") or a.get("uid") or ""
            q = (snap.get(aid) or {}).get("quota") or {}
            extra = a.get("extra") if isinstance(a.get("extra"), dict) else {}
            item = {
                "kind": "doubao", "platform": platform, "id": aid,
                "uid": a.get("uid") or aid, "name": a.get("name") or aid,
                "email": a.get("email") or "",
                "access_token": a.get("access_token") or "",
                "refresh_token": "",
                "token_type": "Cookie",
                "source": a.get("source") or "local",
                "expires_at": int(a.get("expires_at") or 0),
                "refresh_expires_at": 0,
                "remaining": q.get("remaining"), "total": q.get("total"),
                "next_expiry": q.get("next_expiry") or "",
            }
            if isinstance(extra.get("profile_raw"), dict):
                item["profile_raw"] = extra["profile_raw"]
            items.append(item)
        items, report = _filter_export_items(items, ids)
        doc = {"format": "tokenwool-accounts-v1", "exported_at": now_iso, "platform": platform,
               "platform_label": "豆包", "count": len(items), "accounts": items}
        return {"filename": _export_filename(platform), "count": len(items), "sensitive": True,
                "platform": platform, "json": json.dumps(doc, ensure_ascii=False, indent=2),
                **report}
    if platform == xhx_mod.PLATFORM:
        accs = xhx_mod.read_accounts(force=True)
        snap = {r["account_id"]: r for r in (store.load_accounts(conn).get(platform) or [])}
        items = []
        for a in accs:
            aid = a.get("id") or a.get("uid") or ""
            q = (snap.get(aid) or {}).get("quota") or {}
            items.append({
                "kind": "xiaohuanxiong", "platform": platform, "id": aid,
                "uid": a.get("uid") or aid, "name": a.get("name") or aid,
                "email": a.get("email") or "",
                "access_token": a.get("access_token") or "",
                "refresh_token": a.get("refresh_token") or "",
                "source": a.get("source") or "local",
                "expires_at": int(a.get("expires_at") or 0),
                "refresh_expires_at": int(a.get("refresh_expires_at") or 0),
                "remaining": q.get("remaining"), "total": q.get("total"),
                "next_expiry": q.get("next_expiry") or "",
            })
        items, report = _filter_export_items(items, ids)
        doc = {"format": "tokenwool-accounts-v1", "exported_at": now_iso, "platform": platform,
               "platform_label": "商汤小浣熊", "count": len(items), "accounts": items}
        return {"filename": _export_filename(platform), "count": len(items), "sensitive": True,
                "platform": platform, "json": json.dumps(doc, ensure_ascii=False, indent=2),
                **report}
    if platform == mm_mod.PLATFORM or platform in wb_mod.SUPPORTED:
        # 导出的是工具运行时实际使用的账号副本；MiniMax 不再回读 Cockpit 目录。
        accs = mm_mod.read_accounts(force=True) if platform == mm_mod.PLATFORM \
            else wb_mod.read_accounts(platform, force=True)
        snap = {r["account_id"]: r for r in (store.load_accounts(conn).get(platform) or [])}
        label = {"minimaxcode": "MiniMax Code", "workbuddy": "WorkBuddy 国内版", "workbuddy_ai": "WorkBuddy 国际版",
                 "codebuddy_cn": "WorkBuddy Code 国内版", "codebuddy": "WorkBuddy Code 国际版"}.get(platform, platform)
        items = []
        for a in accs:
            aid = a.get("id") or a.get("uid") or ""
            q = (snap.get(aid) or {}).get("quota") or {}
            it = {
                "kind": "minimax" if platform == mm_mod.PLATFORM else "wb",
                "platform": platform, "id": aid, "uid": a.get("uid") or "",
                "name": a.get("name"), "email": a.get("email") or "",
                "access_token": a.get("access_token") or "",
                "refresh_token": a.get("refresh_token") or "",
                "token_type": a.get("token_type") or "Bearer",
                "expires_at": int(a.get("expires_at") or 0),
                "refresh_expires_at": int(a.get("refresh_expires_at") or 0),
                "remaining": q.get("remaining"), "total": q.get("total"), "next_expiry": q.get("next_expiry") or "",
            }
            if platform == mm_mod.PLATFORM:
                it["region"] = a.get("region") or "cn"
                for key in (
                    "plan_type", "quota_raw", "auth_raw", "profile_raw", "status",
                    "status_reason", "quota_query_last_error", "quota_query_last_error_at",
                    "usage_updated_at", "last_checkin_time", "checkin_streak",
                    "checkin_rewards", "checkin_dates", "streak_bonus_days",
                    "streak_bonus_credit", "last_used", "last_switched_at", "auth_file", "tags",
                ):
                    if a.get(key) is not None:
                        it[key] = a[key]
                it["quota"] = q
            else:
                it["domain"] = a.get("domain") or ""
                it["enterprise_id"] = str(a.get("enterprise_id") or "")
                if a.get("enterprise_name"):
                    it["enterprise_name"] = a.get("enterprise_name")
                for mk in ("profile_type", "plan_type", "payment_type"):
                    if a.get(mk):
                        it[mk] = a.get(mk)
                if a.get("last_refresh_time"):
                    it["last_refresh_time"] = int(a.get("last_refresh_time") or 0)
                # 保留原始会话快照（与 Cockpit 导出格式一致），导入/恢复后可继续保留完整授权字段。
                for rk in ("auth_raw", "profile_raw"):
                    if isinstance(a.get(rk), dict) and a.get(rk):
                        it[rk] = a[rk]
            items.append(it)
        items, report = _filter_export_items(items, ids)
        doc = {"format": "tokenwool-accounts-v1", "exported_at": now_iso, "platform": platform,
               "platform_label": label, "count": len(items), "accounts": items}
        return {"filename": _export_filename(platform), "count": len(items), "sensitive": True,
                "platform": platform, "json": json.dumps(doc, ensure_ascii=False, indent=2),
                **report}
    rows = store.load_accounts(conn).get(platform) or []
    items = []
    for a in rows:
        q = a.get("quota") or {}
        items.append({
            "platform": platform, "id": a.get("account_id"), "name": a.get("name"), "plan": a.get("plan") or "",
            "remaining": q.get("remaining"), "total": q.get("total"), "next_expiry": q.get("next_expiry") or "",
            "status": q.get("status") or "", "updated_at": a.get("updated_at") or "",
        })
    items, report = _filter_export_items(items, ids)
    doc = {"format": "tokenwool-snapshot-v1", "exported_at": now_iso, "platform": platform,
           "count": len(items), "readonly": True, "accounts": items}
    return {"filename": _export_filename(platform), "count": len(items), "sensitive": False,
            "platform": platform, "json": json.dumps(doc, ensure_ascii=False, indent=2),
            **report}


_REDACT_KEYS = set(SECRET_FIELDS) | {
    "accessToken", "refreshToken", "access_token", "refresh_token", "token",
    "AccessToken", "RefreshToken", "Token", "Access_Token", "IdToken",
    "idToken", "id_token", "refreshExpiresAt", "refreshExpiresIn",
    "cookie", "Cookie", "cookies", "Authorization", "authorization",
    "x-cloudide-token", "privateKeyPEM", "private_key_pem", "deviceKeyPair",
}


def _redact_doc(o):
    if isinstance(o, list):
        return [_redact_doc(x) for x in o]
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k in _REDACT_KEYS:
                out[k] = ""
            else:
                out[k] = _redact_doc(v)
        return out
    return o


def save_export(conn: sqlite3.Connection, platform: str, masked: bool = False, ids=None) -> dict:
    res = export_accounts(conn, platform, ids=ids)
    text = res["json"]
    if masked and res.get("sensitive"):
        try:
            doc = _redact_doc(json.loads(text))
            doc["masked"] = True
            text = json.dumps(doc, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            pass
    try:
        os.makedirs(EXPORT_DIR, exist_ok=True)
        path = os.path.join(EXPORT_DIR, res["filename"])
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return {"ok": True, "path": path, "filename": res["filename"], "count": res["count"],
                "masked": bool(masked and res.get("sensitive"))}
    except OSError as exc:
        return {"ok": False, "error": f"保存失败：{exc}"}

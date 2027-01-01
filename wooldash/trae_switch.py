"""TRAE 国内版（Trae CN）桌面客户端账号切换（对齐 Cockpit ``switch_trae``）。

流程：

1. 取本工具托管库里的目标账号，过期时按现有规则续期（续期失败仍按 Cockpit 语义
   使用本地缓存登录态，避免因网络问题完全无法切号）；
2. 读取 ``Trae CN/User/globalStorage/storage.json``，确认客户端已关闭；
3. 备份后重写 ``iCubeAuthInfo://icube.cloudide``（``tc`` 信封加密的登录态）、
   ``iCubeAuthInfo://icube-dc:<device_id>``（设备密钥对）与
   ``iCubeAuthInfo://usertag``（UID → 区域标签映射）；
4. 写入后解密回读校验，失败恢复备份并重新拉起原客户端；成功后重启客户端。

只支持 ``trae_cn``：TokenDeck 没有国际版 TRAE 的平台入口，不做跨区域写入。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import threading
import time
from datetime import datetime, timezone

from . import accounts, local_crypto, report, store, trae, wb_switch
from .backup_retention import backup_base_dir

PLATFORM = trae.PLATFORM
PLATFORMS = trae.PLATFORMS
_AUTH_KEY = "iCubeAuthInfo://icube.cloudide"
_USERTAG_KEY = "iCubeAuthInfo://usertag"
_DEVICE_KEY_PREFIX = "iCubeAuthInfo://icube-dc:"
_SWITCH_LOCK = threading.Lock()


class SwitchError(Exception):
    pass


def _text(value) -> str:
    return str(value or "").strip()


def _platform_for(account: dict, platform: str | None = None) -> str:
    if platform:
        return trae.platform_of(platform)
    return trae.platform_of((account or {}).get("platform") or PLATFORM)


def _storage_path(platform_id: str = PLATFORM, config_dir: str | None = None) -> str:
    plat = trae.platform_of(platform_id)
    if config_dir:
        return os.path.join(os.path.abspath(os.path.expanduser(str(config_dir))),
                            "User", "globalStorage", "storage.json")
    return trae.local_storage_paths(plat)[0]


def _auth_storage_key(root: dict) -> str:
    if isinstance(root, dict):
        if _AUTH_KEY in root:
            return _AUTH_KEY
        for key in root:
            if (isinstance(key, str) and key.startswith("iCubeAuthInfo://")
                    and key != _USERTAG_KEY and not key.startswith(_DEVICE_KEY_PREFIX)):
                return key
    return _AUTH_KEY


def _read_file(path: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError as exc:
        raise SwitchError("未找到 TRAE 国内版客户端数据，请先打开客户端并登录一次") from exc
    except OSError as exc:
        raise SwitchError(f"读取 TRAE 登录态失败：{exc}") from exc


def _parse_storage(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SwitchError(f"TRAE storage.json 不是有效 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise SwitchError("TRAE storage.json 格式不受支持")
    return data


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


def _iso(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _extra(account: dict) -> dict:
    raw = account.get("extra")
    if isinstance(raw, dict):
        return raw
    try:
        obj = json.loads(str(raw or "") or "{}")
    except (TypeError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _decode_auth(root: dict) -> dict | None:
    if not isinstance(root, dict):
        return None
    value = root.get(_auth_storage_key(root))
    if isinstance(value, dict):
        return value
    plain = trae._icube_decrypt_text(str(value or ""))
    if not plain:
        return None
    try:
        obj = json.loads(plain.decode("utf-8"))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _auth_uid(auth: dict | None) -> str:
    if not isinstance(auth, dict):
        return ""
    account = auth.get("account") if isinstance(auth.get("account"), dict) else {}
    return (_text(auth.get("userId")) or _text(auth.get("user_id"))
            or _text(account.get("uid")) or _text(account.get("id")))


def _auth_access(auth: dict | None) -> str:
    if not isinstance(auth, dict):
        return ""
    return _text(auth.get("token") or auth.get("accessToken") or auth.get("access_token"))


def _auth_refresh(auth: dict | None) -> str:
    if not isinstance(auth, dict):
        return ""
    return _text(auth.get("refreshToken") or auth.get("refresh_token"))


def _build_auth(account: dict, existing: dict | None, now: int,
                platform_id: str | None = None) -> dict:
    """构造目标账号的 iCubeAuthInfo 登录态。

    对齐 Cockpit：优先以目标账号保存的 ``trae_auth_raw`` 为模板，保留目标账号的
    scope/sessionState/自定义字段；当前 storage 只补充目标模板里不存在的未知字段。
    """
    plat = _platform_for(account, platform_id)
    info = trae.platform_info(plat)
    extra = _extra(account)
    raw_auth = extra.get("trae_auth_raw")
    raw_auth = raw_auth if isinstance(raw_auth, dict) else {}
    uid = _text(account.get("uid"))
    access = _text(account.get("access_token"))
    refresh = _text(account.get("refresh_token"))
    name = _text(account.get("name"))
    email = _text(account.get("email"))
    if email.lower() in ("unknown", "none", "null"):
        email = ""
    host = _text(extra.get("api_host")) or f"https://{info['auth_domain']}"
    exp = trae._jwt_exp(access) or (now + 86400)
    rexp = 0
    try:
        rexp = int(extra.get("refresh_expires_at") or 0)
    except (TypeError, ValueError):
        rexp = 0
    if rexp < exp:
        # 账号库没记录刷新到期时间时沿用当前登录态（同一客户端的刷新令牌有效期规则一致），
        # 避免把 refreshExpiredAt 设得和 access token 同时到期。
        existing_rexp = (
            trae._parse_iso_ts(raw_auth.get("refreshExpiredAt"))
            or trae._parse_iso_ts((existing or {}).get("refreshExpiredAt"))
        )
        rexp = existing_rexp if existing_rexp > exp else exp

    auth = copy.deepcopy(raw_auth)
    unsafe_from_existing = {
        "uidFusionInfo", "exchangeResponse", "cookie", "Cookie",
    }
    if isinstance(existing, dict):
        for key, value in existing.items():
            if key not in auth and key not in unsafe_from_existing:
                auth[key] = copy.deepcopy(value)
    account_obj = copy.deepcopy(raw_auth.get("account")) if isinstance(raw_auth.get("account"), dict) else {}
    existing_account = ((existing or {}).get("account")
                        if isinstance((existing or {}).get("account"), dict) else {})
    unsafe_account = {
        "cloudIdeTenantId", "nonPlainTextMobile", "avatar_url", "wechatOpenId",
        "username", "email", "scope", "loginScope", "storeCountryCode",
        "storeCountrySrc", "storeRegion", "userTag", "description",
        "organization", "work_country",
    }
    for key, value in existing_account.items():
        if key not in account_obj and key not in unsafe_account:
            account_obj[key] = copy.deepcopy(value)

    region_raw = str(extra.get("login_region") or ("cn" if info.get("cn") else "sg")).strip().lower()
    user_tag = (
        _text(extra.get("usertag"))
        or _text(account_obj.get("userTag"))
        or ("cn" if info.get("cn") else ("row" if not region_raw else region_raw))
    )
    scope = _text(account_obj.get("scope")) or "marscode"
    if scope.lower() == "trae":
        scope = "marscode"
    login_scope = _text(account_obj.get("loginScope")) or info.get("auth_from") or "trae"
    avatar_url = _text(account_obj.get("avatar_url"))
    description = _text(account_obj.get("description"))
    store_country_code = _text(account_obj.get("storeCountryCode"))
    store_country_src = _text(account_obj.get("storeCountrySrc"))
    store_region = _text(account_obj.get("storeRegion")) or ("CN" if info.get("cn") else region_raw.upper())

    auth["token"] = access
    auth["accessToken"] = access
    if refresh:
        auth["refreshToken"] = refresh
    auth["userId"] = uid
    auth["expiredAt"] = _iso(exp)
    auth["refreshExpiredAt"] = _iso(rexp)
    auth["tokenReleaseAt"] = _text(raw_auth.get("tokenReleaseAt")) or _iso(now)
    auth["host"] = host
    auth["loginHost"] = host
    auth["authClientId"] = (
        _text(raw_auth.get("authClientId"))
        or _text(extra.get("client_id"))
        or info["client_id"]
    )
    token_type = _text(account.get("token_type")) or _text(raw_auth.get("tokenType"))
    if token_type and ("tokenType" in raw_auth or "token_type" in raw_auth):
        auth["tokenType"] = token_type
    region_name = "CN" if info.get("cn") else region_raw.upper()
    user_region = copy.deepcopy(raw_auth.get("userRegion")) if isinstance(raw_auth.get("userRegion"), dict) else {}
    ai_region = _text(user_region.get("_aiRegion")) or _text(user_region.get("region")) or region_name
    user_region["region"] = ai_region
    user_region["_aiRegion"] = ai_region
    auth["userRegion"] = user_region
    auth.setdefault("loginRegion", region_raw)
    auth.setdefault("authDomain", info["auth_domain"])
    auth["platformId"] = plat
    auth["platformName"] = info.get("label") or plat
    account_obj.update({
        "username": name or email or uid,
        "iss": "",
        "iat": 0,
        "organization": "",
        "work_country": "",
        "email": email,
        "avatar_url": avatar_url,
        "description": description,
        "scope": scope,
        "loginScope": login_scope,
        "storeCountryCode": store_country_code,
        "storeCountrySrc": store_country_src,
        "storeRegion": store_region,
        "userTag": user_tag,
    })
    auth["account"] = account_obj
    return auth


def _merge_usertag(raw, uid: str, tag: str = "cn") -> str:
    """把目标 UID → 标签并入 iCubeAuthInfo://usertag 映射（保持原加密存储格式）。"""
    mapping: dict[str, str] = {}
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        obj = None
        try:
            obj = json.loads(text)
        except ValueError:
            plain = trae._icube_decrypt_text(text)
            if plain:
                try:
                    obj = json.loads(plain.decode("utf-8"))
                except Exception:
                    obj = None
        if isinstance(obj, dict):
            for key, value in obj.items():
                k, v = _text(key), _text(value).lower()
                if k and v:
                    mapping[k] = v
    if uid:
        mapping[uid] = (_text(tag) or "cn").lower()
    if not mapping:
        return ""
    payload = json.dumps(mapping, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return trae._icube_encrypt_text(payload)


def _server_and_entitlement_values(account: dict, provider: str = "icube.cloudide") -> list[tuple[str, object]]:
    extra = _extra(account)
    provider = _text(provider) or "icube.cloudide"
    out: list[tuple[str, object]] = []
    server_raw = extra.get("trae_server_raw") or extra.get("server_raw")
    if isinstance(server_raw, (dict, list)) or (isinstance(server_raw, str) and server_raw.strip()):
        out.append((f"iCubeServerData://{provider}", server_raw))
    ent_raw = extra.get("trae_entitlement_raw") or extra.get("entitlement_raw")
    if isinstance(ent_raw, (dict, list)) or (isinstance(ent_raw, str) and ent_raw.strip()):
        out.append((f"iCubeEntitlementInfo://{provider}", ent_raw))
    return out


def _compose_storage(root: dict, account: dict, platform_id: str, now: int) -> dict:
    plat = _platform_for(account, platform_id)
    info = trae.platform_info(plat)
    extra = _extra(account)
    new_root = copy.deepcopy(root) if isinstance(root, dict) else {}
    auth_key = _auth_storage_key(new_root)
    provider = auth_key.split("://", 1)[1] if "://" in auth_key else "icube.cloudide"
    auth = _build_auth(account, _decode_auth(new_root), now, plat)
    new_root[auth_key] = trae._icube_encrypt_text(
        json.dumps(auth, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    device_key, device_value = _device_key_entry(account)
    if device_key:
        new_root[device_key] = device_value
    tag = _text(extra.get("usertag")) or ("cn" if info.get("cn") else "row")
    usertag = _merge_usertag(new_root.get(_USERTAG_KEY), _text(account.get("uid")), tag)
    if usertag:
        new_root[_USERTAG_KEY] = usertag
    for key, value in _server_and_entitlement_values(account, provider):
        if isinstance(value, (dict, list)):
            new_root[key] = value
        elif isinstance(value, str) and value.strip():
            try:
                new_root[key] = json.loads(value)
            except Exception:
                new_root[key] = value
    return new_root


def _device_key_entry(account: dict) -> tuple[str, str]:
    device_id = _text(account.get("device_id"))
    private_pem = _text(account.get("device_key"))
    if not device_id or "BEGIN PRIVATE KEY" not in private_pem:
        return "", ""
    try:
        public_pem = local_crypto.p256_public_pem_from_private_pem(private_pem)
    except Exception:
        return "", ""
    payload = {"privateKeyPEM": private_pem, "publicKeyPEM": public_pem}
    encoded = trae._icube_encrypt_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    return _DEVICE_KEY_PREFIX + device_id, encoded


def _backup(storage_path: str) -> str:
    ts = time.strftime("%Y%m%d-%H%M%S")
    root = os.path.join(backup_base_dir(), f"trae-auth-{ts}-{time.time_ns() % 1_000_000:06d}")
    os.makedirs(root, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    shutil.copy2(storage_path, os.path.join(root, "storage.json"))
    return root


def _prune_backups(keep: int = 5) -> None:
    base = backup_base_dir()
    if not os.path.isdir(base):
        return
    try:
        items = [os.path.join(base, n) for n in os.listdir(base)
                 if n.startswith("trae-auth-") and os.path.isdir(os.path.join(base, n))]
    except OSError:
        return
    items.sort(key=lambda p: (os.path.getmtime(p), os.path.basename(p)), reverse=True)
    for old in items[max(1, keep):]:
        try:
            shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass


def _running_pids(app_path: str | None, platform_id: str = PLATFORM) -> list[int]:
    plat = trae.platform_of(platform_id)
    if app_path:
        return wb_switch._find_running_pids(app_path, plat)
    info = trae.platform_info(plat)
    markers = [name.lower() for name in info.get("app_names", [])]
    pids: list[int] = []
    try:
        for pid, exe, cmd in wb_switch._process_entries():
            text = f"{exe} {cmd}".lower()
            if any(m in text for m in markers):
                pids.append(pid)
    except Exception:
        return []
    return pids


def _token_fresh(account: dict) -> bool:
    """是否已处于官方免刷新窗口内（与 Cockpit 启动窗口判定一致）。"""
    return not trae.should_refresh_for_launch(account)


def _adopt_client_credentials(account: dict, current: dict | None) -> bool:
    """客户端本地登录态属于目标账号且更新时，采纳其凭据回写账号库。"""
    uid = _text(account.get("uid"))
    if not uid or _auth_uid(current) != uid:
        return False
    client_access = _auth_access(current)
    if not client_access:
        return False
    account_access = _text(account.get("access_token"))
    account_refresh = _text(account.get("refresh_token"))
    client_refresh = _auth_refresh(current)
    if (client_access == account_access
            and (not client_refresh or client_refresh == account_refresh)):
        return False
    auth_obj = current if isinstance(current, dict) else {}
    client_exp = (trae._jwt_exp(client_access)
                  or trae._parse_iso_ts(auth_obj.get("expiredAt") or auth_obj.get("expiresAt")))
    if not client_exp or client_exp <= time.time() + 30:
        return False
    account_exp = trae._jwt_exp(account_access) or int(account.get("expires_at") or 0)
    if account_exp and client_exp < account_exp:
        return False
    fields: dict = {"access_token": client_access,
                    "expires_at": int(client_exp)}
    if client_refresh:
        fields["refresh_token"] = client_refresh
    extra = dict(_extra(account))
    extra["expires_at"] = int(client_exp)
    extra["trae_auth_raw"] = copy.deepcopy(auth_obj)
    rexp = (trae._parse_iso_ts(auth_obj.get("refreshExpiredAt") or auth_obj.get("refreshExpiresAt"))
            or trae._jwt_exp(client_refresh))
    if rexp:
        extra["refresh_expires_at"] = int(rexp)
        fields["refresh_expires_at"] = int(rexp)
    fields["extra"] = json.dumps(extra, ensure_ascii=False)
    try:
        conn = store.connect()
        try:
            accounts.update_account(conn, account["id"], **fields)
        finally:
            conn.close()
    except Exception:
        return False
    account.update(fields)
    return True


def inject_account(account: dict, config_dir: str, platform_id: str | None = None) -> None:
    """把账号登录态写入指定实例目录的 storage.json（供多实例绑定账号使用）。"""
    if not isinstance(account, dict):
        raise SwitchError("目标账号无效")
    plat = _platform_for(account, platform_id)
    storage_path = _storage_path(plat, config_dir=config_dir)
    try:
        if os.path.isfile(storage_path):
            root = _parse_storage(_read_file(storage_path))
        else:
            root = {}
        new_root = _compose_storage(root, account, plat, int(time.time()))
        content = json.dumps(new_root, ensure_ascii=False, indent=2).encode("utf-8")
    except SwitchError:
        raise
    except Exception as exc:
        raise SwitchError(f"构建 TRAE 登录态失败：{exc}") from exc
    try:
        _write_private(storage_path, content)
        written_root = _parse_storage(_read_file(storage_path))
        written_auth = _decode_auth(written_root) or {}
        if _auth_uid(written_auth) != _text(account.get("uid")):
            raise SwitchError("写入 TRAE 登录态后 UID 校验失败")
        if _auth_access(written_auth) != _text(account.get("access_token")):
            raise SwitchError("写入 TRAE 登录态后令牌校验失败")
    finally:
        trae._LOCAL_CACHE.clear()


def switch_account(account_id: str, *, app_override: str | None = None,
                   launch: bool = True, stop_client: bool = True,
                   platform: str | None = None) -> dict:
    """把本工具托管的 TRAE 账号写入对应平台客户端并重启客户端。"""
    if not _SWITCH_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "正在切换 TRAE 账号，请稍后重试"}
    try:
        return _switch_locked(account_id, app_override=app_override,
                              launch=launch, stop_client=stop_client, platform=platform)
    finally:
        _SWITCH_LOCK.release()


def _switch_locked(account_id: str, *, app_override: str | None,
                   launch: bool, stop_client: bool, platform: str | None = None) -> dict:
    acc_id = _text(account_id)
    if not acc_id:
        return {"ok": False, "error": "缺少账号 ID"}
    conn = store.connect()
    try:
        account = accounts.get_account(conn, acc_id)
    finally:
        conn.close()
    if not account or _text(account.get("platform")) not in trae.PLATFORMS:
        return {"ok": False, "error": "未找到该 TRAE 账号，请刷新账号列表后重试"}
    plat = _platform_for(account, platform)
    if platform and trae.platform_of(platform) != trae.platform_of(account.get("platform")):
        return {"ok": False, "error": "账号与目标 TRAE 平台不匹配"}
    info = trae.platform_info(plat)
    label = info.get("label") or "TRAE"
    uid = _text(account.get("uid"))
    if not uid:
        return {"ok": False, "error": "目标账号缺少有效 UID，请刷新账号列表后重试"}

    storage_path = _storage_path(plat)
    if not os.path.isfile(storage_path):
        return {"ok": False, "error": f"未找到 {label}客户端数据，请先打开客户端并登录一次"}
    try:
        original = _read_file(storage_path)
        root = _parse_storage(original)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}

    current = _decode_auth(root)
    _adopt_client_credentials(account, current)

    warnings: list[str] = []
    if not _token_fresh(account):
        refreshed = False
        try:
            refreshed = bool(trae.prepare_credentials_for_launch(account))
        except Exception:
            refreshed = False
        if refreshed:
            conn = store.connect()
            try:
                account = accounts.get_account(conn, acc_id) or account
            finally:
                conn.close()
        else:
            warnings.append("切号前续期失败，已使用本地缓存登录态")
    access = _text(account.get("access_token"))
    if not access:
        return {"ok": False, "error": "目标账号缺少可用的 access_token，请先重新登录"}

    if (_auth_uid(current) == uid and _auth_access(current) == access
            and _auth_refresh(current) == _text(account.get("refresh_token"))):
        try:
            conn = store.connect()
            try:
                store.touch_account_recency(conn, plat, acc_id)
            finally:
                conn.close()
        except Exception:
            pass
        return {
            "ok": True,
            "platform": plat,
            "account_id": acc_id,
            "uid": uid,
            "name": _text(account.get("name")) or uid,
            "already_current": True,
            "stopped": False,
            "launched": False,
            "warning": "",
            "message": f"「{_text(account.get('name')) or uid}」已是当前 {label} 账号",
        }

    app_path = wb_switch._resolve_app_path(plat, app_override)
    stopped = False
    if stop_client:
        running = _running_pids(app_path, plat)
        if running:
            if not app_path:
                return {"ok": False, "error": f"{label}正在运行，请先退出客户端后重试"}
            try:
                stopped = wb_switch._stop_client(plat, app_path)
            except wb_switch.SwitchError as exc:
                return {"ok": False, "error": str(exc)}

    def _abort(message: str, backup: str = "") -> dict:
        wb_switch._relaunch_if(stopped, app_path)
        data = {"ok": False, "error": message}
        if backup:
            data["backup"] = backup
        return data

    if stopped:
        try:
            original = _read_file(storage_path)
            root = _parse_storage(original)
        except SwitchError as exc:
            return _abort(str(exc))
        if _adopt_client_credentials(account, _decode_auth(root)):
            access = _text(account.get("access_token")) or access

    try:
        backup_dir = _backup(storage_path)
    except Exception as exc:
        return _abort(f"备份 {label} 登录态失败：{exc}")

    try:
        new_root = _compose_storage(root, account, plat, int(time.time()))
        content = json.dumps(new_root, ensure_ascii=False, indent=2).encode("utf-8")
    except Exception as exc:
        return _abort(f"构建 {label} 登录态失败：{exc}")

    device_key, _device_value = _device_key_entry(account)
    try:
        _write_private(storage_path, content)
        written_root = _parse_storage(_read_file(storage_path))
        written_auth = _decode_auth(written_root) or {}
        if _auth_uid(written_auth) != uid:
            raise SwitchError("写入 TRAE 登录态后 UID 校验失败")
        if _auth_access(written_auth) != access:
            raise SwitchError("写入 TRAE 登录态后令牌校验失败")
        if device_key and device_key not in written_root:
            raise SwitchError("写入 TRAE 设备密钥后校验失败")
    except Exception as exc:
        try:
            _write_private(storage_path, original)
            rollback_ok = True
        except Exception:
            rollback_ok = False
        message = str(exc) if isinstance(exc, SwitchError) else f"写入 TRAE 登录态失败：{exc}"
        if not rollback_ok:
            message += "；恢复原登录态失败，请从备份恢复"
        return _abort(message, backup_dir)

    _prune_backups()
    trae._LOCAL_CACHE.clear()
    try:
        report.clear_current_accounts_cache()
    except Exception:
        pass
    try:
        from . import instances
        instances.bind_default_account(plat, acc_id)
    except Exception:
        pass

    launched = False
    switched_at = int(time.time())
    try:
        conn = store.connect()
        try:
            latest = accounts.get_account(conn, acc_id) or account
            latest_extra = _extra(latest)
            latest_extra["trae_auth_raw"] = copy.deepcopy(written_auth)
            accounts.update_account(
                conn, acc_id, extra=json.dumps(latest_extra, ensure_ascii=False),
                last_used=switched_at, last_switched_at=switched_at,
            )
            store.touch_account_recency(conn, plat, acc_id, switched=True, ts=switched_at)
        finally:
            conn.close()
    except Exception:
        pass
    if launch:
        if app_path:
            launched, launch_warning = wb_switch._launch_client(app_path)
            if launch_warning:
                warnings.append(launch_warning)
        else:
            warnings.append(f"未检测到本机 {label} 客户端，已写入登录态但未自动启动客户端")
    if launched:
        try:
            from . import instances
            for _ in range(4):
                pids = _running_pids(app_path, plat)
                if pids:
                    instances.record_default_pid(pids[0], platform=plat)
                    break
                time.sleep(0.15)
        except Exception:
            pass
        try:
            trae.schedule_metadata_refresh(acc_id, storage_path)
        except Exception:
            pass

    name = _text(account.get("name")) or uid
    return {
        "ok": True,
        "platform": plat,
        "account_id": acc_id,
        "uid": uid,
        "name": name,
        "already_current": False,
        "stopped": stopped,
        "launched": launched,
        "backup": backup_dir,
        "warning": "；".join(warnings),
        "message": f"已切换到「{name}」并重启客户端" if launched else f"已切换到「{name}」",
    }

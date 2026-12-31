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

from . import accounts, codearts_crypto, ospaths, report, store, trae, wb_switch
from .backup_retention import backup_base_dir

PLATFORM = trae.PLATFORM
_AUTH_KEY = "iCubeAuthInfo://icube.cloudide"
_USERTAG_KEY = "iCubeAuthInfo://usertag"
_DEVICE_KEY_PREFIX = "iCubeAuthInfo://icube-dc:"
_SWITCH_LOCK = threading.Lock()


class SwitchError(Exception):
    pass


def _text(value) -> str:
    return str(value or "").strip()


def _storage_path() -> str:
    env = os.environ.get("TRAE_STATE_JSON")
    if env:
        return os.path.expanduser(env)
    base = ospaths.app_support_base()
    return os.path.join(base, "Trae CN", "User", "globalStorage", "storage.json")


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
    value = root.get(_AUTH_KEY)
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


def _build_auth(account: dict, existing: dict | None, now: int) -> dict:
    """构造目标账号的 iCubeAuthInfo 登录态；保留当前文件中未知的结构字段。"""
    uid = _text(account.get("uid"))
    access = _text(account.get("access_token"))
    refresh = _text(account.get("refresh_token"))
    name = _text(account.get("name"))
    email = _text(account.get("email"))
    if email.lower() in ("unknown", "none", "null"):
        email = ""
    host = _text(_extra(account).get("api_host")) or "https://api.trae.cn"
    exp = trae._jwt_exp(access) or (now + 86400)
    rexp = 0
    try:
        rexp = int(_extra(account).get("refresh_expires_at") or 0)
    except (TypeError, ValueError):
        rexp = 0
    if rexp < exp:
        # 账号库没记录刷新到期时间时沿用当前登录态（同一客户端的刷新令牌有效期规则一致），
        # 避免把 refreshExpiredAt 设得和 access token 同时到期。
        existing_rexp = trae._parse_iso_ts((existing or {}).get("refreshExpiredAt"))
        rexp = existing_rexp if existing_rexp > exp else exp

    auth = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    # 旧账号的身份字段不能带进目标账号（手机号、头像、UID 融合信息等）。
    auth.pop("uidFusionInfo", None)
    auth.pop("exchangeResponse", None)
    auth.pop("cookie", None)
    auth.pop("Cookie", None)
    account_obj = auth.get("account") if isinstance(auth.get("account"), dict) else {}
    for key in ("cloudIdeTenantId", "nonPlainTextMobile", "avatar_url", "wechatOpenId"):
        account_obj.pop(key, None)

    auth["token"] = access
    auth["accessToken"] = access
    if refresh:
        auth["refreshToken"] = refresh
    auth["userId"] = uid
    auth["expiredAt"] = _iso(exp)
    auth["refreshExpiredAt"] = _iso(rexp)
    auth["tokenReleaseAt"] = _iso(now)
    auth["host"] = host
    auth["loginHost"] = host
    auth["authClientId"] = _text(auth.get("authClientId")) or trae.CLIENT_ID
    auth["userRegion"] = {"region": "CN", "_aiRegion": "CN"}
    account_obj.update({
        "username": name or email or uid,
        "iss": "",
        "iat": 0,
        "organization": "",
        "work_country": "",
        "email": email,
        "avatar_url": "",
        "description": "",
        "scope": "marscode",
        "loginScope": "trae",
        "storeCountryCode": "",
        "storeCountrySrc": "",
        "storeRegion": "CN",
        "userTag": "cn",
    })
    auth["account"] = account_obj
    return auth


def _merge_usertag(raw, uid: str) -> str:
    """把目标 UID → cn 并入 iCubeAuthInfo://usertag 映射（保持原加密存储格式）。"""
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
        mapping[uid] = "cn"
    if not mapping:
        return ""
    payload = json.dumps(mapping, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return trae._icube_encrypt_text(payload)


def _device_key_entry(account: dict) -> tuple[str, str]:
    device_id = _text(account.get("device_id"))
    private_pem = _text(account.get("device_key"))
    if not device_id or "BEGIN PRIVATE KEY" not in private_pem:
        return "", ""
    try:
        public_pem = codearts_crypto.p256_public_pem_from_private_pem(private_pem)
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


def _running_pids(app_path: str | None) -> list[int]:
    if app_path:
        return wb_switch._find_running_pids(app_path, PLATFORM)
    pids: list[int] = []
    try:
        for pid, exe, cmd in wb_switch._process_entries():
            text = f"{exe} {cmd}".lower()
            if "trae cn.app" in text or "trae cn.exe" in text:
                pids.append(pid)
    except Exception:
        return []
    return pids


def _token_fresh(account: dict) -> bool:
    access = _text(account.get("access_token"))
    if not access:
        return False
    exp = trae._jwt_exp(access)
    return bool(exp and exp > time.time() + 60)


def switch_account(account_id: str, *, app_override: str | None = None,
                   launch: bool = True, stop_client: bool = True) -> dict:
    """把本工具托管的 TRAE 国内版账号写入本机客户端并重启客户端。"""
    if not _SWITCH_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "正在切换 TRAE 账号，请稍后重试"}
    try:
        return _switch_locked(account_id, app_override=app_override,
                              launch=launch, stop_client=stop_client)
    finally:
        _SWITCH_LOCK.release()


def _switch_locked(account_id: str, *, app_override: str | None,
                   launch: bool, stop_client: bool) -> dict:
    acc_id = _text(account_id)
    if not acc_id:
        return {"ok": False, "error": "缺少账号 ID"}
    conn = store.connect()
    try:
        account = accounts.get_account(conn, acc_id)
    finally:
        conn.close()
    if not account or _text(account.get("platform")) != PLATFORM:
        return {"ok": False, "error": "未找到该 TRAE 账号，请刷新账号列表后重试"}
    uid = _text(account.get("uid"))
    if not uid:
        return {"ok": False, "error": "目标账号缺少有效 UID，请刷新账号列表后重试"}

    warnings: list[str] = []
    if not _token_fresh(account):
        refreshed = False
        try:
            refreshed = bool(trae._refresh_token(account))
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

    storage_path = _storage_path()
    if not os.path.isfile(storage_path):
        return {"ok": False, "error": "未找到 TRAE 国内版客户端数据，请先打开客户端并登录一次"}
    try:
        original = _read_file(storage_path)
        root = _parse_storage(original)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}

    current = _decode_auth(root)
    if (_auth_uid(current) == uid and _auth_access(current) == access
            and _auth_refresh(current) == _text(account.get("refresh_token"))):
        return {
            "ok": True,
            "platform": PLATFORM,
            "account_id": acc_id,
            "uid": uid,
            "name": _text(account.get("name")) or uid,
            "already_current": True,
            "stopped": False,
            "launched": False,
            "warning": "",
            "message": f"「{_text(account.get('name')) or uid}」已是当前 TRAE 账号",
        }

    app_path = wb_switch._resolve_app_path(PLATFORM, app_override)
    stopped = False
    if stop_client:
        running = _running_pids(app_path)
        if running:
            if not app_path:
                return {"ok": False, "error": "TRAE 国内版正在运行，请先退出客户端后重试"}
            try:
                stopped = wb_switch._stop_client(PLATFORM, app_path)
            except wb_switch.SwitchError as exc:
                return {"ok": False, "error": str(exc)}

    def _abort(message: str, backup: str = "") -> dict:
        wb_switch._relaunch_if(stopped, app_path)
        data = {"ok": False, "error": message}
        if backup:
            data["backup"] = backup
        return data

    try:
        backup_dir = _backup(storage_path)
    except Exception as exc:
        return _abort(f"备份 TRAE 登录态失败：{exc}")

    new_root = copy.deepcopy(root)
    auth = _build_auth(account, _decode_auth(new_root), int(time.time()))
    new_root[_AUTH_KEY] = trae._icube_encrypt_text(
        json.dumps(auth, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    device_key, device_value = _device_key_entry(account)
    if device_key:
        new_root[device_key] = device_value
    usertag = _merge_usertag(new_root.get(_USERTAG_KEY), uid)
    if usertag:
        new_root[_USERTAG_KEY] = usertag
    content = json.dumps(new_root, ensure_ascii=False, indent=2).encode("utf-8")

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

    launched = False
    if launch:
        if app_path:
            launched, launch_warning = wb_switch._launch_client(app_path)
            if launch_warning:
                warnings.append(launch_warning)
        else:
            warnings.append("未检测到本机 TRAE 国内版客户端，已写入登录态但未自动启动客户端")

    name = _text(account.get("name")) or uid
    return {
        "ok": True,
        "platform": PLATFORM,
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

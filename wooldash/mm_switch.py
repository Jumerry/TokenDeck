"""MiniMax Code 桌面客户端账号切换（对齐 Cockpit ``switch_minimax_code_account``）。

流程：

1. 取本工具账号库中的目标账号，要求带非空 ``refresh_token``（客户端
   ``parseStoredCredential`` 会丢弃空 refreshToken 的记录）；
2. 定位本机 ``auth.json``（``<data root>/auth/<buildEnv>/<region>/mcode-public``）；
3. 备份当前 ``auth.json`` / ``auth-state.json`` 后关闭正在运行的客户端；
4. 重写 ``auth.json``：只保留目标账号一条记录，record key 由
   ``sha256(<data root>/auth\\0mcode-public)`` 重新计算，``generation`` 递增；
5. 写入 ``auth-state.json``（``status=authenticated`` 且 generation 与记录一致），
   否则客户端 ``MCodeOAuthCore.getStatus()`` 会直接报 error；
6. 写入后复核，失败回滚并重新拉起原客户端；成功后重启客户端。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import threading
import time

from . import mm, mm_oauth, report, store, wb_switch
from .backup_retention import backup_base_dir

PLATFORM = "minimaxcode"
_CLIENT_ID = mm_oauth.CLIENT_ID
_SCOPES = [mm_oauth.SCOPE]
_AUDIENCE = mm_oauth.AUDIENCE
_SERVICE_BASE = "com.minimax.mcode.oauth"
_BUILD_ENVS = ("dev", "test", "staging", "prod")
_REGIONS = ("cn", "en")
_SWITCH_LOCK = threading.Lock()


class SwitchError(Exception):
    pass


def _text(value) -> str:
    return str(value or "").strip()


def _region_scope(region: str) -> str:
    """工具内 region（cn / intl …）→ 客户端命名空间目录名（cn / en）。"""
    value = _text(region).lower()
    return value if value in _REGIONS else ("en" if value in ("intl", "international", "global") else "cn")


def _auth_home_from_file(auth_file: str) -> str:
    """由 ``<data root>/auth/<buildEnv>/<region>/<clientId>/auth.json`` 反推 ``<data root>/auth``。"""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(auth_file)))))


def _scope_from_file(auth_file: str) -> tuple[str, str]:
    """从命名空间目录结构读取 (buildEnv, region)，非法时回退 prod / cn。"""
    namespace_home = os.path.dirname(os.path.abspath(auth_file))
    region = os.path.basename(os.path.dirname(namespace_home))
    build_env = os.path.basename(os.path.dirname(os.path.dirname(namespace_home)))
    if build_env not in _BUILD_ENVS:
        build_env = "prod"
    if region not in _REGIONS:
        region = "cn"
    return build_env, region


def _record_key(auth_home: str, build_env: str, region: str) -> str:
    """客户端 record key：``<service>.<buildEnv>.<region>\\0<base64url(sha256(auth_home\\0clientId))>``。"""
    digest = hashlib.sha256(f"{auth_home}\0{_CLIENT_ID}".encode("utf-8")).digest()
    component = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{_SERVICE_BASE}.{build_env}.{region}\0{component}"


def _resolve_auth_file(region: str) -> str:
    """定位目标客户端命名空间下的 auth.json（优先用本机已有文件）。"""
    env = os.environ.get("MINIMAX_AUTH_JSON")
    if env:
        return os.path.expanduser(env)
    want = _region_scope(region)
    files = mm._local_auth_files()
    for path, found_region in files:
        if _region_scope(found_region) == want:
            return path
    if files:
        return files[0][0]
    return os.path.join(os.path.expanduser("~"), ".minimax", "auth", "prod", want, _CLIENT_ID, "auth.json")


def _read_file(path: str) -> bytes | None:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SwitchError(f"读取 MiniMax Code 登录态失败：{exc}") from exc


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


def _backup(paths: list[str]) -> str:
    ts = time.strftime("%Y%m%d-%H%M%S")
    root = os.path.join(backup_base_dir(), f"mm-auth-{ts}-{time.time_ns() % 1_000_000:06d}")
    os.makedirs(root, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    for path in paths:
        if os.path.isfile(path):
            shutil.copy2(path, os.path.join(root, os.path.basename(path)))
    return root


def _prune_backups(keep: int = 5) -> None:
    base = backup_base_dir()
    if not os.path.isdir(base):
        return
    try:
        items = [os.path.join(base, n) for n in os.listdir(base)
                 if n.startswith("mm-auth-") and os.path.isdir(os.path.join(base, n))]
    except OSError:
        return
    items.sort(key=lambda p: (os.path.getmtime(p), os.path.basename(p)), reverse=True)
    for old in items[max(1, keep):]:
        try:
            shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass


def _account_expires_ms(value) -> int:
    try:
        num = int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    if num <= 0:
        return 0
    return num if num >= 10 ** 11 else num * 1000


def _record_tokens(record) -> tuple[str, str, str]:
    if not isinstance(record, dict):
        return "", "", ""
    return (_text(record.get("accessToken")), _text(record.get("refreshToken")),
            _text(record.get("tokenType")) or "Bearer")


def _read_target_record(auth_file: str, key: str) -> dict | None:
    raw = _read_file(auth_file)
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    records = parsed.get("records") if isinstance(parsed, dict) else None
    rec = records.get(key) if isinstance(records, dict) else None
    return rec if isinstance(rec, dict) else None


def _jwt_uid(token: str) -> str:
    """尽力从 JWT 负载里读取账号 UID（非 JWT 或缺少声明时返回空串）。"""
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return ""
        payload = json.loads(
            base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    for key in ("uid", "user_id", "userID", "realUserID", "real_user_id", "sub"):
        value = _text(payload.get(key))
        if value:
            return value
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    for key in ("uid", "id", "user_id", "userID", "realUserID", "real_user_id"):
        value = _text(data.get(key))
        if value:
            return value
    return ""


def _record_belongs_to_account(account: dict, record: dict, region: str) -> bool:
    """判断客户端记录是否属于目标账号：优先令牌归属，其次 JWT / 官方接口确认 UID。"""
    access, refresh, _token_type = _record_tokens(record)
    cur_access = _text(account.get("access_token"))
    cur_refresh = _text(account.get("refresh_token"))
    if (access and access == cur_access) or (refresh and refresh == cur_refresh):
        return True
    uid = _text(account.get("uid"))
    if not uid or not access:
        return False
    token_uid = _jwt_uid(access)
    if token_uid and token_uid == uid:
        return True
    try:
        ident = mm_oauth._identity(access, region, timeout=3)
    except Exception:
        return False
    remote_uid = _text((ident or {}).get("uid"))
    return bool(remote_uid and remote_uid == uid)


def _adopt_fresher_record(account: dict, record: dict | None, region: str) -> bool:
    """客户端 auth.json 中同一账号的登录态更新时，先采纳并写回账号库。

    MiniMax 每次刷新都会轮换 refresh token；用账号库里的旧凭据覆盖客户端
    更新过的登录态会让客户端下次刷新时报 invalid_grant。
    """
    if not isinstance(record, dict):
        return False
    access, refresh, token_type = _record_tokens(record)
    if not access or not refresh:
        return False
    try:
        rec_exp = int(record.get("expiresAtMs") or 0)
    except (TypeError, ValueError):
        rec_exp = 0
    if rec_exp <= _account_expires_ms(account.get("expires_at")):
        return False
    if not _record_belongs_to_account(account, record, region):
        return False
    try:
        orig_exp = int(float(account.get("expires_at") or 0))
    except (TypeError, ValueError, OverflowError):
        orig_exp = 0
    new_exp = rec_exp if orig_exp >= 10 ** 11 else rec_exp // 1000
    account["access_token"] = access
    account["refresh_token"] = refresh
    account["token_type"] = token_type
    account["expires_at"] = new_exp
    try:
        conn = store.connect()
        try:
            store.update_imported_token(
                conn, PLATFORM,
                {"access_token": access, "refresh_token": refresh,
                 "token_type": token_type,
                 "expires_at": new_exp,
                 "refresh_expires_at": int(account.get("refresh_expires_at") or 0),
                 "refreshed_at": int(time.time())},
                dedupe_key=_text(account.get("dedupe_key")) or None,
                account_id=_text(account.get("account_id") or account.get("id")) or None,
            )
        finally:
            conn.close()
    except Exception:
        pass
    mm.clear_cache()
    return True


def _build_record(account: dict) -> dict:
    refresh = _text(account.get("refresh_token"))
    if not refresh:
        raise SwitchError("该账号缺少 refreshToken，无法切换")
    access = _text(account.get("access_token"))
    if not access:
        raise SwitchError("目标账号缺少可用的 access_token，请先重新登录")
    try:
        expires_sec = int(account.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_sec = 0
    expires_ms = expires_sec * 1000 if 0 < expires_sec < 10 ** 11 else expires_sec
    return {
        "schemaVersion": 1,
        "tokenType": _text(account.get("token_type")) or "Bearer",
        "clientId": _CLIENT_ID,
        "scopes": list(_SCOPES),
        "audience": _AUDIENCE,
        "accessToken": access,
        "refreshToken": refresh,
        "expiresAtMs": int(expires_ms or 0),
    }


def _same_record(rec: dict, expect: dict) -> bool:
    """复核写入结果：账号凭据一致且客户端要求的字段齐全。"""
    if not isinstance(rec, dict):
        return False
    for key in ("clientId", "scopes", "audience"):
        if rec.get(key) != expect.get(key):
            return False
    return (rec.get("accessToken") == expect.get("accessToken")
            and rec.get("refreshToken") == expect.get("refreshToken"))


def _is_current(auth_file: str, state_file: str, account: dict, record_key: str) -> bool:
    """目标账号已是客户端唯一登录记录且 auth-state 的 generation 一致时不重复写入。"""
    try:
        auth = json.loads(_read_file(auth_file).decode("utf-8"))
        state = json.loads(_read_file(state_file).decode("utf-8")) if os.path.isfile(state_file) else {}
    except Exception:
        return False
    if not isinstance(auth, dict) or not isinstance(state, dict):
        return False
    records = auth.get("records")
    if not isinstance(records, dict) or set(records.keys()) != {record_key}:
        return False
    rec = records.get(record_key)
    if not isinstance(rec, dict):
        return False
    if rec.get("clientId") != _CLIENT_ID:
        return False
    if rec.get("scopes") != list(_SCOPES) or rec.get("audience") != _AUDIENCE:
        return False
    if rec.get("tokenType") != (_text(account.get("token_type")) or "Bearer"):
        return False
    if rec.get("accessToken") != _text(account.get("access_token")):
        return False
    if rec.get("refreshToken") != _text(account.get("refresh_token")):
        return False
    try:
        return (state.get("status") == "authenticated"
                and int(state.get("generation") or 0) == int(rec.get("generation") or 0))
    except (TypeError, ValueError):
        return False


def switch_account(account_id: str, *, app_override: str | None = None,
                   launch: bool = True, stop_client: bool = True) -> dict:
    """把本工具账号库中的 MiniMax Code 账号写入本机客户端并重启客户端。"""
    if not _SWITCH_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "正在切换 MiniMax Code 账号，请稍后重试"}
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
    account = mm.find_account(acc_id, force=True)
    if not account:
        return {"ok": False, "error": "未找到该账号的登录凭据，请刷新账号列表后重试"}

    region = _text(account.get("region")) or "cn"
    auth_file = _resolve_auth_file(region)
    state_file = os.path.join(os.path.dirname(auth_file), "auth-state.json")
    auth_home = _auth_home_from_file(auth_file)
    build_env, path_region = _scope_from_file(auth_file)
    key = _record_key(auth_home, build_env, path_region)
    try:
        current_record = _read_target_record(auth_file, key)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    _adopt_fresher_record(account, current_record, region)
    try:
        _ensure_token(account)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}

    if _is_current(auth_file, state_file, account, key):
        return {
            "ok": True,
            "platform": PLATFORM,
            "account_id": acc_id,
            "uid": _text(account.get("uid")),
            "name": _text(account.get("name")) or acc_id,
            "already_current": True,
            "stopped": False,
            "launched": False,
            "warning": "",
            "message": f"「{_text(account.get('name')) or acc_id}」已是当前 MiniMax Code 账号",
        }

    try:
        record = _build_record(account)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}

    app_path = wb_switch._resolve_app_path(PLATFORM, app_override)
    stopped = False
    if stop_client and app_path:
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

    mm.clear_cache()
    try:
        existing_auth = _read_file(auth_file)
        existing_state = _read_file(state_file)
    except SwitchError as exc:
        return _abort(str(exc))
    try:
        parsed = json.loads(existing_auth.decode("utf-8")) if existing_auth else {}
    except Exception as exc:
        return _abort(f"现有 MiniMax Code 登录态不是有效 JSON，已停止覆盖：{exc}")
    if not isinstance(parsed, dict):
        return _abort("现有 MiniMax Code 登录态格式不受支持，已停止覆盖")

    records = parsed.get("records") if isinstance(parsed.get("records"), dict) else {}
    old = records.get(key) if isinstance(records.get(key), dict) else {}
    # 客户端退出时可能刷新并轮换登录态；若仍是同一账号且更新，先采纳再落盘。
    if _adopt_fresher_record(account, old, region):
        try:
            record = _build_record(account)
        except SwitchError as exc:
            return _abort(str(exc))
    try:
        old_generation = int(old.get("generation") or 1)
    except (TypeError, ValueError):
        old_generation = 1
    generation = old_generation + 1
    record["generation"] = generation

    new_payload = dict(parsed)
    new_payload["schemaVersion"] = new_payload.get("schemaVersion") or 1
    new_payload["records"] = {key: record}
    new_auth = json.dumps(new_payload, ensure_ascii=False, indent=2).encode("utf-8")
    new_state_obj = {
        "schemaVersion": 2,
        "status": "authenticated",
        "storeKind": "file",
        "clientId": _CLIENT_ID,
        "scopes": list(_SCOPES),
        "audience": _AUDIENCE,
        "buildEnv": build_env,
        "region": path_region,
        "generation": generation,
        "expiresAtMs": int(record.get("expiresAtMs") or 0),
    }
    new_state = json.dumps(new_state_obj, ensure_ascii=False, indent=2).encode("utf-8")

    try:
        backup_dir = _backup([auth_file, state_file])
    except Exception as exc:
        return _abort(f"备份 MiniMax Code 登录态失败：{exc}")

    try:
        _write_private(auth_file, new_auth)
        _write_private(state_file, new_state)

        written_auth = json.loads(_read_file(auth_file).decode("utf-8"))
        written_records = written_auth.get("records") if isinstance(written_auth, dict) else {}
        written_rec = written_records.get(key) if isinstance(written_records, dict) else None
        if not _same_record(written_rec, record):
            raise SwitchError("写入 MiniMax Code 登录态后校验失败")
        written_state = json.loads(_read_file(state_file).decode("utf-8"))
        if (not isinstance(written_state, dict)
                or written_state.get("status") != "authenticated"
                or int(written_state.get("generation") or 0) != generation):
            raise SwitchError("写入 MiniMax Code auth-state.json 后校验失败")
    except Exception as exc:
        rollback_ok = _rollback(auth_file, state_file, existing_auth, existing_state, new_auth, new_state)
        message = str(exc) if isinstance(exc, SwitchError) else f"校验 MiniMax Code 登录态失败：{exc}"
        if not rollback_ok:
            message += "；恢复原登录态失败，请从备份恢复"
        return _abort(message, backup_dir)

    _prune_backups()
    mm.clear_cache()
    try:
        report.clear_current_accounts_cache()
    except Exception:
        pass

    launched = False
    warnings: list[str] = []
    if launch:
        if app_path:
            launched, launch_warning = wb_switch._launch_client(app_path)
            if launch_warning:
                warnings.append(launch_warning)
        else:
            warnings.append("未检测到本机 MiniMax Code 客户端，已写入登录态但未自动启动客户端")

    name = _text(account.get("name")) or acc_id
    return {
        "ok": True,
        "platform": PLATFORM,
        "account_id": acc_id,
        "uid": _text(account.get("uid")),
        "name": name,
        "already_current": False,
        "stopped": stopped,
        "launched": launched,
        "backup": backup_dir,
        "warning": "；".join(warnings),
        "message": f"已切换到「{name}」并重启客户端" if launched else f"已切换到「{name}」",
    }


def _ensure_token(account: dict) -> None:
    """用本工具已保存的 refresh_token 保证目标账号凭据可用（对齐 wb._ensure_token 语义）。"""
    exp = int(account.get("expires_at") or 0)
    now = time.time()
    if _text(account.get("access_token")) and (not exp or exp > now + 60):
        return
    res = mm._ensure_token(account)
    if isinstance(res, dict) and res.get("ok"):
        return
    error = (res or {}).get("error") if isinstance(res, dict) else ""
    raise SwitchError(error or "目标账号登录凭据已失效，请先重新授权后再切换")


def _rollback(auth_file: str, state_file: str, existing_auth: bytes | None,
              existing_state: bytes | None, new_auth: bytes, new_state: bytes) -> bool:
    ok = True
    for path, before, after in ((auth_file, existing_auth, new_auth),
                                (state_file, existing_state, new_state)):
        try:
            current = _read_file(path)
            if current == after:
                if before is None:
                    try:
                        os.remove(path)
                    except FileNotFoundError:
                        pass
                else:
                    _write_private(path, before)
            elif current != before:
                ok = False
        except Exception:
            ok = False
    return ok

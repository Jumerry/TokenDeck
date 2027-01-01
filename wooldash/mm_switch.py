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
_AUTH_LOCK_STALE_SECONDS = 90.0
_AUTH_LOCK_TIMEOUT_SECONDS = 2.0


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


def _walk_named_files(root: str, filename: str, max_depth: int = 5) -> list[str]:
    """在 data root 的 auth 目录下查找指定文件名（深度受限，避免扫到无关目录）。"""
    out: list[str] = []
    if not root or not os.path.isdir(root):
        return out
    for current, dirs, files in os.walk(root):
        depth = current[len(root):].count(os.sep)
        if depth >= max_depth:
            dirs[:] = []
        dirs.sort()
        if filename in files:
            out.append(os.path.join(current, filename))
    return out


def _scope_from_namespace_dir(namespace_home: str) -> tuple[str, str] | None:
    """从 ``<data root>/auth/<buildEnv>/<region>/<clientId>`` 目录结构读取 (buildEnv, region)。"""
    region_dir = os.path.dirname(os.path.abspath(namespace_home).rstrip(os.sep))
    env_dir = os.path.dirname(region_dir)
    build_env = os.path.basename(env_dir)
    region = os.path.basename(region_dir)
    if build_env in _BUILD_ENVS and region in _REGIONS:
        return build_env, region
    return None


def _scope_from_auth_state_file(path: str) -> tuple[str, str] | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    build_env = _text(data.get("buildEnv")).lower()
    region = _text(data.get("region")).lower()
    if not build_env and not region:
        return "prod", "cn"
    if build_env in _BUILD_ENVS and region in _REGIONS:
        return build_env, region
    return None


def _scope_from_auth_json_file(path: str) -> tuple[str, str] | None:
    """从 auth.json 的 record key 前缀 ``com.minimax.mcode.oauth.<buildEnv>.<region>`` 读取作用域。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, dict) or not records:
        return None
    service = str(next(iter(records))).split("\0", 1)[0]
    parts = service.split(".")
    if len(parts) < 2:
        return None
    region = parts[-1].lower()
    build_env = parts[-2].lower()
    if region in _REGIONS and build_env in _BUILD_ENVS:
        return build_env, region
    return None


def _scan_scopes(auth_root: str, filename: str, parser, preferred: str) -> tuple[str, str] | None:
    fallback = None
    for path in _walk_named_files(auth_root, filename):
        scope = parser(path)
        if not scope:
            continue
        if not preferred or scope[1] == preferred:
            return scope
        if fallback is None:
            fallback = scope
    return fallback


def _scan_namespace_dirs(auth_root: str, preferred: str) -> tuple[str, str] | None:
    fallback = None
    try:
        env_names = sorted(os.listdir(auth_root))
    except OSError:
        return None
    for build_env in env_names:
        if build_env not in _BUILD_ENVS:
            continue
        env_dir = os.path.join(auth_root, build_env)
        try:
            region_names = sorted(os.listdir(env_dir))
        except OSError:
            continue
        for region in region_names:
            if region not in _REGIONS:
                continue
            if not os.path.isdir(os.path.join(env_dir, region, _CLIENT_ID)):
                continue
            if preferred and region == preferred:
                return build_env, region
            if fallback is None:
                fallback = (build_env, region)
    return fallback


def resolve_auth_scope(data_dir: str, preferred_region: str | None = None) -> tuple[str, str]:
    """解析 data root 对应的 (buildEnv, region)，顺序对齐 Cockpit：
    ``auth-state.json`` → ``auth.json`` record key 前缀 → 命名空间目录 → 默认 ``prod/cn``。
    """
    root = os.path.abspath(os.path.expanduser(str(data_dir or "")))
    auth_root = os.path.join(root, "auth")
    preferred = _text(preferred_region).lower()
    preferred = preferred if preferred in _REGIONS else ""
    scope = _scan_scopes(auth_root, "auth-state.json", _scope_from_auth_state_file, preferred)
    if scope:
        return scope
    scope = _scan_scopes(auth_root, "auth.json", _scope_from_auth_json_file, preferred)
    if scope:
        return scope
    scope = _scan_namespace_dirs(auth_root, preferred)
    if scope:
        if preferred and preferred != scope[1]:
            return scope[0], preferred
        return scope
    return "prod", preferred or "cn"


def _default_data_root() -> str:
    """客户端默认 data root：MINIMAX_DATA_DIR → MAVIS_DATA_DIR → DATA_DIR → ~/.minimax。"""
    for key in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR", "DATA_DIR"):
        value = _text(os.environ.get(key))
        if value:
            return os.path.expanduser(value)
    return os.path.join(os.path.expanduser("~"), ".minimax")


def _resolve_auth_file(region: str, account: dict | None = None,
                       data_dir: str | None = None, auth_file: str | None = None) -> str:
    """定位目标客户端命名空间下的 auth.json。

    - 显式 ``auth_file`` 优先；未指定 ``data_dir`` 时 ``MINIMAX_AUTH_JSON`` 可覆盖默认命名空间
      （测试与高级用法）；
    - 指定 ``data_dir``（多实例）时按该 data root 的作用域推导命名空间，绝不写默认实例，
      也不受默认命名空间覆盖变量 ``MINIMAX_AUTH_JSON`` 影响；
    - 默认实例优先复用账号自身保存的 ``auth_file``（同 region 且文件存在），
      否则按默认 data root 作用域解析，再退回本机已有命名空间。
    """
    explicit = _text(auth_file) or ("" if data_dir else _text(os.environ.get("MINIMAX_AUTH_JSON")))
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    want = _region_scope(region)
    if data_dir:
        root = os.path.abspath(os.path.expanduser(str(data_dir)))
        build_env, region_dir = resolve_auth_scope(root, want)
        return os.path.join(root, "auth", build_env, region_dir, _CLIENT_ID, "auth.json")
    saved = _text((account or {}).get("auth_file"))
    if saved and os.path.isfile(saved):
        scope = _scope_from_namespace_dir(os.path.dirname(os.path.abspath(saved)))
        if scope and scope[1] == want:
            return os.path.abspath(saved)
    root = _default_data_root()
    build_env, region_dir = resolve_auth_scope(root, want)
    candidate = os.path.join(root, "auth", build_env, region_dir, _CLIENT_ID, "auth.json")
    if os.path.isfile(candidate):
        return candidate
    files = mm._local_auth_files()
    for path, found_region in files:
        if _region_scope(found_region) == want:
            return path
    if files:
        return files[0][0]
    return candidate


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
    if not access or (not uid and not _text(account.get("email"))):
        return False
    token_uid = _jwt_uid(access)
    if token_uid and uid:
        return token_uid == uid
    try:
        ident = mm_oauth._identity(access, region, timeout=3)
    except Exception:
        return False
    remote_uid = _text((ident or {}).get("uid"))
    if uid and remote_uid == uid:
        return True
    if uid and remote_uid:
        return False
    stored_email = _text(account.get("email")).lower()
    remote_email = _text((ident or {}).get("email")).lower()
    return bool(stored_email and remote_email and stored_email == remote_email)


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
    try:
        conn = store.connect()
        try:
            saved = store.update_imported_token(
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
        return False
    if not saved:
        return False
    account["access_token"] = access
    account["refresh_token"] = refresh
    account["token_type"] = token_type
    account["expires_at"] = new_exp
    mm.clear_cache()
    return True


def _candidate_client_auth_files(account: dict, region: str) -> list[str]:
    """该账号可能共享登录态的客户端 auth.json：默认命名空间、账号记录的 auth_file、绑定实例。"""
    out: list[str] = []

    def add(path) -> None:
        text = _text(path)
        if not text:
            return
        full = os.path.abspath(os.path.expanduser(text))
        if full not in out and os.path.isfile(full):
            out.append(full)

    try:
        for path, _reg in mm._local_auth_files():
            add(path)
    except Exception:
        pass
    add((account or {}).get("auth_file"))
    try:
        from . import instances as instances_mod
        data = instances_mod.list_instances(PLATFORM)
        default_id = instances_mod.DEFAULT_INSTANCE_ID
    except Exception:
        data, default_id = {}, ""
    account_id = _text((account or {}).get("account_id") or (account or {}).get("id"))
    for inst in (data.get("instances") or []) if isinstance(data, dict) else []:
        if not isinstance(inst, dict):
            continue
        if str(inst.get("id") or "") == default_id:
            continue
        if not account_id or _text(inst.get("bindAccountId")) != account_id:
            continue
        root = _text(inst.get("userDataDir"))
        if not root:
            continue
        try:
            add(_resolve_auth_file(region, account=account, data_dir=root))
        except Exception:
            continue
    return out


def _record_overlaps_tokens(record: dict, old_access: str, old_refresh: str) -> bool:
    access, refresh, _token_type = _record_tokens(record)
    return bool((old_access and access == old_access) or (old_refresh and refresh == old_refresh))


def _client_auth_payload(path: str) -> dict:
    try:
        data = json.loads(_read_file(path).decode("utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def shared_client_records(account: dict) -> list[dict]:
    """客户端 auth.json 中仍持有该账号当前 access/refresh 令牌（同一份授权）的记录。"""
    cur_access = _text((account or {}).get("access_token"))
    cur_refresh = _text((account or {}).get("refresh_token"))
    if not (cur_access or cur_refresh):
        return []
    region = _text((account or {}).get("region")) or "cn"
    out: list[dict] = []
    for path in _candidate_client_auth_files(account, region):
        records = _client_auth_payload(path).get("records")
        if not isinstance(records, dict):
            continue
        for key, rec in records.items():
            if not isinstance(rec, dict):
                continue
            if _record_overlaps_tokens(rec, cur_access, cur_refresh):
                out.append({"auth_file": path, "record_key": str(key), "record": rec})
    return out


def shared_client_paths(account: dict, old_access: str, old_refresh: str) -> list[str]:
    """持有指定旧令牌的客户端 auth.json 路径列表（续期前需要锁住的文件）。"""
    old_access = _text(old_access)
    old_refresh = _text(old_refresh)
    if not (old_access or old_refresh):
        return []
    region = _text((account or {}).get("region")) or "cn"
    out: list[str] = []
    for path in _candidate_client_auth_files(account, region):
        records = _client_auth_payload(path).get("records")
        if not isinstance(records, dict):
            continue
        if any(isinstance(rec, dict) and _record_overlaps_tokens(rec, old_access, old_refresh)
               for rec in records.values()):
            out.append(path)
    return out


def acquire_client_locks(paths: list[str], timeout: float = _AUTH_LOCK_TIMEOUT_SECONDS) -> list[str] | None:
    """按路径排序获取多个客户端 auth.lock 互斥；任一失败释放已获取的锁并返回 None。"""
    held: list[str] = []
    for path in sorted({os.path.abspath(p) for p in paths if _text(p)}):
        lock_dir = _acquire_client_lock(path, timeout=timeout)
        if not lock_dir:
            for item in held:
                _release_client_lock(item)
            return None
        held.append(lock_dir)
    return held


def release_client_locks(lock_dirs: list[str]) -> None:
    for lock_dir in reversed(list(lock_dirs or [])):
        _release_client_lock(lock_dir)


def _is_synthetic_uid(uid: str) -> bool:
    text = _text(uid)
    return text.startswith("mm_") and len(text) == 19


def alignable_client_records(account: dict, *, new_expires_ms: int,
                             exclude_paths: set[str] | None = None) -> list[tuple[str, str]]:
    """客户端当前活跃记录属于同一账号但凭据更旧（如上次回写失败）：返回 [(auth_file, key)]。

    只处理 ``client_current`` 的活跃记录且到期不晚于新凭据；优先用已知 UID 判断归属，
    UID 不明时再用 JWT / 官方用户信息确认，避免误改其它账号的登录。
    """
    account = account or {}
    uid = _text(account.get("uid"))
    email = _text(account.get("email")).lower()
    if not uid and not email:
        return []
    excluded = {os.path.abspath(p) for p in (exclude_paths or set()) if _text(p)}
    out: list[tuple[str, str]] = []
    try:
        candidates = mm.read_local_accounts(force=True, paths=candidate_auth_paths(account))
    except Exception:
        return []
    for cand in candidates:
        if not isinstance(cand, dict) or not cand.get("client_current"):
            continue
        path = _text(cand.get("source_file"))
        key = _text(cand.get("storage_key"))
        if not path or not key or os.path.abspath(path) in excluded:
            continue
        try:
            cand_exp_ms = int(cand.get("expires_at") or 0) * 1000
        except (TypeError, ValueError):
            cand_exp_ms = 0
        if new_expires_ms > 0 and cand_exp_ms > new_expires_ms:
            continue
        c_uid = _text(cand.get("uid"))
        same: bool | None = None
        if uid and c_uid and not _is_synthetic_uid(c_uid):
            same = (c_uid == uid)
        if same is None:
            rec = cand.get("auth_raw")
            same = (isinstance(rec, dict)
                    and _record_belongs_to_account(account, rec,
                                                   str(cand.get("region") or "cn")))
        if same:
            out.append((path, key))
    return out


def candidate_auth_paths(account: dict) -> list[tuple[str, str]]:
    """该账号可能共享的客户端 auth.json 及其 region（默认命名空间、账号 auth_file、绑定实例）。"""
    region = _text((account or {}).get("region")) or "cn"
    return [(path, mm._region_from_auth_path(path))
            for path in _candidate_client_auth_files(account, region)]


def candidate_local_accounts(account: dict) -> list[dict]:
    """读取上述候选 auth.json 中的登录记录（含绑定实例），用于采纳客户端已轮换的新凭据。"""
    paths = candidate_auth_paths(account)
    if not paths:
        return []
    return mm.read_local_accounts(force=True, paths=paths)


def _client_lock_dir(auth_file: str) -> str:
    """官方客户端用 proper-lockfile 锁 ``auth.lock``，实际互斥目录为 ``auth.lock.lock``。"""
    return os.path.join(os.path.dirname(os.path.abspath(auth_file)), "auth.lock.lock")


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import subprocess
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return str(pid) in (proc.stdout or "")
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _lock_dir_active(lock_dir: str) -> bool:
    try:
        age = time.time() - os.path.getmtime(lock_dir)
    except OSError:
        return False
    return age <= _AUTH_LOCK_STALE_SECONDS


def _acquire_client_lock(auth_file: str, timeout: float = _AUTH_LOCK_TIMEOUT_SECONDS) -> str:
    """与官方客户端互斥：mkdir ``auth.lock.lock``，超时或锁被占用时返回空串。"""
    lock_dir = _client_lock_dir(auth_file)
    deadline = time.time() + max(0.0, timeout)
    while True:
        try:
            os.makedirs(os.path.dirname(lock_dir), exist_ok=True)
            os.mkdir(lock_dir)
            return lock_dir
        except FileExistsError:
            if not _lock_dir_active(lock_dir):
                try:
                    os.rmdir(lock_dir)
                    continue
                except OSError:
                    pass
            if time.time() >= deadline:
                return ""
            time.sleep(0.05)
        except OSError:
            return ""


def _release_client_lock(lock_dir: str) -> None:
    if not lock_dir:
        return
    try:
        os.rmdir(lock_dir)
    except OSError:
        pass


def _state_writing_in_progress(state: dict) -> bool:
    """官方客户端处于 refreshing 事务中且事务进程仍存活时，不应覆盖其登录态。

    没有 owner（旧格式或异常中断遗留）时，官方客户端已不在写盘（它整个续期期间持锁），
    按遗留事务交给 ``stranded_refresh`` 恢复为 authenticated。
    """
    if not isinstance(state, dict) or str(state.get("status") or "") != "refreshing":
        return False
    refresh = state.get("refresh")
    owner = refresh.get("owner") if isinstance(refresh, dict) else None
    pid = owner.get("pid") if isinstance(owner, dict) else None
    if not pid:
        return False
    return _pid_alive(pid)


def client_refresh_in_progress(account: dict) -> bool:
    """官方客户端是否正在续期该账号：auth-state 处于 refreshing 或持有 auth.lock。"""
    region = _text((account or {}).get("region")) or "cn"
    for path in _candidate_client_auth_files(account, region):
        if _lock_dir_active(_client_lock_dir(path)):
            return True
        state_file = os.path.join(os.path.dirname(path), "auth-state.json")
        try:
            raw = _read_file(state_file)
            state = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            continue
        if _state_writing_in_progress(state):
            return True
    return False


def _fresh_authenticated_state(state: dict, record: dict, generation: int, expires_ms: int) -> dict:
    """按官方 ``authenticatedState`` 结构生成干净的认证状态，去掉刷新事务与冲突标记。"""
    scopes = record.get("scopes") if isinstance(record.get("scopes"), list) else list(_SCOPES)
    fresh = {
        "schemaVersion": state.get("schemaVersion") or 2,
        "status": "authenticated",
        "storeKind": state.get("storeKind") or "file",
        "clientId": _text(record.get("clientId")) or _CLIENT_ID,
        "scopes": list(scopes),
        "audience": _text(record.get("audience")) or _AUDIENCE,
        "generation": generation,
        "expiresAtMs": expires_ms,
    }
    for key in ("buildEnv", "region"):
        if state.get(key) is not None:
            fresh[key] = state.get(key)
        elif isinstance(record.get(key), str) and record.get(key):
            fresh[key] = record.get(key)
    return fresh


def _push_tokens_to_auth_file(path: str, *, old_access: str, old_refresh: str,
                              new_access: str, new_refresh: str, expires_ms: int,
                              token_type: str, lock_held: bool = False,
                              force_keys: set[str] | None = None) -> dict:
    """把一个客户端 auth.json 中与旧令牌重叠的记录更新为新凭据（generation + 1）。

    只会处理与本次 ``old_access / old_refresh`` 重叠的记录（同一份授权）；更新
    ``expiresAtMs``、令牌与 generation，并在该记录是当前 authenticated 记录时同步
    ``auth-state.json`` 的 generation / expiresAtMs，保证官方客户端认为登录仍然有效。
    """
    if lock_held:
        return _push_tokens_to_auth_file_locked(
            path, old_access=old_access, old_refresh=old_refresh,
            new_access=new_access, new_refresh=new_refresh,
            expires_ms=expires_ms, token_type=token_type, force_keys=force_keys)
    lock_dir = _acquire_client_lock(path)
    if not lock_dir:
        return {"ok": False, "error": "官方客户端正在写入登录态（auth.lock 被占用），已跳过本次回写"}
    try:
        return _push_tokens_to_auth_file_locked(
            path, old_access=old_access, old_refresh=old_refresh,
            new_access=new_access, new_refresh=new_refresh,
            expires_ms=expires_ms, token_type=token_type, force_keys=force_keys)
    finally:
        _release_client_lock(lock_dir)


def _push_tokens_to_auth_file_locked(path: str, *, old_access: str, old_refresh: str,
                                     new_access: str, new_refresh: str, expires_ms: int,
                                     token_type: str, force_keys: set[str] | None = None) -> dict:
    try:
        existing_auth = _read_file(path)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    if not existing_auth:
        return {"ok": True, "changed": False}
    try:
        parsed = json.loads(existing_auth.decode("utf-8"))
    except Exception:
        return {"ok": False, "error": "客户端 auth.json 不是有效 JSON，已跳过"}
    records = parsed.get("records") if isinstance(parsed, dict) else None
    if not isinstance(records, dict):
        return {"ok": True, "changed": False}
    state_file = os.path.join(os.path.dirname(path), "auth-state.json")
    try:
        existing_state = _read_file(state_file)
        state = json.loads(existing_state.decode("utf-8")) if existing_state else {}
    except Exception:
        existing_state, state = None, {}
    if not isinstance(state, dict):
        state = {}
    if _state_writing_in_progress(state):
        return {"ok": False, "error": "官方客户端正在续期登录态，已跳过本次回写", "auth_file": path}
    try:
        state_gen = int(state.get("generation") or 0)
    except (TypeError, ValueError):
        state_gen = 0
    state_status = str(state.get("status") or "")
    new_records = dict(records)
    updated_keys: list[str] = []
    active_new: tuple[int, int, dict] | None = None
    last_updated: tuple[int, int, dict] | None = None
    for key, rec in records.items():
        if not isinstance(rec, dict):
            continue
        try:
            rec_exp_ms = int(rec.get("expiresAtMs") or 0)
        except (TypeError, ValueError):
            rec_exp_ms = 0
        try:
            old_gen = int(rec.get("generation") or 0)
        except (TypeError, ValueError):
            old_gen = 0
        active_generation = (old_gen > 0 and old_gen == state_gen
                             and state_status in ("authenticated", "expired"))
        # 官方客户端续期事务会预占下一代 generation（credential.generation + 1）。
        stranded_refresh = (state_status == "refreshing" and old_gen > 0
                            and state_gen == old_gen + 1)
        overlaps = _record_overlaps_tokens(rec, old_access, old_refresh)
        forced = bool(force_keys and key in force_keys) and (active_generation or stranded_refresh)
        if not overlaps and not forced:
            continue
        if expires_ms > 0 and rec_exp_ms > expires_ms:
            continue
        # 未提供新的到期时间时保留记录原有到期时间，避免把客户端记录写成已过期。
        record_expires_ms = expires_ms if expires_ms > 0 else rec_exp_ms
        updated = dict(rec)
        updated["accessToken"] = new_access
        if new_refresh:
            updated["refreshToken"] = new_refresh
        if token_type:
            updated["tokenType"] = token_type
        updated["expiresAtMs"] = record_expires_ms
        updated["generation"] = old_gen + 1
        new_records[key] = updated
        updated_keys.append(key)
        last_updated = (updated["generation"], record_expires_ms, updated)
        if active_generation or stranded_refresh:
            active_new = (updated["generation"], record_expires_ms, updated)
    if not updated_keys:
        return {"ok": True, "changed": False}
    if active_new is None and not state and last_updated is not None and len(records) == 1:
        # 客户端没有可用的 auth-state.json 且只有这一条记录：补建官方 authenticated 状态，
        # 否则官方客户端读到缺失状态会一直显示未登录。
        active_new = last_updated
    new_payload = dict(parsed)
    new_payload["records"] = new_records
    new_auth = json.dumps(new_payload, ensure_ascii=False, indent=2).encode("utf-8")
    new_state: bytes | None = None
    if active_new is not None:
        fresh_state = _fresh_authenticated_state(state, active_new[2], active_new[0], active_new[1])
        new_state = json.dumps(fresh_state, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        backup_dir = _backup([path, state_file])
    except Exception:
        backup_dir = ""
    try:
        _write_private(path, new_auth)
        if new_state is not None:
            _write_private(state_file, new_state)
        written = json.loads(_read_file(path).decode("utf-8"))
        written_records = written.get("records") if isinstance(written, dict) else None
        if not isinstance(written_records, dict):
            raise SwitchError("写入客户端登录态后校验失败")
        for key in updated_keys:
            rec = written_records.get(key)
            if not isinstance(rec, dict):
                raise SwitchError("写入客户端登录态后校验失败")
            if rec.get("accessToken") != new_access:
                raise SwitchError("写入客户端登录态后校验失败")
            if new_refresh and rec.get("refreshToken") != new_refresh:
                raise SwitchError("写入客户端登录态后校验失败")
        if new_state is not None:
            written_state = json.loads(_read_file(state_file).decode("utf-8"))
            if (not isinstance(written_state, dict)
                    or str(written_state.get("status") or "") != "authenticated"
                    or int(written_state.get("generation") or 0) != active_new[0]
                    or int(written_state.get("expiresAtMs") or 0) != active_new[1]):
                raise SwitchError("写入客户端 auth-state.json 后校验失败")
    except Exception as exc:
        _rollback(path, state_file, existing_auth, existing_state, new_auth,
                  new_state if new_state is not None else existing_state)
        message = str(exc) if isinstance(exc, SwitchError) else f"同步客户端登录态失败：{exc}"
        return {"ok": False, "error": message, "auth_file": path, "backup": backup_dir}
    try:
        _prune_backups()
    except Exception:
        pass
    return {"ok": True, "changed": True, "auth_file": path, "backup": backup_dir,
            "records": len(updated_keys)}


def push_refreshed_credentials(account: dict, *, old_access: str, old_refresh: str,
                               new_access: str, new_refresh: str, expires_at: int,
                               token_type: str = "", held_locks: set[str] | None = None,
                               align_records: list[tuple[str, str]] | None = None) -> dict:
    """续期成功后，把新凭据回写给仍持有旧凭据的客户端 auth.json。

    MiniMax 每次续期都会轮换 refresh token；只更新本工具账号库会让共享同一份凭据的
    官方客户端在下次续期时拿到 ``invalid_grant`` 并被迫重新登录。这里像官方客户端
    自身续期一样同步记录与 ``auth-state.json``，让两边的登录态保持在同一份凭据上。
    """
    if not new_access or not (old_access or old_refresh):
        return {"ok": True, "updated": [], "errors": []}
    region = _text((account or {}).get("region")) or "cn"
    try:
        expires_seconds = int(expires_at or 0)
    except (TypeError, ValueError):
        expires_seconds = 0
    expires_ms = expires_seconds if expires_seconds >= 10 ** 11 else expires_seconds * 1000
    held = {os.path.abspath(p) for p in (held_locks or set()) if _text(p)}
    force_map: dict[str, set[str]] = {}
    for path, key in (align_records or []):
        if _text(path) and _text(key):
            force_map.setdefault(os.path.abspath(path), set()).add(_text(key))
    updated: list[str] = []
    errors: list[str] = []
    for path in _candidate_client_auth_files(account, region):
        try:
            res = _push_tokens_to_auth_file(
                path, old_access=_text(old_access), old_refresh=_text(old_refresh),
                new_access=_text(new_access), new_refresh=_text(new_refresh),
                expires_ms=expires_ms, token_type=_text(token_type),
                lock_held=os.path.abspath(path) in held,
                force_keys=force_map.get(os.path.abspath(path)))
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        if res.get("changed"):
            updated.append(path)
        if not res.get("ok"):
            errors.append(f"{_client_file_label(path)}: {res.get('error') or '同步失败'}")
    return {"ok": not errors, "updated": updated, "errors": errors}


def _client_file_label(path: str) -> str:
    """回写错误里的客户端标识：默认/实例根目录名 + region，避免多个实例都显示 mcode-public。"""
    try:
        root = os.path.dirname(_auth_home_from_file(path))
        name = os.path.basename(root) or root
        _build_env, region_dir = _scope_from_file(path)
        return f"{name}/{region_dir}"
    except Exception:
        return path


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
    for key in ("clientId", "scopes", "audience", "tokenType"):
        if rec.get(key) != expect.get(key):
            return False
    if (rec.get("accessToken") != expect.get("accessToken")
            or rec.get("refreshToken") != expect.get("refreshToken")):
        return False
    try:
        if int(rec.get("expiresAtMs") or 0) != int(expect.get("expiresAtMs") or 0):
            return False
        if int(rec.get("generation") or 0) != int(expect.get("generation") or 0):
            return False
    except (TypeError, ValueError):
        return False
    return True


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
        rec_exp = int(rec.get("expiresAtMs") or 0)
        acc_exp = int(float(account.get("expires_at") or 0)) * 1000
    except (TypeError, ValueError):
        return False
    if rec_exp and rec_exp <= int(time.time()) * 1000:
        return False
    if acc_exp and rec_exp != acc_exp:
        return False
    try:
        generation = int(rec.get("generation") or 0)
        build_env, region = _scope_from_file(auth_file)
        return (generation > 0
                and int(state.get("generation") or 0) == generation
                and state.get("status") == "authenticated"
                and state.get("storeKind") == "file"
                and state.get("clientId") == _CLIENT_ID
                and state.get("scopes") == list(_SCOPES)
                and state.get("audience") == _AUDIENCE
                and state.get("buildEnv") == build_env
                and state.get("region") == region
                and int(state.get("expiresAtMs") or 0) == int(rec.get("expiresAtMs") or 0))
    except (TypeError, ValueError):
        return False


def _record_key_for_file(auth_file: str) -> str:
    """按 auth.json 所在命名空间计算客户端 record key。"""
    scope = _scope_from_namespace_dir(os.path.dirname(os.path.abspath(auth_file)))
    build_env, region = scope if scope else _scope_from_file(auth_file)
    return _record_key(_auth_home_from_file(auth_file), build_env, region)


def _prepare_locked(account_id: str, *, user_data_dir: str | None = None,
                    auth_file: str | None = None) -> dict:
    """切号前在账号凭据锁内采纳客户端较新的登录态，并返回待复核的快照。"""
    acc_id = _text(account_id)
    if not acc_id:
        return {"ok": False, "error": "缺少账号 ID"}
    account = mm.find_account(acc_id, force=True)
    if not account:
        return {"ok": False, "error": "未找到该账号的登录凭据，请刷新账号列表后重试"}
    region = _text(account.get("region")) or "cn"
    path = _resolve_auth_file(region, account=account, data_dir=user_data_dir,
                              auth_file=auth_file)
    key = _record_key_for_file(path)
    try:
        record = _read_target_record(path, key)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    adopted = _adopt_fresher_record(account, record, region) if record else False
    if adopted:
        account = mm.find_account(acc_id, force=True) or account
    return {
        "ok": True,
        "account_id": acc_id,
        "account": dict(account),
        "auth_file": path,
        "record_key": key,
        "snapshot": record,
        "adopted": adopted,
    }


def prepare_client_switch(account_id: str, *, user_data_dir: str | None = None,
                          auth_file: str | None = None) -> dict:
    """切号准备：持账号级凭据锁，采纳客户端较新的登录态（对齐 Cockpit prepare_client_switch）。

    调用方完成切号（或放弃）后必须调用 ``finish_client_switch(prepared)`` 释放锁；
    停止客户端后应调用 ``recheck_client_switch(prepared)`` 复核退出时刷新的凭据。
    """
    acc_id = _text(account_id)
    if not acc_id:
        return {"ok": False, "error": "缺少账号 ID"}
    lock = mm._account_lock(acc_id)
    lock.acquire()
    prepared = None
    try:
        prepared = _prepare_locked(acc_id, user_data_dir=user_data_dir, auth_file=auth_file)
    finally:
        if not isinstance(prepared, dict) or not prepared.get("ok"):
            lock.release()
    prepared["_lock"] = lock
    return prepared


def recheck_client_switch(prepared: dict) -> dict:
    """客户端退出后复核：仅当盘上记录相对准备阶段发生变化时，才校验归属并采纳新凭据。"""
    if not isinstance(prepared, dict) or not prepared.get("ok"):
        return {"ok": False, "error": "无效的切号准备状态"}
    acc_id = _text(prepared.get("account_id"))
    path = _text(prepared.get("auth_file"))
    key = _text(prepared.get("record_key"))
    account = mm.find_account(acc_id, force=True) or dict(prepared.get("account") or {})
    if not account:
        return {"ok": False, "error": "未找到该账号的登录凭据"}
    try:
        record = _read_target_record(path, key)
    except SwitchError as exc:
        return {"ok": False, "error": str(exc)}
    if record == prepared.get("snapshot"):
        return {"ok": True, "adopted": False, "account_id": acc_id}
    region = _text(account.get("region")) or "cn"
    adopted = _adopt_fresher_record(account, record, region) if record else False
    prepared["snapshot"] = record
    if adopted:
        prepared["account"] = dict(mm.find_account(acc_id, force=True) or account)
    return {"ok": True, "adopted": adopted, "account_id": acc_id}


def finish_client_switch(prepared: dict) -> None:
    """释放 ``prepare_client_switch`` 持有的账号凭据锁。"""
    if isinstance(prepared, dict):
        lock = prepared.pop("_lock", None)
        if lock is not None:
            try:
                lock.release()
            except RuntimeError:
                pass


def switch_account(account_id: str, *, app_override: str | None = None,
                   launch: bool = True, stop_client: bool = True,
                   user_data_dir: str | None = None,
                   auth_file: str | None = None) -> dict:
    """把本工具账号库中的 MiniMax Code 账号写入本机客户端并重启客户端。

    ``user_data_dir`` 为多实例 data root 时只写该实例命名空间，不触碰默认实例。
    """
    if not _SWITCH_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "正在切换 MiniMax Code 账号，请稍后重试"}
    try:
        return _switch_locked(account_id, app_override=app_override,
                              launch=launch, stop_client=stop_client,
                              user_data_dir=user_data_dir, auth_file=auth_file)
    finally:
        _SWITCH_LOCK.release()


def _switch_locked(account_id: str, *, app_override: str | None,
                   launch: bool, stop_client: bool,
                   user_data_dir: str | None = None,
                   auth_file: str | None = None) -> dict:
    acc_id = _text(account_id)
    if not acc_id:
        return {"ok": False, "error": "缺少账号 ID"}
    with mm._account_lock(acc_id):
        return _switch_with_lock(acc_id, app_override=app_override, launch=launch,
                                 stop_client=stop_client, user_data_dir=user_data_dir,
                                 auth_file=auth_file)


def _switch_with_lock(acc_id: str, *, app_override: str | None, launch: bool,
                      stop_client: bool, user_data_dir: str | None,
                      auth_file: str | None) -> dict:
    account = mm.find_account(acc_id, force=True)
    if not account:
        return {"ok": False, "error": "未找到该账号的登录凭据，请刷新账号列表后重试"}

    region = _text(account.get("region")) or "cn"
    instance_scope = bool(_text(user_data_dir) or _text(auth_file))
    auth_file = _resolve_auth_file(region, account=account, data_dir=user_data_dir,
                                   auth_file=auth_file)
    state_file = os.path.join(os.path.dirname(auth_file), "auth-state.json")
    auth_home = _auth_home_from_file(auth_file)
    scope = _scope_from_namespace_dir(os.path.dirname(os.path.abspath(auth_file)))
    build_env, path_region = scope if scope else _scope_from_file(auth_file)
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
        _record_switch_meta(account, auth_file)
        _bind_default_instance(acc_id, instance_scope)
        return {
            "ok": True,
            "platform": PLATFORM,
            "account_id": acc_id,
            "uid": _text(account.get("uid")),
            "name": _text(account.get("name")) or acc_id,
            "already_current": True,
            "stopped": False,
            "launched": False,
            "auth_file": auth_file,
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
    _record_switch_meta(account, auth_file)
    _bind_default_instance(acc_id, instance_scope)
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
    if launched and not instance_scope:
        try:
            from . import instances
            for _ in range(6):
                pids = wb_switch._find_running_pids(app_path, PLATFORM)
                if pids:
                    instances.record_default_pid(pids[0], platform=PLATFORM)
                    break
                time.sleep(0.15)
        except Exception:
            pass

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
        "auth_file": auth_file,
        "backup": backup_dir,
        "warning": "；".join(warnings),
        "message": f"已切换到「{name}」并重启客户端" if launched else f"已切换到「{name}」",
    }


def _bind_default_instance(acc_id: str, instance_scope: bool) -> None:
    """默认实例切号后记录绑定账号（对齐 Cockpit ``switch_default_account_and_start``）。

    多实例 data root 切号只写实例自身，不改默认实例绑定。
    """
    if instance_scope:
        return
    try:
        from . import instances
        instances.bind_default_account(PLATFORM, acc_id)
    except Exception:
        pass


def _record_switch_meta(account: dict, auth_file: str) -> None:
    """切号成功后记录 last_used / last_switched_at 与本次写入的 auth_file。"""
    try:
        mm.touch_last_used(account, switched=True)
    except Exception:
        pass
    try:
        mm._persist_account_meta(account, {"auth_file": auth_file})
    except Exception:
        pass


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

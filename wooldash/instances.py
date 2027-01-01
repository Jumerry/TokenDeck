"""WorkBuddy 系列多实例管理（对齐 Cockpit workbuddy/codebuddy instance）。

实例配置保存在数据目录的 ``<platform>_instances.json``：

- WorkBuddy 国内版：配置根 ``~/.workbuddy``，Electron ``userData`` 为 ``{config}/app``；
- WorkBuddy Code 国内版：``userData`` 为应用数据目录 ``CodeBuddy CN``；
- WorkBuddy Code 国际版：``userData`` 为应用数据目录 ``CodeBuddy``。
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid

from . import apps, ospaths, proc_utils, store

DEFAULT_INSTANCE_ID = "__default__"
PLATFORMS = ("workbuddy", "codebuddy_cn", "codebuddy",
             "trae_cn", "trae_solo_cn", "trae", "trae_solo", "minimaxcode")
_INSTANCE_LOCK = threading.RLock()
_INSTANCE_LOCAL = threading.local()
_LOCK_TIMEOUT = 5.0
_INSTANCE_FILES = {
    "workbuddy": "workbuddy_instances.json",
    "codebuddy_cn": "codebuddy_cn_instances.json",
    "codebuddy": "codebuddy_instances.json",
    "trae_cn": "trae_cn_instances.json",
    "trae_solo_cn": "trae_solo_cn_instances.json",
    "trae": "trae_instances.json",
    "trae_solo": "trae_solo_instances.json",
    "minimaxcode": "minimax_code_instances.json",
}
_CONFIG_ENV = {
    "workbuddy": "WORKBUDDY_CONFIG_DIR",
    "codebuddy_cn": "CODEBUDDY_CN_USER_DATA_DIR",
    "codebuddy": "CODEBUDDY_USER_DATA_DIR",
    "trae_cn": "TRAE_CN_DATA_DIR",
    "trae_solo_cn": "TRAE_SOLO_CN_DATA_DIR",
    "trae": "TRAE_DATA_DIR",
    "trae_solo": "TRAE_SOLO_DATA_DIR",
}


def _platform(platform: str | None) -> str:
    plat = str(platform or "workbuddy").strip() or "workbuddy"
    if plat not in PLATFORMS:
        raise ValueError("不支持的实例平台")
    return plat


def _synchronized(fn):
    """串行化实例配置的读改写（进程内 RLock + 跨进程文件锁），避免并发写互相覆盖。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        platform = kwargs.get("platform")
        if platform is None and len(args) >= 2:
            platform = args[1]
        plat = _platform(platform or "workbuddy")
        depths = getattr(_INSTANCE_LOCAL, "depths", None)
        if depths is None:
            depths = _INSTANCE_LOCAL.depths = {}
        with _INSTANCE_LOCK:
            if depths.get(plat):
                depths[plat] += 1
                try:
                    return fn(*args, **kwargs)
                finally:
                    depths[plat] -= 1
            with _file_lock(plat):
                depths[plat] = 1
                try:
                    return fn(*args, **kwargs)
                finally:
                    depths[plat] = 0
    return wrapper


@contextlib.contextmanager
def _file_lock(platform: str = "workbuddy"):
    path = f"{_instances_path(platform)}.lock"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        deadline = time.monotonic() + max(0.0, _LOCK_TIMEOUT)
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ValueError("实例配置正被其他进程占用，请稍后重试")
                    time.sleep(0.05)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ValueError("实例配置正被其他进程占用，请稍后重试")
                    time.sleep(0.05)
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt
                    try:
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off", ""):
            return False
    return default


def _home() -> str:
    return os.path.expanduser("~")


def _instances_path(platform: str = "workbuddy") -> str:
    plat = _platform(platform)
    os.makedirs(store.DATA_DIR, exist_ok=True)
    return os.path.join(store.DATA_DIR, _INSTANCE_FILES[plat])


def _default_config_dir(platform: str = "workbuddy") -> str:
    plat = _platform(platform)
    if plat == "minimaxcode":
        # 对齐 Cockpit / 客户端 getExplicitDataDirArg 的优先级
        for key in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR", "DATA_DIR"):
            value = str(os.environ.get(key) or "").strip()
            if value:
                return os.path.abspath(os.path.expanduser(value))
        return os.path.join(_home(), ".minimax")
    env = os.environ.get(_CONFIG_ENV.get(plat) or "")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if plat == "workbuddy":
        return os.path.join(_home(), ".workbuddy")
    base = ospaths.app_support_base(_home())
    if plat == "codebuddy_cn":
        return os.path.join(base, "CodeBuddy CN")
    if plat == "codebuddy":
        return os.path.join(base, "CodeBuddy")
    if plat == "trae_cn":
        return os.path.join(base, "Trae CN")
    if plat == "trae_solo_cn":
        return os.path.join(base, "TRAE SOLO CN")
    if plat == "trae":
        return os.path.join(base, "Trae")
    return os.path.join(base, "TRAE SOLO")


def _default_user_data_dir(platform: str = "workbuddy") -> str:
    plat = _platform(platform)
    if plat == "workbuddy":
        env = os.environ.get("WORKBUDDY_USER_DATA_DIR")
        if env:
            return os.path.abspath(os.path.expanduser(env))
        preferred = os.path.join(_default_config_dir(plat), "app")
        if os.path.isdir(preferred):
            return preferred
        # 对齐 Cockpit：官方安装可能使用平台应用数据目录而非 ~/.workbuddy/app。
        app_data = os.path.join(ospaths.app_support_base(_home()), "WorkBuddy")
        if os.path.isdir(app_data):
            return app_data
        return preferred
    return _default_config_dir(plat)


def _empty_store() -> dict:
    return {
        "instances": [],
        "defaultSettings": {
            "bindAccountId": None,
            "extraArgs": "",
            "followLocalAccount": True,
            "lastPid": None,
            "lastPidStart": None,
        },
    }


def _load(platform: str = "workbuddy") -> dict:
    path = _instances_path(platform)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    out = _empty_store()
    if isinstance(data.get("instances"), list):
        out["instances"] = [x for x in data["instances"] if isinstance(x, dict) and x.get("id")]
    ds = data.get("defaultSettings")
    if isinstance(ds, dict):
        out["defaultSettings"].update({
            "bindAccountId": ds.get("bindAccountId") or None,
            "extraArgs": str(ds.get("extraArgs") or "").strip(),
            "followLocalAccount": _as_bool(ds.get("followLocalAccount", True), True),
            "lastPid": ds.get("lastPid") if isinstance(ds.get("lastPid"), int) else None,
            "lastPidStart": (ds.get("lastPidStart")
                             if isinstance(ds.get("lastPidStart"), str) else None),
        })
    return out


def _save(data: dict, platform: str = "workbuddy") -> None:
    path = _instances_path(platform)
    tmp = f"{path}.tmp-{os.getpid()}-{time.time_ns()}"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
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


def resolve_runtime_dirs(user_data_dir: str, platform: str = "workbuddy") -> tuple[str, str]:
    plat = _platform(platform)
    raw = str(user_data_dir or "").strip()
    if not raw:
        raise ValueError("实例目录为空")
    path = os.path.abspath(os.path.expanduser(raw))
    if plat == "workbuddy":
        if os.path.basename(path).lower() == "app":
            return os.path.dirname(path), path
        return path, os.path.join(path, "app")
    return path, path


def _initialized(path: str) -> bool:
    try:
        return os.path.isdir(path) and bool(os.listdir(path))
    except OSError:
        return False


def _pid_alive(pid) -> bool:
    return proc_utils.pid_alive(pid)


def _pid_running(pid, start_token: str | None = None) -> bool:
    if not _pid_alive(pid):
        return False
    token = str(start_token or "").strip()
    if not token:
        return True
    current = proc_utils.pid_start_token(pid)
    return not current or current == token


def _view(raw: dict, *, platform: str = "workbuddy", is_default: bool = False,
          default_settings: dict | None = None) -> dict:
    plat = _platform(platform)
    ds = default_settings or {}
    user_data_dir = str(raw.get("userDataDir") or raw.get("user_data_dir") or "")
    bind_id = raw.get("bindAccountId", raw.get("bind_account_id"))
    last_pid = raw.get("lastPid", raw.get("last_pid"))
    last_pid_start = raw.get("lastPidStart")
    if is_default:
        user_data_dir = _default_user_data_dir(plat)
        bind_id = ds.get("bindAccountId")
        last_pid = ds.get("lastPid")
        last_pid_start = ds.get("lastPidStart")
        extra_args = str(ds.get("extraArgs") or "")
        follow_local = _as_bool(ds.get("followLocalAccount", True), True)
        name = "默认实例"
        created_at = 0
        last_launched_at = None
        working_dir = None
    else:
        extra_args = str(raw.get("extraArgs") or "")
        follow_local = False
        name = str(raw.get("name") or "")
        created_at = int(raw.get("createdAt") or 0)
        last_launched_at = raw.get("lastLaunchedAt")
        working_dir = raw.get("workingDir")
    running = _pid_running(last_pid, last_pid_start)
    return {
        "id": DEFAULT_INSTANCE_ID if is_default else str(raw.get("id") or ""),
        "platform": plat,
        "name": name,
        "userDataDir": user_data_dir,
        "workingDir": working_dir,
        "extraArgs": extra_args,
        "bindAccountId": bind_id or None,
        "createdAt": created_at,
        "lastLaunchedAt": last_launched_at,
        "lastPid": int(last_pid) if running and last_pid else None,
        "lastPidStart": last_pid_start if running else None,
        "running": running,
        "initialized": _initialized(user_data_dir),
        "isDefault": is_default,
        "followLocalAccount": follow_local,
        "initMode": "default" if is_default else str(raw.get("initMode") or "copy"),
    }


def _defaults_payload(platform: str) -> dict:
    plat = _platform(platform)
    ds = _load(plat)["defaultSettings"]
    return {
        "rootDir": os.path.join(store.DATA_DIR, "instances", plat),
        "defaultUserDataDir": _default_user_data_dir(plat),
        "defaultConfigDir": _default_config_dir(plat),
        "defaultSettings": ds,
    }


def list_instances(platform: str = "workbuddy") -> dict:
    plat = _platform(platform)
    data = _load(plat)
    ds = data["defaultSettings"]
    out = [_view({}, platform=plat, is_default=True, default_settings=ds)]
    out.extend(_view(item, platform=plat, default_settings=ds) for item in data["instances"])
    return {"ok": True, "platform": plat, "instances": out, **_defaults_payload(plat)}


def _unique(data: dict, name: str, user_data_dir: str, current_id: str | None = None,
            platform: str = "workbuddy") -> None:
    low_name = name.strip().lower()
    target_root, _ = resolve_runtime_dirs(user_data_dir, platform)
    low_dir = os.path.normcase(os.path.realpath(target_root))
    for item in data["instances"]:
        if current_id and item.get("id") == current_id:
            continue
        if str(item.get("name") or "").strip().lower() == low_name:
            raise ValueError("实例名称已存在")
        try:
            existing_root, _ = resolve_runtime_dirs(str(item.get("userDataDir") or ""), platform)
        except ValueError:
            existing_root = ""
        if existing_root and os.path.normcase(os.path.realpath(existing_root)) == low_dir:
            raise ValueError("实例目录已存在")


def _copy_tree_unique(source: str, dest: str) -> None:
    src = os.path.abspath(os.path.expanduser(source))
    dst = os.path.abspath(os.path.expanduser(dest))
    if not os.path.isdir(src):
        raise ValueError(f"复制来源目录不存在：{src}")
    if os.path.exists(dst) and os.path.isdir(dst) and os.listdir(dst):
        raise ValueError(f"复制来源实例需要空目录：{dst}")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=True)


@_synchronized
def create_instance(payload: dict, platform: str = "workbuddy") -> dict:
    plat = _platform(platform)
    payload = payload if isinstance(payload, dict) else {}
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("实例名称不能为空")
    if name in (".", ".."):
        raise ValueError("实例名称无效")
    raw_dir = str(payload.get("userDataDir") or payload.get("user_data_dir") or "").strip()
    if not raw_dir:
        raise ValueError("实例目录不能为空")
    user_data_dir = os.path.expanduser(raw_dir)
    data = _load(plat)
    _unique(data, name, user_data_dir, platform=plat)
    init_mode = str(payload.get("initMode") or payload.get("init_mode") or "copy").strip().lower()
    config_dir, electron_dir = resolve_runtime_dirs(user_data_dir, plat)
    real_config = os.path.realpath(config_dir)
    real_config_key = os.path.normcase(real_config)
    for default_dir in (_default_config_dir(plat), _default_user_data_dir(plat)):
        if real_config_key == os.path.normcase(os.path.realpath(default_dir)):
            raise ValueError("实例目录不能与默认实例目录相同")
    for item in data["instances"]:
        try:
            existing_root, _ = resolve_runtime_dirs(str(item.get("userDataDir") or ""), plat)
        except ValueError:
            continue
        if os.path.normcase(os.path.realpath(existing_root)) == real_config_key:
            raise ValueError("实例目录已存在")
    if init_mode in ("existingdir", "existing_dir", "existing"):
        init_mode = "existing"
        if not os.path.isdir(config_dir):
            raise ValueError(f"所选目录不存在：{config_dir}")
    elif init_mode == "empty":
        if os.path.isdir(config_dir) and os.listdir(config_dir):
            raise ValueError(f"空白实例需要目标目录为空：{config_dir}")
        os.makedirs(config_dir, exist_ok=True)
        os.makedirs(electron_dir, exist_ok=True)
    else:
        source_id = payload.get("copySourceInstanceId") or payload.get("copy_source_instance_id")
        if source_id and source_id != DEFAULT_INSTANCE_ID:
            src_item = next((x for x in data["instances"] if x.get("id") == source_id), None)
            if not src_item:
                raise ValueError("复制来源实例不存在")
            source_dir, _ = resolve_runtime_dirs(str(src_item.get("userDataDir") or ""), plat)
        else:
            source_dir = _default_config_dir(plat)
            if plat != "workbuddy":
                source_dir = _default_user_data_dir(plat)
        if os.path.abspath(source_dir).lower() == os.path.abspath(config_dir).lower():
            raise ValueError("实例目录不能与复制来源相同")
        _copy_tree_unique(source_dir, config_dir)
        init_mode = "copy"
    now_ms = int(time.time() * 1000)
    item = {
        "id": str(uuid.uuid4()),
        "name": name,
        "userDataDir": user_data_dir,
        "workingDir": payload.get("workingDir") or None,
        "extraArgs": str(payload.get("extraArgs") or "").strip(),
        "bindAccountId": str(payload.get("bindAccountId") or "").strip() or None,
        "createdAt": now_ms,
        "lastLaunchedAt": None,
        "lastPid": None,
        "lastPidStart": None,
        "initMode": init_mode,
    }
    data["instances"].append(item)
    _save(data, plat)
    return {"ok": True, "platform": plat, "instance": _view(item, platform=plat)}


def _has_key(payload: dict, *keys: str) -> bool:
    return any(k in payload for k in keys)


@_synchronized
def update_instance(payload: dict, platform: str = "workbuddy") -> dict:
    plat = _platform(platform)
    payload = payload if isinstance(payload, dict) else {}
    instance_id = str(payload.get("id") or payload.get("instanceId") or "").strip()
    if not instance_id:
        raise ValueError("缺少实例 ID")
    data = _load(plat)
    if instance_id == DEFAULT_INSTANCE_ID:
        ds = data["defaultSettings"]
        if _has_key(payload, "bindAccountId", "bind_account_id"):
            ds["bindAccountId"] = str(payload.get("bindAccountId") or payload.get("bind_account_id") or "").strip() or None
            ds["followLocalAccount"] = False
        if _has_key(payload, "extraArgs", "extra_args"):
            ds["extraArgs"] = str(payload.get("extraArgs") or payload.get("extra_args") or "").strip()
        if _has_key(payload, "followLocalAccount", "follow_local_account"):
            ds["followLocalAccount"] = _as_bool(
                payload.get("followLocalAccount", payload.get("follow_local_account")), True)
            if ds["followLocalAccount"]:
                ds["bindAccountId"] = None
        _save(data, plat)
        return {"ok": True, "platform": plat,
                "instance": _view({}, platform=plat, is_default=True, default_settings=ds)}
    item = next((x for x in data["instances"] if x.get("id") == instance_id), None)
    if not item:
        raise ValueError("实例不存在")
    if _has_key(payload, "name"):
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("实例名称不能为空")
        if name in (".", ".."):
            raise ValueError("实例名称无效")
        _unique(data, name, str(item.get("userDataDir") or ""), current_id=instance_id, platform=plat)
        item["name"] = name
    if _has_key(payload, "extraArgs", "extra_args"):
        item["extraArgs"] = str(payload.get("extraArgs") or payload.get("extra_args") or "").strip()
    if _has_key(payload, "bindAccountId", "bind_account_id"):
        item["bindAccountId"] = str(payload.get("bindAccountId") or payload.get("bind_account_id") or "").strip() or None
    if _has_key(payload, "workingDir", "working_dir"):
        item["workingDir"] = payload.get("workingDir") or payload.get("working_dir") or None
    _save(data, plat)
    return {"ok": True, "platform": plat, "instance": _view(item, platform=plat)}


def bind_default_account(platform: str, account_id: str) -> None:
    """记录默认实例当前绑定的账号（对齐 Cockpit 切号后 ``update_default_settings``）。

    绑定账号后 ``followLocalAccount`` 自动关闭（与 ``update_instance`` 一致）；
    非多实例平台或空账号 ID 直接忽略。
    """
    plat = str(platform or "").strip()
    acc_id = str(account_id or "").strip()
    if plat not in PLATFORMS or not acc_id:
        return
    update_instance({"id": DEFAULT_INSTANCE_ID, "bindAccountId": acc_id}, plat)


@_synchronized
def record_default_pid(pid, platform: str = "workbuddy") -> None:
    """记录默认实例最近启动的客户端 PID（TRAE 切号启动后调用，用于运行中刷新保护）。"""
    plat = _platform(platform)
    data = _load(plat)
    ds = data["defaultSettings"]
    value = int(pid) if pid else None
    ds["lastPid"] = value
    ds["lastPidStart"] = (proc_utils.pid_start_token(value) if value else "") or None
    _save(data, plat)


def trae_bound_account_contexts() -> list[dict]:
    """默认实例和子实例当前绑定的 TRAE 账号及其 storage.json。"""
    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for plat in ("trae_cn", "trae_solo_cn", "trae", "trae_solo"):
        data = _load(plat)
        default = data.get("defaultSettings") or {}
        default_id = str(default.get("bindAccountId") or "").strip()
        if default_id:
            storage_path = os.path.join(
                _default_user_data_dir(plat), "User", "globalStorage", "storage.json")
            key = (plat, default_id, os.path.normcase(os.path.abspath(storage_path)))
            seen.add(key)
            out.append({
                "platform": plat,
                "account_id": default_id,
                "storage_path": storage_path,
                "running": _pid_running(default.get("lastPid"), default.get("lastPidStart")),
            })
        for item in data.get("instances") or []:
            account_id = str(item.get("bindAccountId") or "").strip()
            if not account_id:
                continue
            storage_path = os.path.join(
                str(item.get("userDataDir") or ""), "User", "globalStorage", "storage.json")
            key = (plat, account_id, os.path.normcase(os.path.abspath(storage_path)))
            if key in seen:
                continue
            out.append({
                "platform": plat,
                "account_id": account_id,
                "storage_path": storage_path,
                "running": _pid_running(item.get("lastPid"), item.get("lastPidStart")),
            })
            seen.add(key)
    return out


def trae_running_bound_accounts() -> dict[str, str]:
    return {item["account_id"]: item["storage_path"]
            for item in trae_bound_account_contexts() if item.get("running")}


def _safe_remove_dir(path: str, extra_protected: list[str] | None = None) -> None:
    raw = os.path.abspath(os.path.expanduser(str(path or "")))
    if not raw or raw == os.sep or raw == os.path.dirname(raw):
        raise ValueError("拒绝删除不安全的实例目录")
    if os.path.islink(raw):
        raise ValueError("实例目录是符号链接，拒绝删除")
    real = os.path.realpath(raw)
    home = os.path.realpath(_home())
    if real == os.sep or real == home:
        raise ValueError("拒绝删除不安全的实例目录")
    try:
        inside = os.path.commonpath([home, real])
    except ValueError:
        inside = ""
    if not inside or os.path.normcase(inside) != os.path.normcase(home):
        raise ValueError("只允许删除用户主目录内的实例目录")
    protected: list[str] = []
    for plat in PLATFORMS:
        protected.extend([_default_config_dir(plat), _default_user_data_dir(plat)])
    if extra_protected:
        protected.extend(str(p) for p in extra_protected if str(p or "").strip())
    for protected_dir in protected:
        protected_abs = os.path.realpath(protected_dir)
        if not protected_abs:
            continue
        if os.path.normcase(real) == os.path.normcase(protected_abs):
            raise ValueError("受保护的实例目录不可删除")
        try:
            common = os.path.commonpath([real, protected_abs])
        except ValueError:
            common = ""
        if common and os.path.normcase(common) == os.path.normcase(real):
            raise ValueError("实例目录包含受保护的实例目录，拒绝删除")
        if common and os.path.normcase(common) == os.path.normcase(protected_abs):
            raise ValueError("实例目录位于受保护的实例目录内，拒绝删除")
    if os.path.isdir(real):
        shutil.rmtree(real)


@_synchronized
def delete_instance(payload: dict, platform: str = "workbuddy") -> dict:
    plat = _platform(platform)
    payload = payload if isinstance(payload, dict) else {}
    instance_id = str(payload.get("id") or payload.get("instanceId") or "").strip()
    if not instance_id:
        raise ValueError("缺少实例 ID")
    if instance_id == DEFAULT_INSTANCE_ID:
        raise ValueError("默认实例不可删除")
    data = _load(plat)
    idx = next((i for i, x in enumerate(data["instances"]) if x.get("id") == instance_id), -1)
    if idx < 0:
        raise ValueError("实例不存在")
    item = data["instances"][idx]
    if _pid_running(item.get("lastPid"), item.get("lastPidStart")):
        if not _stop_pid(item.get("lastPid")):
            raise ValueError("实例仍在运行且无法停止，请手动退出客户端后重试")
        data = _load(plat)
        idx = next((i for i, x in enumerate(data["instances"]) if x.get("id") == instance_id), -1)
        if idx < 0:
            # 停止期间实例记录已被其他进程移除/修改，不再按旧的目录信息删除文件。
            return {"ok": True, "platform": plat, "deleted": instance_id}
        item = data["instances"][idx]
    init_mode = str(item.get("initMode") or "copy")
    default_remove = init_mode != "existing"
    remove_files = _as_bool(payload.get("removeFiles", default_remove), default_remove)
    if init_mode == "existing" and payload.get("forceRemoveFiles") is not True:
        # 用户自行选择的已有目录默认只移除实例记录，避免误删目录内数据。
        remove_files = False
    if remove_files:
        config_dir, _ = resolve_runtime_dirs(str(item.get("userDataDir") or ""), plat)
        extra: list[str] = []
        for other in data["instances"]:
            if other.get("id") == instance_id:
                continue
            try:
                other_dir, _ = resolve_runtime_dirs(str(other.get("userDataDir") or ""), plat)
            except ValueError:
                continue
            if other_dir:
                extra.append(other_dir)
        _safe_remove_dir(config_dir, extra_protected=extra)
    if idx >= 0:
        data["instances"].pop(idx)
        _save(data, plat)
    return {"ok": True, "platform": plat, "deleted": instance_id}


def _app_executable(app_path: str) -> str:
    if os.name == "nt":
        return app_path
    if app_path.endswith(".app") and os.path.isdir(app_path):
        macos_dir = os.path.join(app_path, "Contents", "MacOS")
        try:
            names = sorted(os.listdir(macos_dir))
        except OSError:
            names = []
        for name in names:
            p = os.path.join(macos_dir, name)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return app_path


def _launch_process(app_path: str, config_dir: str, electron_dir: str,
                    extra_args: str, working_dir: str | None = None,
                    platform: str = "workbuddy") -> int:
    env = os.environ.copy()
    if platform == "workbuddy":
        env["WORKBUDDY_CONFIG_DIR"] = config_dir
        env["WORKBUDDY_USER_DATA_DIR"] = electron_dir
    elif platform == "minimaxcode":
        # 客户端以 data root 隔离登录态：--data-dir / MINIMAX_DATA_DIR 指向实例目录。
        env["MINIMAX_DATA_DIR"] = config_dir
    args = shlex.split(str(extra_args or ""))
    exe = _app_executable(app_path)
    cmd = [exe]
    if platform == "minimaxcode":
        if os.name == "nt":
            cmd.extend([f"--data-dir={config_dir}", *args])
        else:
            cmd.extend(["--data-dir", config_dir, *args])
    elif os.name == "nt":
        cmd.extend([f"--user-data-dir={electron_dir}", *args])
    else:
        cmd.extend(["--user-data-dir", electron_dir, *args])
    kwargs = {
        "env": env,
        "cwd": working_dir or None,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return int(proc.pid)


def _stop_pid(pid) -> bool:
    from . import wb_switch
    try:
        pid = int(pid)
    except Exception:
        return True
    try:
        wb_switch._terminate_pids([pid], timeout=8.0)
    except Exception:
        return not _pid_alive(pid)
    return not _pid_alive(pid)


def _bind_instance_account(platform: str, bind_id: str, config_dir: str) -> tuple[bool, bool, str]:
    """把绑定账号写入实例登录态；返回 (ok, already_current, warning)。"""
    from . import trae
    if platform == "minimaxcode":
        from . import mm_switch
        res = mm_switch.switch_account(
            bind_id, launch=False, stop_client=False, user_data_dir=config_dir)
        if not res.get("ok"):
            raise ValueError(res.get("error") or "绑定账号写入失败")
        return True, bool(res.get("already_current")), ""
    if platform in trae.PLATFORMS:
        from . import accounts as accounts_mod
        from . import trae_switch
        conn = store.connect()
        try:
            account = accounts_mod.get_account(conn, bind_id)
        finally:
            conn.close()
        if not account or str(account.get("platform") or "") != platform:
            raise ValueError("未找到该 TRAE 账号或平台不匹配")
        if trae.prepare_credentials_for_launch(account):
            conn = store.connect()
            try:
                account = accounts_mod.get_account(conn, bind_id) or account
            finally:
                conn.close()
        trae_switch.inject_account(account, config_dir, platform)
        try:
            conn = store.connect()
            try:
                store.touch_account_recency(conn, platform, bind_id, switched=True)
            finally:
                conn.close()
        except Exception:
            pass
        return True, False, ""
    if platform == "workbuddy":
        from . import wb_switch
        res = wb_switch.switch_account(
            "workbuddy", bind_id, launch=False, stop_client=False,
            config_dir=config_dir)
    else:
        from . import codebuddy_switch
        db_path = codebuddy_switch._db_path(platform, config_dir)
        default_db = codebuddy_switch._db_path(platform)
        if not os.path.isfile(db_path) and os.path.isfile(default_db):
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            shutil.copy2(default_db, db_path)
            inst_root = os.path.abspath(config_dir)
            default_root = os.path.dirname(os.path.dirname(os.path.dirname(default_db)))
            for name in ("Local State", os.path.join("User", "Local State")):
                src = os.path.join(default_root, name)
                dst = os.path.join(inst_root, name)
                if os.path.isfile(src) and not os.path.exists(dst):
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
        res = codebuddy_switch.switch_account(
            platform, bind_id, launch=False, stop_client=False,
            user_data_dir=config_dir)
    if not res.get("ok"):
        raise ValueError(res.get("error") or "绑定账号写入失败")
    return True, bool(res.get("already_current")), ""


@_synchronized
def start_instance(payload: dict, platform: str = "workbuddy") -> dict:
    plat = _platform(platform)
    payload = payload if isinstance(payload, dict) else {}
    instance_id = str(payload.get("id") or payload.get("instanceId") or "").strip()
    if not instance_id:
        raise ValueError("缺少实例 ID")
    data = _load(plat)
    ds = data["defaultSettings"]
    if instance_id == DEFAULT_INSTANCE_ID:
        item = {
            "id": DEFAULT_INSTANCE_ID,
            "userDataDir": _default_user_data_dir(plat),
            "extraArgs": ds.get("extraArgs") or "",
            "bindAccountId": ds.get("bindAccountId"),
            "workingDir": None,
            "lastPid": ds.get("lastPid"),
            "lastPidStart": ds.get("lastPidStart"),
        }
        bind_id = payload.get("accountId") or ds.get("bindAccountId")
    else:
        item = next((x for x in data["instances"] if x.get("id") == instance_id), None)
        if not item:
            raise ValueError("实例不存在")
        bind_id = payload.get("accountId") or item.get("bindAccountId")
    app_path = apps.detect_app(plat)
    if not app_path:
        raise ValueError("未检测到本机客户端")
    config_dir, electron_dir = resolve_runtime_dirs(str(item.get("userDataDir") or ""), plat)
    os.makedirs(config_dir, exist_ok=True)
    os.makedirs(electron_dir, exist_ok=True)
    old_pid = item.get("lastPid")
    was_running = _pid_running(old_pid, item.get("lastPidStart"))
    prepared = None
    if plat == "minimaxcode" and bind_id:
        from . import mm_switch
        prepared = mm_switch.prepare_client_switch(str(bind_id), user_data_dir=config_dir)
        if not prepared.get("ok"):
            raise ValueError(prepared.get("error") or "MiniMax Code 切号准备失败")
    if was_running and not _stop_pid(old_pid):
        if prepared:
            from . import mm_switch
            mm_switch.finish_client_switch(prepared)
        raise ValueError("无法停止实例旧进程，请手动退出客户端后重试")

    def _record_pid(value) -> None:
        start = proc_utils.pid_start_token(value) if value else ""
        if instance_id == DEFAULT_INSTANCE_ID:
            ds["lastPid"] = value
            ds["lastPidStart"] = start or None
        else:
            item["lastPid"] = value
            item["lastPidStart"] = start or None
            if value:
                item["lastLaunchedAt"] = int(time.time() * 1000)

    warning = ""
    try:
        if bind_id:
            if prepared:
                from . import mm_switch
                checked = mm_switch.recheck_client_switch(prepared)
                if not checked.get("ok"):
                    raise ValueError(checked.get("error") or "MiniMax Code 重启后复核登录态失败")
            _ok, _current, warning = _bind_instance_account(
                plat, str(bind_id), config_dir if plat == "workbuddy" else electron_dir)
        pid = _launch_process(app_path, config_dir, electron_dir,
                              str(item.get("extraArgs") or ""), item.get("workingDir"), plat)
    except Exception as exc:
        restored = None
        if was_running:
            try:
                restored = _launch_process(app_path, config_dir, electron_dir,
                                           str(item.get("extraArgs") or ""),
                                           item.get("workingDir"), plat)
            except Exception:
                restored = None
        if restored:
            _record_pid(restored)
            _save(data, plat)
            raise ValueError(f"{exc}（已重新拉起原实例，PID {restored}）") from exc
        if was_running:
            _record_pid(None)
            _save(data, plat)
            raise ValueError(f"{exc}（原实例已停止，且重新拉起失败）") from exc
        raise
    finally:
        if prepared:
            from . import mm_switch
            mm_switch.finish_client_switch(prepared)
    _record_pid(pid)
    _save(data, plat)
    if plat in ("trae_cn", "trae_solo_cn", "trae", "trae_solo") and bind_id:
        try:
            from . import trae
            storage_path = os.path.join(
                config_dir, "User", "globalStorage", "storage.json")
            trae.schedule_metadata_refresh(str(bind_id), storage_path)
        except Exception:
            pass
    view = (_view({}, platform=plat, is_default=True, default_settings=ds)
            if instance_id == DEFAULT_INSTANCE_ID else _view(item, platform=plat))
    return {"ok": True, "platform": plat, "instance": view, "pid": pid, "warning": warning}


@_synchronized
def stop_instance(payload: dict, platform: str = "workbuddy") -> dict:
    plat = _platform(platform)
    payload = payload if isinstance(payload, dict) else {}
    instance_id = str(payload.get("id") or payload.get("instanceId") or "").strip()
    if not instance_id:
        raise ValueError("缺少实例 ID")
    data = _load(plat)
    if instance_id == DEFAULT_INSTANCE_ID:
        pid = data["defaultSettings"].get("lastPid")
        if _pid_running(pid, data["defaultSettings"].get("lastPidStart")) and not _stop_pid(pid):
            raise ValueError("无法停止实例进程，请手动退出客户端后重试")
        data["defaultSettings"]["lastPid"] = None
        data["defaultSettings"]["lastPidStart"] = None
        _save(data, plat)
        return {"ok": True, "platform": plat,
                "instance": _view({}, platform=plat, is_default=True, default_settings=data["defaultSettings"])}
    item = next((x for x in data["instances"] if x.get("id") == instance_id), None)
    if not item:
        raise ValueError("实例不存在")
    if _pid_running(item.get("lastPid"), item.get("lastPidStart")) and not _stop_pid(item.get("lastPid")):
        raise ValueError("无法停止实例进程，请手动退出客户端后重试")
    item["lastPid"] = None
    item["lastPidStart"] = None
    _save(data, plat)
    return {"ok": True, "platform": plat, "instance": _view(item, platform=plat)}


def _focus_pid(pid) -> bool:
    """把已运行的实例进程窗口置前（macOS/Windows 系统 API，失败返回 False）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if not _pid_alive(pid):
        return False
    try:
        if os.name == "nt":
            script = (
                "$ws = New-Object -ComObject WScript.Shell; "
                f"if (-not $ws.AppActivate({pid})) {{ exit 1 }}"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.returncode == 0
        if sys.platform == "darwin":
            script = (
                "tell application \"System Events\" to tell "
                f"(first process whose unix id is {pid}) to set frontmost to true"
            )
            proc = subprocess.run(
                ["osascript", "-e", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
            )
            return proc.returncode == 0
    except Exception:
        return False
    return False


@_synchronized
def open_instance_window(payload: dict, platform: str = "workbuddy") -> dict:
    """将运行中的实例窗口置前（对齐 Cockpit ``open_instance_window``）。"""
    plat = _platform(platform)
    payload = payload if isinstance(payload, dict) else {}
    instance_id = str(payload.get("id") or payload.get("instanceId") or "").strip()
    if not instance_id:
        raise ValueError("缺少实例 ID")
    data = _load(plat)
    if instance_id == DEFAULT_INSTANCE_ID:
        ds = data["defaultSettings"]
        pid = ds.get("lastPid")
        running = _pid_running(pid, ds.get("lastPidStart"))
        label = "默认实例"
    else:
        item = next((x for x in data["instances"] if x.get("id") == instance_id), None)
        if not item:
            raise ValueError("实例不存在")
        pid = item.get("lastPid")
        running = _pid_running(pid, item.get("lastPidStart"))
        label = str(item.get("name") or "实例")
    if not running:
        raise ValueError(f"{label}未运行")
    if not _focus_pid(pid):
        raise ValueError(f"定位{label}窗口失败：请确认客户端窗口已打开")
    return {"ok": True, "platform": plat, "id": instance_id, "pid": int(pid)}


@_synchronized
def close_all_instances(payload: dict | None = None, platform: str = "workbuddy") -> dict:
    """关闭默认实例与全部自定义实例（对齐 Cockpit ``close_all_instances``）。"""
    plat = _platform(platform)
    data = _load(plat)
    ds = data["defaultSettings"]
    stopped = 0
    failed: list[str] = []

    def _stop_entry(entry: dict, label: str) -> None:
        nonlocal stopped
        pid = entry.get("lastPid")
        if not _pid_running(pid, entry.get("lastPidStart")):
            entry["lastPid"] = None
            entry["lastPidStart"] = None
            return
        if _stop_pid(pid):
            stopped += 1
            entry["lastPid"] = None
            entry["lastPidStart"] = None
        else:
            failed.append(label)

    _stop_entry(ds, "默认实例")
    for item in data["instances"]:
        _stop_entry(item, str(item.get("name") or item.get("id") or "实例"))
    _save(data, plat)
    if failed:
        raise ValueError("无法关闭实例进程：" + "、".join(failed) + "，请手动退出客户端后重试")
    return {"ok": True, "platform": plat, "stopped": stopped}

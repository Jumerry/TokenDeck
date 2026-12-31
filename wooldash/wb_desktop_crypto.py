"""WorkBuddy 桌面端 5.6+ 登录字段加密（``$wbEncrypted``）只读解密。

新版官方桌面端会把 ``auth.accessToken`` / ``auth.refreshToken`` 以及账号昵称等
字段写成 AES-256-GCM 信封。密钥由官方 Electron 可执行文件以
``ELECTRON_RUN_AS_NODE=1`` 模式读取本机 ``atRestSecretKey`` 后派生，仅在内存中
短期缓存，不落盘、不修改任何官方文件；没有找到官方客户端时安静降级为无法解密。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import threading
import time

from . import aesgcm

_KEY_TTL = 60.0
_KEY_FAIL_COOLDOWN = 5.0
_KEY_TIMEOUT = 5.0

# 与官方客户端原生绑定交互：只在匿名管道输出派生后的 32 字节密钥，不输出原始密钥。
_KEY_SCRIPT = r"""
let storage;
try {
  if (typeof process._linkedBinding !== 'function') process.exit(3);
  storage = process._linkedBinding('electron_browser_workbuddy_storage');
} catch (_) { process.exit(3); }
try {
  const c = require('crypto');
  const p = JSON.parse(storage.loggerGet());
  if (p.version !== 1 || typeof p.atRestSecretKey !== 'string') process.exit(2);
  const b = Buffer.from(p.atRestSecretKey, 'base64');
  if (b.length !== 32 || b.toString('base64') !== p.atRestSecretKey || b.every(x => x === 0)) process.exit(2);
  const key = c.createHash('sha256').update(p.atRestSecretKey, 'utf8').digest();
  process.stdout.write(key.toString('base64') + '\n', () => process.exit(0));
  key.fill(0); b.fill(0);
} catch (_) { process.exit(2); }
"""

_LOCK = threading.RLock()
_KEY_CACHE: dict[bool, dict] = {}


class _KeyMismatch(Exception):
    pass


def _mac_app_executable(app_path: str) -> str:
    exe_name = ""
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as fh:
            info = plistlib.load(fh)
        exe_name = str(info.get("CFBundleExecutable") or "").strip()
    except Exception:
        exe_name = ""
    names = []
    if exe_name:
        names.append(exe_name)
    names.extend(["Electron", "WorkBuddy", "WorkBuddy AI", "CodeBuddy",
                  os.path.splitext(os.path.basename(app_path))[0]])
    macos = os.path.join(app_path, "Contents", "MacOS")
    for name in names:
        if not name:
            continue
        path = os.path.join(macos, name)
        if os.path.isfile(path):
            return path
    return ""


def _mac_bundle_id(app_path: str) -> str:
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as fh:
            info = plistlib.load(fh)
        return str(info.get("CFBundleIdentifier") or "").strip()
    except Exception:
        return ""


def _mac_executables(international: bool) -> list[str]:
    home = os.path.expanduser("~")
    roots = ["/Applications", os.path.join(home, "Applications")]
    names = ["WorkBuddy AI.app"] if international else ["WorkBuddy.app"]
    out: list[str] = []
    for root in roots:
        for name in names:
            app = os.path.join(root, name)
            if os.path.isdir(app):
                bundle_id = _mac_bundle_id(app)
                if international and bundle_id != "com.workbuddy.workbuddy-ai":
                    continue
                if not international and bundle_id == "com.workbuddy.workbuddy-ai":
                    continue
                exe = _mac_app_executable(app)
                if exe and exe not in out:
                    out.append(exe)
    return out


def _version_key(name: str) -> tuple:
    try:
        return tuple(int(part) for part in name.split("."))
    except (TypeError, ValueError):
        return ()


def _windows_versioned_node(executable: str, app_name: str) -> str:
    """Windows WorkBuddy 5.12+ 启动器与 Electron 可执行文件拆分在 versions/ 下。"""
    parent = os.path.dirname(executable)
    versions = os.path.join(parent, "versions")
    if not os.path.isdir(versions):
        return executable
    candidates = []
    try:
        entries = os.listdir(versions)
    except OSError:
        return executable
    for entry in entries:
        full = os.path.join(versions, entry)
        key = _version_key(entry)
        if key and os.path.isdir(full):
            candidates.append((key, full))
    candidates.sort(reverse=True)
    for _key, full in candidates:
        cand = os.path.join(full, app_name)
        if os.path.isfile(cand):
            return cand
    return executable


def _windows_executables(international: bool) -> list[str]:
    if international:
        dirs = ("WorkBuddy AI", "workbuddy-ai", "WorkBuddyAI")
        launchers = ("WorkBuddyAI.exe",)
        shells = ("WorkBuddyAI-app.exe",)
        app_name = "WorkBuddyAI-app.exe"
    else:
        dirs = ("WorkBuddy",)
        launchers = ("WorkBuddy.exe",)
        shells = ("WorkBuddy-app.exe",)
        app_name = "WorkBuddy-app.exe"
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    roots = [
        os.path.join(local, "Programs"),
        os.environ.get("ProgramFiles") or r"C:\Program Files",
        os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
    ]
    found: list[str] = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirname in dirs:
            install = os.path.join(root, dirname)
            for name in (*launchers, *shells):
                path = os.path.join(install, name)
                if os.path.isfile(path) and path not in found:
                    found.append(path)
            versions = os.path.join(install, "versions")
            if not os.path.isdir(versions):
                continue
            try:
                entries = sorted(os.listdir(versions), reverse=True)
            except OSError:
                entries = []
            for entry in entries:
                for name in shells:
                    path = os.path.join(versions, entry, name)
                    if os.path.isfile(path) and path not in found:
                        found.append(path)
    out: list[str] = []
    for path in found:
        resolved = _windows_versioned_node(path, app_name)
        if resolved not in out:
            out.append(resolved)
        if path not in out:
            out.append(path)
    return out


def _node_executables(international: bool) -> list[str]:
    if sys.platform == "darwin":
        return _mac_executables(international)
    if os.name == "nt":
        return _windows_executables(international)
    return []


def _read_key_from_executable(executable: str) -> bytes | None:
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    env.pop("NODE_OPTIONS", None)
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.Popen([executable, "-e", _KEY_SCRIPT], **kwargs)
    except Exception:
        return None
    box: dict[str, bytes] = {}

    def _reader() -> None:
        try:
            data = proc.stdout.readline(65) if proc.stdout is not None else b""
            if isinstance(data, bytes):
                box["line"] = data.strip()
        except Exception:
            pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    timeout = False
    try:
        rc = proc.wait(timeout=_KEY_TIMEOUT)
    except subprocess.TimeoutExpired:
        timeout = True
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass
        rc = -1
    reader.join(timeout=1.0)
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except Exception:
        pass
    if timeout or rc != 0:
        return None
    line = box.get("line") or b""
    if len(line) != 44:
        return None
    try:
        key = base64.b64decode(line, validate=True)
        if base64.b64encode(key) != line:
            return None
    except Exception:
        return None
    if len(key) != 32 or not any(key):
        return None
    return key


def get_key(international: bool = False, force: bool = False) -> bytes | None:
    edition = bool(international)
    with _LOCK:
        now = time.time()
        state = _KEY_CACHE.get(edition) or {}
        key = state.get("key")
        if key and not force and now - float(state.get("at") or 0) < _KEY_TTL:
            return key
        if not force and state.get("fail") and now - float(state.get("fail_at") or 0) < _KEY_FAIL_COOLDOWN:
            return None
        for exe in _node_executables(edition):
            candidate = _read_key_from_executable(exe)
            if candidate:
                _KEY_CACHE[edition] = {"key": candidate, "at": now}
                return candidate
        _KEY_CACHE[edition] = {"fail": True, "fail_at": now}
        return None


_ROOT_TOKEN_FIELDS = ("accessToken", "access_token", "token", "refreshToken", "refresh_token")
_ACCOUNT_SECRET_FIELDS = ("phoneNumber", "departmentFullName", "nickname")


def _is_wrapper(obj) -> bool:
    return (isinstance(obj, dict) and len(obj) == 2 and obj.get("$wbEncrypted") == 1
            and isinstance(obj.get("envelope"), str))


def has_encrypted_marker(value) -> bool:
    """是否包含 ``$wbEncrypted`` 键（含格式异常的信封，用于写入前安全判断）。"""
    if isinstance(value, dict):
        return "$wbEncrypted" in value or any(has_encrypted_marker(v) for v in value.values())
    if isinstance(value, list):
        return any(has_encrypted_marker(v) for v in value)
    return False


def contains_encrypted_wrapper(value) -> bool:
    if _is_wrapper(value):
        return True
    if isinstance(value, dict):
        return any(contains_encrypted_wrapper(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_encrypted_wrapper(v) for v in value)
    return False


def _b64_field(env: dict, name: str) -> bytes:
    raw = env.get(name)
    if not isinstance(raw, str) or len(raw) > 16 * 1024 * 1024:
        raise ValueError("invalid envelope field")
    data = base64.b64decode(raw, validate=True)
    if base64.b64encode(data).decode("ascii") != raw:
        raise ValueError("non-canonical base64")
    return data


def _aad(key_id: str) -> bytes:
    out = b"WB-AAD\x00\x01"
    for value in (b"WBEV1", b"sym-v1"):
        out += len(value).to_bytes(4, "big") + value
    out += (1).to_bytes(4, "big")
    out += len(key_id).to_bytes(4, "big") + key_id.encode("ascii")
    out += bytes([2, 0, 0])
    return out


def _open_wrapper(wrapper: dict, key: bytes) -> str:
    try:
        env_raw = base64.b64decode(wrapper.get("envelope") or "", validate=True)
        env = json.loads(env_raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid envelope") from exc
    if not isinstance(env, dict) or env.get("suite") != 1:
        raise ValueError("unsupported suite")
    key_id = str(env.get("keyId") or "")
    expected_id = hashlib.sha256(key).hexdigest()[:16]
    if key_id != expected_id:
        raise _KeyMismatch()
    nonce = _b64_field(env, "nonce")
    tag = _b64_field(env, "authTag")
    ciphertext = _b64_field(env, "ciphertext")
    if len(nonce) != 12 or len(tag) != 16:
        raise ValueError("invalid nonce/tag")
    plain = aesgcm.decrypt(key, nonce, ciphertext + tag, _aad(key_id))
    return plain.decode("utf-8")


def _open_known_field(container, name: str, key: bytes) -> None:
    if not isinstance(container, dict) or name not in container:
        return
    field = container.get(name)
    if isinstance(field, dict) and "$wbEncrypted" in field:
        if not _is_wrapper(field):
            raise ValueError("invalid encrypted wrapper")
        container[name] = _open_wrapper(field, key)


def _decode_known_paths(value, key: bytes, international: bool):
    decoded = copy.deepcopy(value)
    if not isinstance(decoded, dict):
        raise ValueError("session must be a JSON object")
    if not international:
        for name in _ROOT_TOKEN_FIELDS:
            _open_known_field(decoded, name, key)
    auth = decoded.get("auth")
    if isinstance(auth, dict):
        for name in ("accessToken", "refreshToken"):
            _open_known_field(auth, name, key)
    account = decoded.get("account")
    if isinstance(account, dict):
        for name in _ACCOUNT_SECRET_FIELDS:
            _open_known_field(account, name, key)
    for array_name in ("accounts", "allAccounts"):
        items = decoded.get(array_name)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    for name in _ACCOUNT_SECRET_FIELDS:
                        _open_known_field(item, name, key)
    if has_encrypted_marker(decoded):
        raise ValueError("unsupported encrypted path")
    return decoded


def decode_session(value, international: bool = False):
    """按官方已知字段解密 ``$wbEncrypted``；未知加密路径直接拒绝。"""
    if not has_encrypted_marker(value):
        return value
    edition = bool(international)
    for attempt in (0, 1):
        key = get_key(edition, force=bool(attempt))
        if not key:
            return None
        try:
            return _decode_known_paths(value, key, edition)
        except _KeyMismatch:
            with _LOCK:
                _KEY_CACHE.pop(edition, None)
            if attempt:
                return None
        except Exception:
            return None
    return None


def _seal_wrapper(plaintext: str, key: bytes) -> dict:
    key_id = hashlib.sha256(key).hexdigest()[:16]
    nonce = os.urandom(12)
    sealed = aesgcm.encrypt(key, nonce, plaintext.encode("utf-8"), _aad(key_id))
    split = len(sealed) - 16
    envelope = {
        "suite": 1,
        "keyId": key_id,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "authTag": base64.b64encode(sealed[split:]).decode("ascii"),
        "ciphertext": base64.b64encode(sealed[:split]).decode("ascii"),
    }
    payload = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {"$wbEncrypted": 1, "envelope": base64.b64encode(payload).decode("ascii")}


def _seal_field(value: dict, name: str, key: bytes) -> None:
    if name not in value:
        return
    field = value.get(name)
    if isinstance(field, str):
        value[name] = _seal_wrapper(field, key)
    elif field is not None:
        raise ValueError(f"encrypted field {name} is not a string")


def _seal_account(value: dict, key: bytes) -> None:
    for name in _ACCOUNT_SECRET_FIELDS:
        _seal_field(value, name, key)


def _encode_tree(value, key: bytes):
    encoded = copy.deepcopy(value)
    if not isinstance(encoded, dict):
        raise ValueError("session must be a JSON object")
    if has_encrypted_marker(encoded):
        raise ValueError("session already contains encrypted fields")
    auth = encoded.get("auth")
    if isinstance(auth, dict):
        for name in ("accessToken", "refreshToken"):
            _seal_field(auth, name, key)
    account = encoded.get("account")
    if isinstance(account, dict):
        _seal_account(account, key)
    for name in ("accounts", "allAccounts"):
        items = encoded.get(name)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    _seal_account(item, key)
    return encoded


def encode_session(value, template=None, international: bool = False):
    """按官方桌面端格式加密会话字段。

    国内版：auth / account / accounts / allAccounts 的敏感字段加密；若模板根级
    令牌原本是加密信封，则保持根级令牌加密布局（不新增原本没有的根级令牌）。
    国际版：只加密上述嵌套字段，不处理根级令牌。
    """
    edition = bool(international)
    if has_encrypted_marker(value):
        raise ValueError("session already contains encrypted fields")
    key = get_key(edition)
    if not key:
        raise RuntimeError("无法读取 WorkBuddy 官方加密密钥，请确认已安装官方客户端")
    encoded = _encode_tree(value, key)
    if not edition and isinstance(template, dict):
        for name in _ROOT_TOKEN_FIELDS:
            if has_encrypted_marker(template.get(name)):
                _seal_field(encoded, name, key)
    return encoded


def encode_for_edition(value, international: bool = False):
    return encode_session(value, template=None, international=international)


def clear_cache() -> None:
    with _LOCK:
        _KEY_CACHE.clear()

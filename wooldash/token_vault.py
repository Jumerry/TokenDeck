"""本地账号 token 加密存储（对齐 Cockpit 账号快照的加密存储语义）。

SQLite 中不再明文保存 ``access_token`` / ``refresh_token`` / ``device_key`` 及
``auth_raw`` / ``profile_raw`` 原始会话快照：写入前用 AES-256-GCM（随机 nonce +
zlib 压缩）加密为 ``enc:v1:...``，读取时透明解密。主密钥保存在数据目录的
``.token_vault_key``（POSIX 权限 0600；Windows 尽量使用 DPAPI 保护），也可通过
环境变量 ``WOOL_VAULT_KEY``（base64 32 字节）覆盖，便于无交互测试/部署。
"""
from __future__ import annotations

import base64
import os
import sys
import zlib

from . import aesgcm

PREFIX = "enc:v1:"
_AAD = b"TokenDeck-TokenVault-v1"
_ENV_KEY = "WOOL_VAULT_KEY"
_KEY_CACHE: dict[str, bytes] = {}


class TokenVaultError(Exception):
    pass


def _warn(message: str) -> None:
    try:
        print(f"[token-vault] {message}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _key_path() -> str:
    from . import store
    return os.path.join(store.DATA_DIR, ".token_vault_key")


def _read_key_file(path: str) -> bytes:
    try:
        if os.name != "nt" and (os.stat(path).st_mode & 0o077):
            try:
                os.chmod(path, 0o600)
            except OSError:
                _warn(f"token 密钥文件权限过宽：{path}")
    except OSError:
        pass
    with open(path, "rb") as fh:
        raw = fh.read().strip()
    if raw.startswith(b"dpapi:"):
        from . import winapi
        key = winapi.dpapi_unprotect(base64.b64decode(raw[6:]))
        if not key or len(key) != 32:
            raise TokenVaultError("token 密钥 DPAPI 解密失败")
        return key
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise TokenVaultError("token 密钥文件格式无效") from exc
    if len(key) != 32:
        raise TokenVaultError("token 密钥长度无效")
    return key


def _encode_key_payload(key: bytes) -> bytes:
    payload = base64.b64encode(key)
    if os.name == "nt":
        try:
            from . import winapi
            protected = winapi.dpapi_protect(key)
            if protected:
                payload = b"dpapi:" + base64.b64encode(protected)
            else:
                _warn("Windows DPAPI 加密主密钥失败，主密钥将仅依赖文件权限保护，建议检查系统凭据环境")
        except Exception as exc:
            _warn(f"Windows DPAPI 加密主密钥异常（{exc}），主密钥将仅依赖文件权限保护")
    return payload


def _write_key_file(path: str, key: bytes) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = _encode_key_payload(key)
    tmp = f"{path}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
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


def _create_key_file(path: str, key: bytes) -> bool:
    """并发安全地创建主密钥文件；已存在时返回 False，由调用方读取现有密钥。"""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = _encode_key_payload(key)
    tmp = f"{path}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
        except OSError:
            # 部分文件系统不支持硬链接：退回原子替换，仍尽量避免写入半成品。
            if os.path.isfile(path):
                return False
            os.replace(tmp, path)
            return True
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _load_key() -> bytes:
    env = os.environ.get(_ENV_KEY)
    if env:
        try:
            key = base64.b64decode(env.strip(), validate=True)
        except Exception as exc:
            raise TokenVaultError("WOOL_VAULT_KEY 不是有效的 base64") from exc
        if len(key) != 32:
            raise TokenVaultError("WOOL_VAULT_KEY 长度必须为 32 字节")
        return key
    path = _key_path()
    cached = _KEY_CACHE.get(path)
    if cached is not None:
        return cached
    if os.path.isfile(path):
        key = _read_key_file(path)
    else:
        key = os.urandom(32)
        try:
            created = _create_key_file(path, key)
        except OSError as exc:
            raise TokenVaultError(f"写入 token 密钥文件失败：{exc}") from exc
        if not created:
            # 另一进程先创建了主密钥：必须使用已落盘的那把，否则双方会各自加密出无法互读的数据。
            key = _read_key_file(path)
    _KEY_CACHE[path] = key
    return key


def clear_cache() -> None:
    _KEY_CACHE.clear()


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_text(value) -> str:
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    if not text or is_encrypted(text):
        return text
    key = _load_key()
    nonce = os.urandom(12)
    compressed = zlib.compress(text.encode("utf-8"))
    ciphertext = aesgcm.encrypt(key, nonce, compressed, _AAD)
    return PREFIX + base64.b64encode(nonce + ciphertext).decode("ascii")


def decrypt_text(value) -> str:
    if not isinstance(value, str) or not value.startswith(PREFIX):
        if isinstance(value, str) or value is None:
            return value or ""
        return str(value)
    raw = value[len(PREFIX):]
    try:
        blob = base64.b64decode(raw, validate=True)
        if len(blob) < 12 + 16:
            raise ValueError("密文长度无效")
        plain = aesgcm.decrypt(_load_key(), blob[:12], blob[12:], _AAD)
        return zlib.decompress(plain).decode("utf-8")
    except TokenVaultError:
        raise
    except Exception as exc:
        raise TokenVaultError("token 密文解密失败：密钥不匹配或数据已损坏") from exc

"""CodeBuddy VS Code / JetBrains 扩展登录态注入（对齐 Cockpit 扩展会话契约）。

桌面端 ``state.vscdb`` 与扩展插件使用的 secret 不是同一个 key：

- 桌面端：``planning-genie.new.accessToken(cn)``（CodeBuddy Safe Storage）
- VS Code / JetBrains 扩展：``Tencent-Cloud.coding-copilot.new.accessToken``
  （VS Code 使用自身的 ``Code Safe Storage``）

扩展会话载荷以既有 secret 为底执行 merge（保留 ``craftSettings`` / auth 私有键，
``accounts[]`` 只留目标账号）；JetBrains 的 ``secret-storage.xml`` 必须保留其他
插件的全部 Entry，解析不完整时 fail-closed。
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import time

from . import aesgcm, ospaths

EXT_SECRET_EXTENSION_ID = "tencent-cloud.coding-copilot"
EXT_SECRET_KEY = "Tencent-Cloud.coding-copilot.new.accessToken"
EXT_PAYLOAD_ID = "Tencent-Cloud.coding-copilot"
EXT_SECRET_ITEM_KEY = (
    'secret://{"extensionId":"%s","key":"%s"}'
    % (EXT_SECRET_EXTENSION_ID, EXT_SECRET_KEY)
)
VSCODE_KEYCHAIN_SERVICE = "Code Safe Storage"

_VSCODE_NAMES = ("Code", "Code - Insiders")
_JETBRAINS_PREFIXES = ("IntelliJIdea", "IdeaIC", "PyCharm", "PyCharmCE")
_PLUGIN_DIR_PREFIX = "coding-copilot"
_SECRET_RELATIVE = os.path.join("options", "secret-storage.xml")

# 测试可注入空元组以隔离真实 VS Code / JetBrains 目录。
VSCODE_DATA_ROOTS_OVERRIDE: tuple[str, ...] | None = None
JETBRAINS_CONFIG_ROOT_OVERRIDE: str | None = None
JETBRAINS_PLUGIN_ROOT_OVERRIDE: str | None = None


class ExtError(Exception):
    pass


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


# ---------------- 扩展会话载荷 ----------------


def build_account_obj(account: dict) -> dict:
    profile = account.get("profile_raw")
    obj = copy.deepcopy(profile) if isinstance(profile, dict) else {}
    uid = _text(account.get("uid")) or _text(obj.get("uid")) or _text(obj.get("id"))
    nickname = (_text(account.get("nickname")) or _text(account.get("name"))
                or _text(obj.get("nickname")))
    email = (_text(account.get("email")) or _text(obj.get("email"))
             or nickname or uid)
    obj["uid"] = uid
    obj["nickname"] = nickname
    obj["email"] = email
    defaults = {
        "type": "personal",
        "accountType": "",
        "idp": "",
        "oneidAccountId": "",
        "areaInfoComplete": False,
        "isCurrentOneIdEnterprise": False,
        "isCurrentOneIdPersonal": False,
        "isFirstLogin": False,
        "isCreator": False,
        "isAdmin": False,
        "uin": "",
        "phoneNumber": "",
        "lastLogin": True,
        "pluginEnabled": True,
        "deployStatus": {"statusCode": 0, "statusMsg": "", "detailMsg": ""},
        "sso": {"domain": "", "domainModifiedTimes": 0},
    }
    for key, value in defaults.items():
        if key not in obj:
            obj[key] = copy.deepcopy(value)
    obj["lastLogin"] = True
    return obj


def build_ext_session_json(account: dict, existing: str | None = None,
                           now_ms: int | None = None) -> str:
    """构造扩展会话 JSON；以既有 secret 为底 merge，accounts[] 替换为单条。"""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    root: dict = {}
    if existing:
        try:
            parsed = json.loads(existing)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            root = parsed
    uid = _text(account.get("uid"))
    access = _text(account.get("access_token"))
    refresh = _text(account.get("refresh_token"))
    token_type = _text(account.get("token_type")) or "Bearer"
    domain = _text(account.get("domain")) or "www.codebuddy.cn"
    expires_at = _millis(account.get("expires_at"))
    expires_in = max(0, (expires_at - now_ms) // 1000) if expires_at > 0 else 0

    auth = root.get("auth")
    auth = copy.deepcopy(auth) if isinstance(auth, dict) else {}
    auth.update({
        "accessToken": access,
        "refreshToken": refresh,
        "tokenType": token_type,
        "domain": domain,
        "expiresAt": expires_at,
        "expiresIn": expires_in,
        "refreshExpiresIn": 0,
        "lastRefreshTime": now_ms,
    })
    if "refreshExpiresAt" not in auth:
        auth["refreshExpiresAt"] = 0

    current = build_account_obj(account)
    current["lastLogin"] = True
    root["id"] = EXT_PAYLOAD_ID
    root["token"] = access
    root["refreshToken"] = refresh
    root["expiresAt"] = expires_at
    root["domain"] = domain
    root["accessToken"] = f"{uid}+{access}"
    root["converted"] = True
    root["account"] = copy.deepcopy(current)
    root["auth"] = auth
    root["accounts"] = [current]
    return json.dumps(root, ensure_ascii=False, separators=(",", ":"))


def _ext_session_identity(raw: str | None) -> tuple[str, str, str]:
    if not raw:
        return "", "", ""
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return "", "", ""
    if not isinstance(obj, dict):
        return "", "", ""
    account = obj.get("account") if isinstance(obj.get("account"), dict) else {}
    auth = obj.get("auth") if isinstance(obj.get("auth"), dict) else {}
    uid = _text(account.get("uid")) or _text(obj.get("uid"))
    access = _text(auth.get("accessToken")) or _text(obj.get("token"))
    refresh = _text(auth.get("refreshToken")) or _text(obj.get("refreshToken"))
    return uid, access, refresh


# ---------------- safeStorage / SQLite ----------------


def _crypto_platform() -> str:
    from . import codebuddy_switch
    return codebuddy_switch._crypto_platform()


def _encrypt_payload(plaintext: bytes, db_path: str) -> bytes:
    from . import codebuddy_switch, local_crypto
    if _crypto_platform() == "darwin":
        password = codebuddy_switch._mac_password(VSCODE_KEYCHAIN_SERVICE)
        return local_crypto.electron_safe_storage_encrypt(plaintext, password)
    if os.name == "nt":
        key = codebuddy_switch._windows_aes_key(db_path)
        nonce = os.urandom(12)
        return b"v10" + nonce + aesgcm.encrypt(key, nonce, plaintext)
    raise ExtError("当前系统暂不支持写入 VS Code 扩展登录态")


def _decrypt_payload(blob: bytes, db_path: str) -> bytes:
    from . import codebuddy_switch, local_crypto
    if not blob or blob[:3] not in (b"v10", b"v11"):
        return blob
    if _crypto_platform() == "darwin":
        password = codebuddy_switch._mac_password(VSCODE_KEYCHAIN_SERVICE)
        return local_crypto.electron_safe_storage_decrypt(blob, [password])
    if os.name == "nt":
        key = codebuddy_switch._windows_aes_key(db_path)
        nonce, ciphertext = blob[3:15], blob[15:]
        if len(nonce) != 12:
            raise ExtError("VS Code 登录态密文长度无效")
        return aesgcm.decrypt(key, nonce, ciphertext)
    raise ExtError("当前系统暂不支持解密 VS Code 扩展登录态")


def _parse_buffer(raw) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    text = str(raw or "").strip()
    if not text:
        return b""
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and obj.get("type") == "Buffer":
            data = obj.get("data")
            if isinstance(data, list):
                try:
                    return bytes(data)
                except (TypeError, ValueError):
                    return b""
    return text.encode("utf-8")


def _encode_buffer(blob: bytes) -> str:
    return json.dumps({"type": "Buffer", "data": list(blob)}, separators=(",", ":"))


def _vscode_data_roots() -> list[str]:
    if VSCODE_DATA_ROOTS_OVERRIDE is not None:
        return [os.path.abspath(os.path.expanduser(p))
                for p in VSCODE_DATA_ROOTS_OVERRIDE]
    home = os.path.expanduser("~")
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
    elif _crypto_platform() == "darwin":
        base = os.path.join(home, "Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return [os.path.join(base, name) for name in _VSCODE_NAMES]


def _vscode_state_db(root: str) -> str:
    return os.path.join(root, "User", "globalStorage", "state.vscdb")


def _shared_storage_db(root: str) -> str | None:
    if os.name != "nt":
        return None
    home = os.path.expanduser("~")
    folder = (".vscode-shared-insiders"
              if os.path.basename(root).lower() == "code - insiders" else ".vscode-shared")
    return os.path.join(home, folder, "sharedStorage", "state.vscdb")


def resolve_vscode_data_root() -> str | None:
    roots = _vscode_data_roots()
    for root in roots:
        if os.path.isfile(_vscode_state_db(root)):
            return root
        shared = _shared_storage_db(root)
        if shared and os.path.isfile(shared):
            return root
    for root in roots:
        if os.path.isdir(root):
            return root
    return None


def _read_item_value(db_path: str, key: str) -> str | None:
    if not os.path.isfile(db_path):
        return None
    try:
        con = ospaths.sqlite_connect_ro(db_path, timeout=3)
        try:
            row = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
        finally:
            con.close()
    except Exception as exc:
        raise ExtError(f"读取 {db_path} 失败：{exc}") from exc
    if not row:
        return None
    return str(row[0] or "")


def read_vscode_secret(db_path: str) -> str | None:
    raw = _read_item_value(db_path, EXT_SECRET_ITEM_KEY)
    if not raw:
        return None
    blob = _parse_buffer(raw)
    if not blob:
        return None
    plain = _decrypt_payload(blob, db_path)
    return plain.decode("utf-8")


def _write_vscode_secret(db_path: str, payload: str) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    blob = _encrypt_payload(payload.encode("utf-8"), db_path)
    value = _encode_buffer(blob)
    try:
        con = sqlite3.connect(db_path, timeout=5)
    except sqlite3.Error as exc:
        raise ExtError(f"打开 VS Code state.vscdb 失败：{exc}") from exc
    try:
        con.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        con.execute(
            "INSERT INTO ItemTable (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (EXT_SECRET_ITEM_KEY, value),
        )
        con.commit()
    except sqlite3.Error as exc:
        con.rollback()
        raise ExtError(f"写入 VS Code state.vscdb 失败：{exc}") from exc
    finally:
        con.close()


def _snapshot_files(path: str) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for suffix in ("", "-wal", "-shm"):
        target = path + suffix
        if os.path.isfile(target):
            with open(target, "rb") as fh:
                out[suffix] = fh.read()
    return out


def _restore_files(path: str, snapshot: dict[str, bytes]) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = path + suffix
        if suffix in snapshot:
            tmp = f"{target}.tokendeck-{os.getpid()}-{time.time_ns()}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(snapshot[suffix])
            os.replace(tmp, target)
        else:
            try:
                if os.path.exists(target):
                    os.remove(target)
            except OSError:
                pass


def inject_vscode(account: dict) -> dict:
    root = resolve_vscode_data_root()
    if not root:
        return {"ok": True, "skipped": True, "path": "", "message": "未安装 VS Code"}
    db_path = _vscode_state_db(root)
    snapshot = _snapshot_files(db_path)
    try:
        existing = read_vscode_secret(db_path) if os.path.isfile(db_path) else None
        payload = build_ext_session_json(account, existing)
        _write_vscode_secret(db_path, payload)
        written = read_vscode_secret(db_path)
        uid, _, _ = _ext_session_identity(payload)
        read_uid, _, _ = _ext_session_identity(written)
        if read_uid != uid:
            raise ExtError("写入 VS Code 扩展登录态后校验失败")
        return {"ok": True, "skipped": False, "path": db_path}
    except Exception as exc:
        try:
            _restore_files(db_path, snapshot)
        except Exception:
            pass
        return {"ok": False, "skipped": False, "path": db_path, "error": str(exc)}


# ---------------- JetBrains secret-storage.xml ----------------


def _is_supported_jetbrains_dir(name: str) -> bool:
    for prefix in _JETBRAINS_PREFIXES:
        if name.startswith(prefix):
            suffix = name[len(prefix):]
            return bool(suffix) and all(ch.isdigit() or ch == "." for ch in suffix)
    return False


def _jetbrains_config_root() -> str | None:
    if JETBRAINS_CONFIG_ROOT_OVERRIDE is not None:
        return os.path.expanduser(JETBRAINS_CONFIG_ROOT_OVERRIDE)
    home = os.path.expanduser("~")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"),
                            "JetBrains")
    if _crypto_platform() == "darwin":
        return os.path.join(home, "Library", "Application Support", "JetBrains")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"),
                        "JetBrains")


def _jetbrains_plugin_root() -> str | None:
    if JETBRAINS_PLUGIN_ROOT_OVERRIDE is not None:
        return os.path.expanduser(JETBRAINS_PLUGIN_ROOT_OVERRIDE)
    if _crypto_platform() != "linux":
        return None
    home = os.path.expanduser("~")
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"),
                        "JetBrains")


def _plugin_installed(plugins_dir: str) -> bool:
    try:
        root = os.path.realpath(plugins_dir)
        if not os.path.isdir(root):
            return False
        for name in os.listdir(root):
            if not name.startswith(_PLUGIN_DIR_PREFIX):
                continue
            full = os.path.realpath(os.path.join(root, name))
            if full.startswith(root + os.sep) and os.path.isdir(full):
                return True
    except OSError:
        return False
    return False


def list_jetbrains_targets() -> list[str]:
    root = _jetbrains_config_root()
    if not root:
        return []
    try:
        root_real = os.path.realpath(root)
        if not os.path.isdir(root_real):
            return []
        entries = sorted(os.listdir(root_real))
    except OSError:
        return []
    plugin_root = _jetbrains_plugin_root()
    out: list[str] = []
    for name in entries:
        if not _is_supported_jetbrains_dir(name):
            continue
        full = os.path.realpath(os.path.join(root_real, name))
        if not full.startswith(root_real + os.sep) or not os.path.isdir(full):
            continue
        installed = _plugin_installed(os.path.join(full, "plugins"))
        if not installed and plugin_root:
            installed = _plugin_installed(os.path.join(plugin_root, name))
        if installed:
            out.append(full)
    return out


def _xml_escape_attr(value: str) -> str:
    out = []
    for ch in value:
        if ch == "&":
            out.append("&amp;")
        elif ch == "<":
            out.append("&lt;")
        elif ch == ">":
            out.append("&gt;")
        elif ch == '"':
            out.append("&quot;")
        elif ch == "'":
            out.append("&apos;")
        elif ch == "\n":
            out.append("&#10;")
        elif ch == "\r":
            out.append("&#13;")
        elif ch == "\t":
            out.append("&#9;")
        else:
            out.append(ch)
    return "".join(out)


def _xml_unescape_attr(value: str) -> str:
    if "&" not in value:
        return value
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        limit = min(i + 12, len(value))
        semi = value.find(";", i + 1, limit)
        if semi == -1:
            out.append("&")
            i += 1
            continue
        entity = value[i + 1:semi]
        decoded = None
        if entity == "amp":
            decoded = "&"
        elif entity == "lt":
            decoded = "<"
        elif entity == "gt":
            decoded = ">"
        elif entity == "quot":
            decoded = '"'
        elif entity == "apos":
            decoded = "'"
        elif entity.startswith(("#x", "#X")):
            try:
                decoded = chr(int(entity[2:], 16))
            except (ValueError, OverflowError):
                decoded = None
        elif entity.startswith("#"):
            try:
                decoded = chr(int(entity[1:], 10))
            except (ValueError, OverflowError):
                decoded = None
        if decoded is None:
            out.append("&")
            i += 1
        else:
            out.append(decoded)
            i = semi + 1
    return "".join(out)


def _entry_attr(fragment: str, attr: str) -> str | None:
    needle = f' {attr}="'
    pos = fragment.find(needle)
    if pos < 0:
        return None
    rest = fragment[pos + len(needle):]
    end = rest.find('"')
    if end < 0:
        return None
    return _xml_unescape_attr(rest[:end])


def parse_secret_entries(content: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    rest = content
    while True:
        pos = rest.find("<Entry ")
        if pos < 0:
            break
        rest = rest[pos:]
        end = rest.find("/>")
        if end < 0:
            break
        fragment = rest[:end + 2]
        key = _entry_attr(fragment, "key")
        value = _entry_attr(fragment, "value")
        if key is not None and value is not None:
            entries.append((key, value))
        rest = rest[end + 2:]
    return entries


def serialize_secret_entries(entries: list[tuple[str, str]]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<application>",
        '  <component name="SecretStorage">',
        "    <Scores>",
    ]
    for key, value in entries:
        lines.append(
            f'      <Entry key="{_xml_escape_attr(key)}" value="{_xml_escape_attr(value)}" />'
        )
    lines.extend([
        "    </Scores>",
        "  </component>",
        "</application>",
        "",
    ])
    return "\n".join(lines)


def _jetbrains_secret_path(config_dir: str) -> str:
    return os.path.join(config_dir, _SECRET_RELATIVE)


def read_jetbrains_secret(config_dir: str) -> str | None:
    path = _jetbrains_secret_path(config_dir)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        content = fh.read()
    for key, value in parse_secret_entries(content):
        if key == EXT_SECRET_KEY:
            return value
    return None


def _atomic_private_write(path: str, text: str) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tokendeck-{os.getpid()}-{time.time_ns()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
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


def write_jetbrains_secret(config_dir: str, value: str) -> str:
    path = _jetbrains_secret_path(config_dir)
    config_real = os.path.realpath(config_dir)
    parent = os.path.dirname(path)
    if os.path.exists(parent):
        parent_real = os.path.realpath(parent)
        if not parent_real.startswith(config_real + os.sep):
            raise ExtError("secret 目录不在配置目录内，已拒绝写入")
    entries: list[tuple[str, str]] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read()
        entries = parse_secret_entries(content)
        declared = content.count("<Entry ")
        if len(entries) != declared:
            raise ExtError(
                f"{path} 有 {declared} 条 Entry 但只解析出 {len(entries)} 条，已拒绝写入"
            )
    replaced = False
    for idx, (key, _old) in enumerate(entries):
        if key == EXT_SECRET_KEY:
            entries[idx] = (key, value)
            replaced = True
            break
    if not replaced:
        entries.append((EXT_SECRET_KEY, value))
    _atomic_private_write(path, serialize_secret_entries(entries))
    return path


def inject_jetbrains(account: dict) -> dict:
    targets = list_jetbrains_targets()
    if not targets:
        return {"ok": True, "skipped": True, "written": [], "errors": []}
    written: list[str] = []
    errors: list[dict] = []
    for config_dir in targets:
        path = _jetbrains_secret_path(config_dir)
        try:
            original = None
            if os.path.isfile(path):
                with open(path, "rb") as fh:
                    original = fh.read()
            existing = read_jetbrains_secret(config_dir)
            payload = build_ext_session_json(account, existing)
            write_jetbrains_secret(config_dir, payload)
            if read_jetbrains_secret(config_dir) != payload:
                raise ExtError("写入 JetBrains SecretStorage 后校验失败")
            written.append(path)
        except Exception as exc:
            if original is not None:
                try:
                    with open(path, "wb") as fh:
                        fh.write(original)
                except OSError:
                    pass
            errors.append({"path": path, "error": str(exc)})
    return {"ok": not errors, "skipped": False, "written": written, "errors": errors}


def inject_account(account: dict, *, vscode: bool = True, jetbrains: bool = True) -> dict:
    """把目标账号写入已安装的 VS Code / JetBrains CodeBuddy 扩展。"""
    results: dict = {"ok": True, "written": [], "errors": [], "skipped": []}
    if vscode:
        res = inject_vscode(account)
        if res.get("skipped"):
            results["skipped"].append("vscode")
        elif res.get("ok"):
            results["written"].append(res.get("path") or "vscode")
        else:
            results["errors"].append({"target": "vscode", "path": res.get("path"),
                                      "error": res.get("error") or "写入失败"})
    if jetbrains:
        res = inject_jetbrains(account)
        if res.get("skipped"):
            results["skipped"].append("jetbrains")
        else:
            results["written"].extend(res.get("written") or [])
            for item in res.get("errors") or []:
                results["errors"].append({"target": "jetbrains", **item})
    results["ok"] = not results["errors"]
    return results


def sync_refreshed(after: dict, before: dict | None = None) -> dict:
    """刷新出新令牌后，若扩展仍持有旧令牌且属于同账号，才回写扩展登录态。"""
    uid = _text((after or {}).get("uid"))
    new_access = _text((after or {}).get("access_token"))
    if not uid or not new_access:
        return {"ok": True, "written": [], "errors": []}
    old_uid = _text((before or {}).get("uid")) or uid
    old_access = _text((before or {}).get("access_token"))
    old_refresh = _text((before or {}).get("refresh_token"))
    if not old_access and not old_refresh:
        return {"ok": True, "written": [], "errors": []}
    results: dict = {"ok": True, "written": [], "errors": []}

    def _should_replace(raw: str | None) -> bool:
        cur_uid, cur_access, cur_refresh = _ext_session_identity(raw)
        if cur_uid != old_uid:
            return False
        matched = False
        if old_access:
            if not cur_access or cur_access != old_access:
                return False
            matched = True
        if old_refresh:
            if not cur_refresh or cur_refresh != old_refresh:
                return False
            matched = True
        return matched

    root = resolve_vscode_data_root()
    if root:
        db_path = _vscode_state_db(root)
        if os.path.isfile(db_path):
            try:
                existing = read_vscode_secret(db_path)
                if _should_replace(existing):
                    snapshot = _snapshot_files(db_path)
                    payload = build_ext_session_json(after, existing)
                    try:
                        _write_vscode_secret(db_path, payload)
                        written = read_vscode_secret(db_path)
                        if _ext_session_identity(written)[0] != uid:
                            raise ExtError("回写 VS Code 扩展登录态后校验失败")
                        results["written"].append(db_path)
                    except Exception:
                        _restore_files(db_path, snapshot)
                        raise
            except Exception as exc:
                results["errors"].append({"target": "vscode", "path": db_path, "error": str(exc)})
    for config_dir in list_jetbrains_targets():
        path = _jetbrains_secret_path(config_dir)
        try:
            existing = read_jetbrains_secret(config_dir)
            if not _should_replace(existing):
                continue
            original = None
            if os.path.isfile(path):
                with open(path, "rb") as fh:
                    original = fh.read()
            payload = build_ext_session_json(after, existing)
            try:
                write_jetbrains_secret(config_dir, payload)
                if read_jetbrains_secret(config_dir) != payload:
                    raise ExtError("回写 JetBrains SecretStorage 后校验失败")
                results["written"].append(path)
            except Exception:
                if original is not None:
                    with open(path, "wb") as fh:
                        fh.write(original)
                raise
        except Exception as exc:
            results["errors"].append({"target": "jetbrains", "path": path, "error": str(exc)})
    results["ok"] = not results["errors"]
    return results


def clear_cache() -> None:
    # 预留：扩展模块当前不缓存 safeStorage 口令（由 codebuddy_switch 统一缓存）。
    return None

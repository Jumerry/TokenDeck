"""本机 WorkBuddy / WorkBuddy Code（原 CodeBuddy）会话管理（只读浏览 + 工作区目录重绑）。

数据来源（均为本机客户端自己的本地数据，不联网）：
- WorkBuddy 国内版：~/.workbuddy/workbuddy.db（sessions / workspaces / spaces / session_usage）
  消息文件 ~/.workbuddy/projects/<cwd-slug>/<session-id>.jsonl
- WorkBuddy Code 国内版：~/.codebuddy/codebuddy.db（conversations，新版客户端沿用该数据目录）
  消息文件 ~/.codebuddy/projects/<cwd-slug>/<session-id>.jsonl
- WorkBuddy Code 国际版：~/Library/Application Support/CodeBuddy/codebuddy-sessions.vscdb（旧版会话索引）

重绑工作区目录会修改客户端本地数据库与消息文件，操作前自动备份数据库；
建议先退出对应客户端再执行。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .backup_retention import backup_base_dir, prune_session_backups

_SQLITE_MAGIC = b"SQLite format 3\x00"

LABELS = {
    "workbuddy": "WorkBuddy 国内版",
    "workbuddy_ai": "WorkBuddy 国际版",
    "codebuddy_cn": "WorkBuddy Code 国内版",
    "codebuddy": "WorkBuddy Code 国际版",
}
ORDER = ["workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy"]

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _home() -> str:
    return os.path.expanduser("~")


def _codebuddy_config_dir(h: str) -> str:
    return os.path.expanduser(os.environ.get("CODEBUDDY_CONFIG_DIR") or os.path.join(h, ".codebuddy"))


def _plat_cfg(plat: str, config_dir: str | None = None) -> dict:
    """按平台返回本机路径配置（每次按当前 HOME / CODEBUDDY_CONFIG_DIR 计算，便于测试隔离）。"""
    from . import ospaths
    h = _home()
    support = ospaths.app_support_base(h)
    if plat == "workbuddy":
        cfg_root = os.path.expanduser(config_dir) if config_dir else os.path.join(h, ".workbuddy")
        return {
            "kind": "sqlite",
            "db": os.path.join(cfg_root, "workbuddy.db"),
            "table": "sessions",
            "root": os.path.join(cfg_root, "projects"),
            "vscdb": (os.path.join(cfg_root, "codebuddy-sessions.vscdb")
                      if config_dir else os.path.join(support, "WorkBuddy", "codebuddy-sessions.vscdb")),
            "uid_dirs": cfg_root,
        }
    if plat == "workbuddy_ai":
        cfg_root = os.path.expanduser(config_dir) if config_dir else os.path.join(h, ".workbuddy-ai")
        return {
            "kind": "sqlite",
            "db": os.path.join(cfg_root, "workbuddy.db"),
            "table": "sessions",
            "root": os.path.join(cfg_root, "projects"),
            "vscdb": (os.path.join(cfg_root, "codebuddy-sessions.vscdb")
                      if config_dir else os.path.join(support, "WorkBuddy AI", "codebuddy-sessions.vscdb")),
            "uid_dirs": cfg_root,
        }
    cb_dir = _codebuddy_config_dir(h)
    catalog_db = os.path.join(cb_dir, "codebuddy.db")
    if plat == "codebuddy_cn":
        if config_dir:
            root = os.path.abspath(os.path.expanduser(config_dir))
            return {
                "kind": "sqlite", "db": "", "table": "conversations",
                "root": os.path.join(root, "projects"),
                "vscdb": os.path.join(root, "codebuddy-sessions.vscdb"),
                "history": os.path.join(root, "history.jsonl"), "uid_dirs": None,
            }
        return {
            "kind": "sqlite",
            "db": catalog_db,
            "table": "conversations",
            "root": os.path.join(cb_dir, "projects"),
            "vscdb": os.path.join(support, "CodeBuddy CN", "codebuddy-sessions.vscdb"),
            "history": os.path.join(cb_dir, "history.jsonl"),
            "uid_dirs": None,
        }
    if config_dir:
        root = os.path.abspath(os.path.expanduser(config_dir))
        return {
            "kind": "sqlite", "db": "", "table": "conversations",
            "root": os.path.join(root, "projects"),
            "vscdb": os.path.join(root, "codebuddy-sessions.vscdb"),
            "history": os.path.join(root, "history.jsonl"), "uid_dirs": None,
        }
    return {
        "kind": "sqlite",
        "db": catalog_db,
        "table": "conversations",
        "root": os.path.join(cb_dir, "projects"),
        "vscdb": os.path.join(support, "CodeBuddy", "codebuddy-sessions.vscdb"),
        "history": os.path.join(cb_dir, "history.jsonl"),
        "uid_dirs": None,
    }


def _workspace_base(cwd: str) -> str:
    """与客户端/参考实现一致的路径 slug 基础形式：按 / \\ : - 分段后重新用 - 连接。"""
    parts = [p for p in re.split(r"[/\\:\-]", str(cwd or "")) if p]
    return "-".join(parts)


def _prefix_at_byte_limit(value: str, limit: int) -> str:
    raw = value.encode("utf-8")
    limit = min(limit, len(raw))
    while limit > 0:
        try:
            raw[:limit].decode("utf-8")
            return raw[:limit].decode("utf-8")
        except UnicodeDecodeError:
            limit -= 1
    return ""


def _cwd_slug(cwd: str) -> str:
    """客户端 projects 下的目录名：标准路径直接替换分隔符；超过 255 字节时截断并追加 hash 后缀。"""
    base = _workspace_base(str(cwd or "").rstrip("/\\"))
    raw = base.encode("utf-8")
    if len(raw) <= 255:
        return base
    h = 5381
    for b in raw:
        h = ((h * 33) ^ b) & 0xFFFFFFFF
    digits = []
    while True:
        digits.append("0123456789abcdefghijklmnopqrstuvwxyz"[h % 36])
        h //= 36
        if h == 0:
            break
    return f"{_prefix_at_byte_limit(base, 180)}-{''.join(reversed(digits))}"


def _file_uri(path: str) -> str:
    p = str(path or "")
    try:
        abs_p = p if os.path.isabs(p) else os.path.abspath(p)
        return Path(abs_p).as_uri()
    except Exception:
        try:
            return Path(os.path.abspath(p)).resolve().as_uri()
        except Exception:
            return "file://" + quote(os.path.abspath(p))


def _unique_tmp(path: str, tag: str = "tmp") -> str:
    d = os.path.dirname(path) or "."
    return os.path.join(
        d,
        f".{os.path.basename(path)}.{tag}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp",
    )


def _reject_symlink(path: str, label: str = "路径") -> None:
    if path and os.path.islink(path):
        raise RuntimeError(f"{label}不能是符号链接：{path}")


def _is_sqlite_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) == _SQLITE_MAGIC
    except OSError:
        return False


def _sqlite_uri(path: str, mode: str = "ro") -> str:
    return Path(os.path.abspath(path)).as_uri() + f"?mode={mode}"


def _sqlite_online_backup(src: str, dst: str) -> None:
    """使用 SQLite 在线 Backup API 生成 WAL 一致的单文件快照，并校验完整性。"""
    src_con = None
    dst_con = None
    try:
        src_con = sqlite3.connect(_sqlite_uri(src, "ro"), uri=True, timeout=8)
        dst_con = sqlite3.connect(dst)
        src_con.backup(dst_con)
        mode = dst_con.execute("PRAGMA journal_mode = DELETE").fetchone()
        if not mode or str(mode[0]).lower() != "delete":
            raise RuntimeError(f"无法生成单文件备份快照：journal_mode={mode}")
        check = dst_con.execute("PRAGMA quick_check(1)").fetchone()
        if not check or str(check[0]).lower() != "ok":
            raise RuntimeError(f"备份快照完整性校验失败：{check}")
        dst_con.commit()
    finally:
        if dst_con is not None:
            try:
                dst_con.close()
            except Exception:
                pass
        if src_con is not None:
            try:
                src_con.close()
            except Exception:
                pass


def _configured_app_path(plat: str) -> str:
    try:
        from . import store
        conn = store.connect()
        try:
            raw = store.meta_get(conn, "app_paths")
        finally:
            conn.close()
        data = json.loads(raw or "{}")
        p = data.get(plat) if isinstance(data, dict) else ""
        if isinstance(p, str) and p.strip():
            return os.path.expanduser(p.strip())
    except Exception:
        pass
    return ""


def _client_process_markers(plat: str) -> tuple[str, ...]:
    names: set[str] = {
        "workbuddy": ("workbuddy",),
        "workbuddy_ai": ("workbuddy ai", "workbuddy"),
        "codebuddy_cn": ("workbuddy code cn", "workbuddy code", "codebuddy cn", "codebuddy"),
        "codebuddy": ("codebuddy", "workbuddy code"),
    }.get(plat, ())
    try:
        from . import apps
        for name in apps.PLATFORM_APPS.get(plat, ([], ""))[0]:
            base = name[:-4] if name.lower().endswith(".app") else name
            names.add(base.lower())
    except Exception:
        pass
    custom = _configured_app_path(plat)
    if os.name == "nt":
        markers = {f"{n}.exe" for n in names if n}
        if custom:
            base = os.path.basename(custom).lower()
            markers.add(base if base.endswith(".exe") else f"{base}.exe")
            markers.add(os.path.normcase(custom).lower())
        return tuple(sorted(markers))
    markers = {f"/applications/{n}.app/" for n in names if n}
    markers.update({
        "codebuddy_cn": {"/application support/codebuddy cn"},
        "codebuddy": {"/application support/codebuddy/"},
    }.get(plat, set()))
    if custom:
        variants = {custom.lower().rstrip("/\\") + "/"}
        try:
            variants.add(os.path.realpath(custom).lower().rstrip("/\\") + "/")
        except Exception:
            pass
        markers.update(v for v in variants if v not in ("/", ""))
    return tuple(sorted(markers))


def _process_command_lines() -> str:
    """返回当前进程命令行文本（macOS/Linux 用 ps，Windows 用 PowerShell / tasklist）。"""
    if os.name == "nt":
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        commands = (
            ["tasklist", "/FO", "CSV", "/NH"],
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process | Select-Object -ExpandProperty CommandLine"],
            ["wmic", "process", "get", "CommandLine"],
        )
        for cmd in commands:
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=10, creationflags=no_window)
                out = (r.stdout or "").strip()
                if out:
                    return out.lower()
            except Exception:
                continue
        return ""
    try:
        r = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=3)
        return (r.stdout or "").lower()
    except Exception:
        return ""


def _client_running(plat: str) -> bool:
    if os.environ.get("WOOL_ALLOW_REBIND_WHILE_RUNNING") == "1":
        return False
    low = _process_command_lines()
    if not low:
        return False
    return any(m in low for m in _client_process_markers(plat))


def _ensure_client_idle(plat: str) -> None:
    if _client_running(plat):
        raise RuntimeError(f"检测到「{LABELS.get(plat, plat)}」客户端正在运行，请先退出客户端后再重试")


class _FileRollback:
    """重绑期间的文件移动/改写事务：失败时把移动过的文件与改写过的 JSONL 一并回滚。"""

    def __init__(self) -> None:
        self._moves: list[tuple[str, str]] = []
        self._restores: list[tuple[str, str]] = []
        self._created_dirs: list[str] = []

    def makedirs(self, path: str) -> None:
        if not path or os.path.isdir(path):
            return
        parent = os.path.dirname(path)
        if parent and parent != path:
            self.makedirs(parent)
        if not os.path.exists(path):
            os.makedirs(path, exist_ok=True)
            self._created_dirs.append(path)

    def move(self, src: str, dst: str) -> None:
        _reject_symlink(src, "待移动文件")
        _reject_symlink(dst, "目标文件")
        if os.path.lexists(dst):
            raise RuntimeError(f"目标位置已存在同名文件或目录：{dst}")
        self.makedirs(os.path.dirname(dst))
        shutil.move(src, dst)
        self._moves.append((src, dst))

    def backup_before_write(self, path: str) -> str:
        _reject_symlink(path, "配置文件")
        tmp = _unique_tmp(path, "rbkp")
        shutil.copy2(path, tmp)
        self._restores.append((path, tmp))
        return tmp

    def commit(self) -> None:
        for _path, tmp in self._restores:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        self._restores.clear()
        self._moves.clear()
        self._created_dirs.clear()

    def rollback(self) -> None:
        for path, tmp in reversed(self._restores):
            try:
                if os.path.exists(tmp):
                    os.replace(tmp, path)
            except OSError:
                pass
        self._restores.clear()
        for src, dst in reversed(self._moves):
            try:
                if os.path.lexists(dst):
                    self.makedirs(os.path.dirname(src))
                    shutil.move(dst, src)
            except Exception:
                pass
        self._moves.clear()
        for d in reversed(self._created_dirs):
            try:
                os.rmdir(d)
            except OSError:
                pass
        self._created_dirs.clear()


def _ms_to_iso(ms) -> str:
    try:
        v = int(ms or 0)
        if v <= 0:
            return ""
        if v > 10_000_000_000:
            v //= 1000
        return datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _norm_status(raw: str) -> tuple[str, str]:
    """把客户端写入数据库的原始状态映射为界面状态。
    注意：Pending 表示会话已创建但尚未开始执行，不等同于 InProgress / active，
    因此单独归为「待处理」，避免把空白会话误显示成「进行中」。
    """
    s = str(raw or "").strip().lower()
    if s in ("active", "working", "in_progress", "inprogress", "running", "streaming"):
        return "active", "进行中"
    if s in ("pending", "queued", "waiting"):
        return "pending", "待处理"
    if s in ("completed", "complete", "done", "finished", "success"):
        return "completed", "已完成"
    if s in ("terminated", "cancelled", "canceled", "aborted", "failed", "error"):
        return "terminated", "已终止"
    return s or "unknown", raw or "未知"


_ACCT_CACHE: dict[str, tuple[float, dict]] = {}
_ACCT_TTL = 45.0


def _account_map(plat: str, force: bool = False) -> dict:
    """uid -> {id, name, alias, tag}，用于把会话里的 userId 显示成账号名称。"""
    hit = _ACCT_CACHE.get(plat)
    if hit and not force and time.time() - hit[0] < _ACCT_TTL:
        return hit[1]
    out: dict[str, dict] = {}
    try:
        from . import store, wb
        conn = store.connect()
        try:
            meta = store.account_meta(conn)
        finally:
            conn.close()
        accs = []
        try:
            accs = wb.read_accounts(plat, force=False)
        except Exception:
            accs = []
        for a in accs:
            uid = str(a.get("uid") or "")
            if not uid:
                continue
            m = meta.get(f"{plat}::{a.get('id')}") or {}
            out[uid] = {
                "id": a.get("id") or "",
                "name": a.get("name") or "",
                "alias": m.get("alias") or "",
                "tag": m.get("tag") or "",
            }
    except Exception:
        pass
    _ACCT_CACHE[plat] = (time.time(), out)
    return out


def _session_name_matches(name: str, sids: set[str]) -> bool:
    if name in sids:
        return True
    if "." not in name:
        return False
    return name.split(".", 1)[0] in sids


def _session_files(root: str) -> dict:
    """conversationId -> (jsonl_path, size, has_dir)。"""
    out: dict[str, dict] = {}
    if not root or os.path.islink(root) or not os.path.isdir(root):
        return out
    try:
        slugs = os.listdir(root)
    except OSError:
        return out
    for slug in slugs:
        d = os.path.join(root, slug)
        if os.path.islink(d) or not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            p = os.path.join(d, n)
            if os.path.islink(p):
                continue
            if n.endswith(".jsonl") and os.path.isfile(p):
                cid = n[:-6]
                if n.endswith(".file-rollback.ndjson"):
                    continue
                try:
                    sz = os.path.getsize(p)
                except OSError:
                    sz = 0
                rec = out.setdefault(cid, {"file": p, "size": sz, "has_dir": False})
                if not rec.get("file") or sz > rec.get("size", 0):
                    rec.update({"file": p, "size": sz})
            elif os.path.isdir(p) and not n.endswith(".file-rollback.ndjson"):
                # 子会话 / 工具结果目录：<id>/...，只有存在主文件时才作为附属目录
                rec = out.setdefault(n, {"file": "", "size": 0, "has_dir": True})
                rec["has_dir"] = True
    return out


def _codebuddy_keep_filter(plat: str):
    """计算共享 CodeBuddy Catalog 的 UID 归属过滤；异常时安全降级为只匹配当前 UID/不展示。"""
    try:
        from . import wb
        from .wb_session_sync import codebuddy_catalog_owner
        cn_uids = {str(a.get("uid") or "") for a in wb.read_accounts("codebuddy_cn") if a.get("uid")}
        intl_uids = {str(a.get("uid") or "") for a in wb.read_accounts("codebuddy") if a.get("uid")}
        cur_cn = current_account_uid("codebuddy_cn")
        cur_intl = current_account_uid("codebuddy")
        if cur_cn:
            cn_uids.add(cur_cn)
        if cur_intl:
            intl_uids.add(cur_intl)
        intl_only = intl_uids - cn_uids
        cn_only = cn_uids - intl_uids
        owner = codebuddy_catalog_owner()
        if plat == "codebuddy_cn":
            if owner == "codebuddy":
                # 共享目录归属国际版时，国内版只展示仅属于国内版的 UID，避免共享 UID 两边重复出现
                return lambda uid, _own=cn_only: uid in _own
            return lambda uid, _intl=intl_only: uid not in _intl
        if owner == "codebuddy":
            return lambda uid, _only=intl_only, _cur=cur_intl: uid in _only or (bool(_cur) and uid == _cur)
        return lambda uid, _only=intl_only: uid in _only
    except Exception:
        pass
    try:
        from .wb_session_sync import current_account_uid as _cur_uid
        cur = _cur_uid(plat)
        if cur:
            return lambda uid, _cur=cur: uid == _cur
    except Exception:
        pass
    return lambda uid: False


def _row_select(cols: set[str], wanted: list[str]) -> str:
    return ", ".join((f'"{c}"' if c in cols else f'NULL AS "{c}"') for c in wanted)


def _read_sqlite_sessions_once(plat: str, cfg: dict) -> list[dict] | None:
    db = cfg.get("db")
    if not db or os.path.islink(db) or not os.path.isfile(db):
        return []
    rows: list[dict] = []
    usage: dict = {}
    con = None
    try:
        con = sqlite3.connect(_sqlite_uri(db), uri=True, timeout=8)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout = 8000")
        if plat in ("workbuddy", "workbuddy_ai"):
            tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "sessions" in tabs:
                cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
                if "id" in cols:
                    wanted = [
                        "id", "cwd", "user_id", "title", "custom_title", "status",
                        "created_at", "updated_at", "deleted_at", "is_playground",
                        "last_activity_at", "model", "transport",
                    ]
                    q = f"SELECT {_row_select(cols, wanted)} FROM sessions"
                    for r in con.execute(q):
                        d = dict(r)
                        # WorkBuddy 用 NULL 表示活跃本地会话、-1 表示活跃云会话，只有正数时间戳才是已删除
                        dv = d.get("deleted_at")
                        if dv is not None and dv > 0:
                            continue
                        rows.append({
                            "id": str(d.get("id") or ""),
                            "title": str(d.get("custom_title") or d.get("title") or "").strip(),
                            "cwd": str(d.get("cwd") or ""),
                            "user_id": str(d.get("user_id") or ""),
                            "status_raw": d.get("status"),
                            "created_ms": d.get("created_at") or 0,
                            "updated_ms": d.get("last_activity_at") or d.get("updated_at") or d.get("created_at") or 0,
                            "model": d.get("model") or "",
                            "is_playground": bool(d.get("is_playground")),
                            "transport": str(d.get("transport") or ""),
                            "legacy": False,
                        })
            if "session_usage" in tabs:
                try:
                    for r in con.execute("SELECT session_id, used, size, credit_json FROM session_usage"):
                        credit = 0.0
                        try:
                            cj = json.loads(r[3] or "{}")
                            if isinstance(cj, dict):
                                credit = sum(float(v) for v in cj.values() if isinstance(v, (int, float)))
                        except Exception:
                            pass
                        usage[str(r[0])] = {"context_used": r[1], "context_size": r[2], "credit_used": round(credit, 2)}
                except Exception:
                    pass
        else:
            tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "conversations" in tabs:
                cols = {r[1] for r in con.execute("PRAGMA table_info(conversations)")}
                if "id" in cols:
                    wanted = [
                        "id", "user_id", "workspace", "display_cwd", "title", "custom_title",
                        "status", "created_at", "last_message_at", "deleted_at", "model",
                    ]
                    q = f"SELECT {_row_select(cols, wanted)} FROM conversations"
                    keep_uid = _codebuddy_keep_filter(plat)
                    for r in con.execute(q):
                        d = dict(r)
                        # 与 WorkBuddy 系客户端一致：NULL / 非正数视为活跃，正数时间戳才视为已删除
                        dv = d.get("deleted_at")
                        if dv is not None and dv > 0:
                            continue
                        uid = str(d.get("user_id") or "")
                        if not keep_uid(uid):
                            continue
                        rows.append({
                            "id": str(d.get("id") or ""),
                            "title": str(d.get("custom_title") or d.get("title") or "").strip(),
                            "cwd": str(d.get("display_cwd") or d.get("workspace") or ""),
                            "user_id": str(d.get("user_id") or ""),
                            "status_raw": d.get("status"),
                            "created_ms": d.get("created_at") or 0,
                            "updated_ms": d.get("last_message_at") or d.get("created_at") or 0,
                            "model": d.get("model") or "",
                            "is_playground": False,
                            "legacy": False,
                        })
    except Exception:
        # 客户端可能短暂持有写锁；返回 None 让外层重试，避免把“读取失败”误报成“没有会话”。
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    for r in rows:
        u = usage.get(r["id"])
        if u:
            r.update(u)
    return rows


def _read_sqlite_sessions(plat: str, cfg: dict) -> list[dict]:
    """读取会话索引；共享 Catalog 被客户端短暂锁定/写入时自动重试，避免列表瞬间清空。"""
    for idx in range(3):
        rows = _read_sqlite_sessions_once(plat, cfg)
        if rows is not None:
            return rows
        time.sleep(0.2 * (idx + 1))
    return []


def _read_vscdb_sessions(cfg: dict) -> list[dict]:
    db = cfg.get("vscdb")
    if not db or os.path.islink(db) or not os.path.isfile(db):
        return []
    out: list[dict] = []
    con = None
    try:
        con = sqlite3.connect(_sqlite_uri(db), uri=True, timeout=3)
        rows = con.execute("SELECT key, value FROM ItemTable WHERE key LIKE 'session:%'").fetchall()
    except Exception:
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    for _k, v in rows:
        try:
            d = json.loads(v)
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("deletedAt"):
            continue
        cid = str(d.get("conversationId") or "")
        if not cid:
            continue
        out.append({
            "id": cid,
            "title": str(d.get("title") or "").strip(),
            "cwd": str(d.get("cwd") or ""),
            "user_id": str(d.get("userId") or ""),
            "status_raw": d.get("status"),
            "created_ms": d.get("createdAt") or 0,
            "updated_ms": d.get("updatedAt") or d.get("createdAt") or 0,
            "model": "",
            "is_playground": bool(d.get("isPlayground")),
            "legacy": True,
        })
    return out


# ================= WorkBuddy 会话同步（切换账号时保持会话可见） =================
# 实现见 wooldash/wb_session_sync.py：对齐 Cockpit Tools 的 WorkBuddy
# 正文/数据库/旧版 vscdb/置顶项同步，默认开启，关闭后不自动同步。
from .wb_session_sync import (
    SYNC_META_KEY,
    SYNC_PLATFORMS,
    _SYNC_LOCK as _SESSION_SYNC_LOCK,
    current_account_uid,
    current_workbuddy_uid,
    sync_workbuddy_sessions,
    sync_all_sessions,
    maybe_sync_workbuddy_sessions,
    get_sync_config,
    set_sync_config,
    start_sync_watcher,
)

# 兼容旧调用方：这些符号从 sessions 模块继续导出（实际实现在 wb_session_sync）
__all__ = [
    "SYNC_META_KEY",
    "SYNC_PLATFORMS",
    "current_account_uid",
    "current_workbuddy_uid",
    "sync_workbuddy_sessions",
    "sync_all_sessions",
    "maybe_sync_workbuddy_sessions",
    "get_sync_config",
    "set_sync_config",
    "start_sync_watcher",
    "prune_session_backups",
]


def _is_blank_session(r: dict, f: dict) -> bool:
    """判断是否为“只打开过但没有任何聊天内容”的空白占位会话。

    典型来源：客户端新建/预热会话后只写了一条 Pending/active 的数据库记录，
    标题为空，消息文件不存在或为 0 字节，也没有用量记录。
    有标题（含导入历史会话）、有非空消息文件、有附件目录或有用量的会话都不会被判为空白，
    云端会话与旧版 vscdb 索引会话也不参与空白清理。
    """
    if r.get("legacy"):
        return False
    if str(r.get("transport") or "").strip().lower() == "cloud":
        return False
    if str(r.get("title") or "").strip():
        return False
    if f.get("file") and (f.get("size") or 0) > 0:
        return False
    if f.get("has_dir"):
        return False
    for k in ("context_used", "credit_used"):
        try:
            if float(r.get(k) or 0) > 0:
                return False
        except (TypeError, ValueError):
            pass
    return True


_WB_AUTO_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$")
_CB_AUTO_DIR_RE = re.compile(r"^\d{14}-[A-Za-z0-9]{4,}$")


def _is_auto_blank_workspace_dir(cwd: str, plat: str) -> bool:
    """是否为客户端为空白会话自动创建的会话目录（仅这类目录才允许清理）。

    例：~/WorkBuddy/2026-12-04-14-59-07、~/CodeBuddy/20261221140405-iy5p74sz。
    真实项目目录（如 ~/Documents/...）永远不在此列。
    """
    if not cwd:
        return False
    try:
        real = os.path.realpath(os.path.expanduser(cwd))
        parent, name = os.path.split(real)
        h = os.path.realpath(_home())
    except Exception:
        return False
    if plat in ("workbuddy", "workbuddy_ai"):
        roots = [os.path.join(h, "WorkBuddy"), os.path.join(h, "WorkBuddy AI")]
        return any(parent == r and _WB_AUTO_DIR_RE.match(name or "") for r in roots)
    if plat in ("codebuddy_cn", "codebuddy"):
        roots = [os.path.join(h, "CodeBuddy"), os.path.join(h, "CodeBuddy CN")]
        return any(parent == r and _CB_AUTO_DIR_RE.match(name or "") for r in roots)
    return False


def _removable_empty_dir(path: str) -> bool:
    """目录存在、不是符号链接，且为空（最多只有一个 .DS_Store）。"""
    if not path or os.path.islink(path) or not os.path.isdir(path):
        return False
    try:
        entries = os.listdir(path)
    except OSError:
        return False
    return all(x == ".DS_Store" for x in entries)


def _remove_empty_auto_dir(path: str) -> bool:
    if not _removable_empty_dir(path):
        return False
    try:
        ds = os.path.join(path, ".DS_Store")
        if os.path.isfile(ds) and not os.path.islink(ds):
            os.remove(ds)
        os.rmdir(path)
        return True
    except OSError:
        return False


def _cleanup_empty_project_slug(file_path: str) -> bool:
    """会话文件（已归档移走）如果留下空的 projects/<slug> 目录，顺手清理。"""
    if not file_path:
        return False
    try:
        parent = os.path.dirname(os.path.realpath(file_path))
        h = os.path.realpath(_home())
        roots = [os.path.join(h, ".workbuddy", "projects"), os.path.join(h, ".codebuddy", "projects"),
                 os.path.join(h, ".workbuddy-ai", "projects")]
        if os.path.dirname(parent) not in roots:
            return False
        if os.path.islink(parent) or not os.path.isdir(parent):
            return False
        if os.listdir(parent):
            return False
        os.rmdir(parent)
        return True
    except OSError:
        return False


def _db_quick_readable(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return True
    try:
        con = sqlite3.connect(_sqlite_uri(path), uri=True, timeout=2)
        try:
            con.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            return True
        finally:
            con.close()
    except Exception:
        return False


def _session_sources(plat: str, warnings: list[str]) -> list[tuple[dict, dict, int]]:
    """返回 (location, cfg, priority)；扫描默认目录与多实例目录，按真实路径去重。"""
    default_loc = ({"instanceId": "workbuddy", "instanceName": "WorkBuddy", "local": None}
                   if plat == "workbuddy" else
                   {"instanceId": "default", "instanceName": "Default", "local": None})
    default_cfg = _plat_cfg(plat)
    out: list[tuple[dict, dict, int]] = [(default_loc, default_cfg, 0)]
    seen = {os.path.realpath(str(default_cfg.get("root") or ""))}
    try:
        from . import instances
        if plat not in instances.PLATFORMS:
            return out
        data = instances.list_instances(plat)
    except Exception as exc:
        warnings.append(f"读取 {LABELS.get(plat, plat)} 实例失败：{exc}")
        return out
    for idx, inst in enumerate(data.get("instances") or []):
        if inst.get("isDefault"):
            continue
        try:
            root, _ = instances.resolve_runtime_dirs(inst.get("userDataDir") or "", plat)
        except Exception as exc:
            warnings.append(f"{inst.get('name') or '实例'}: {exc}")
            continue
        real = os.path.realpath(root)
        if real in seen:
            continue
        seen.add(real)
        out.append(({
            "instanceId": str(inst.get("id") or ""),
            "instanceName": str(inst.get("name") or "实例"),
            "local": None,
        }, _plat_cfg(plat, root), idx + 1))
    return out


def list_sessions() -> dict:
    """汇总各平台的本地会话（只读，不触发同步写入）。"""
    try:
        sync_info = get_sync_config()
    except Exception as exc:
        sync_info = {"ok": False, "error": str(exc), "platforms": {}}
    aggregated: dict[tuple, dict] = {}
    warnings: list[str] = []
    plat_counts: dict[str, int] = {}
    generated = time.time()
    for plat in ORDER:
        amap = _account_map(plat)
        sources = _session_sources(plat, warnings)
        for loc, cfg, _priority in sources:
            db = str(cfg.get("db") or "")
            if not _db_quick_readable(db):
                warnings.append(f"{loc.get('instanceName')}: 无法读取会话数据库")
            files = _session_files(cfg.get("root") or "")
            rows = _read_sqlite_sessions(plat, cfg)
            seen = {r["id"] for r in rows}
            for r in _read_vscdb_sessions(cfg):
                if r["id"] not in seen:
                    rows.append(r)
                    seen.add(r["id"])
            for r in rows:
                sid = r["id"]
                f = files.get(sid) or {}
                blank = _is_blank_session(r, f)
                cwd = r.get("cwd") or ""
                st, st_label = _norm_status(r.get("status_raw"))
                acct = amap.get(r.get("user_id") or "") or {}
                disp_user = acct.get("alias") or acct.get("name") or ""
                is_local = None
                if plat == "workbuddy":
                    is_local = str(r.get("transport") or "local").lower() == "local"
                location = dict(loc)
                location["local"] = is_local
                item = {
                    "platform": plat,
                    "platform_label": LABELS.get(plat, plat),
                    "id": sid,
                    "title": r.get("title") or "",
                    "cwd": cwd,
                    "workspace_name": os.path.basename(cwd.rstrip("/\\")) if cwd else "未知目录",
                    "user_id": r.get("user_id") or "",
                    "user_name": disp_user,
                    "user": disp_user or (str(r.get("user_id") or "")[:8] or "未知用户"),
                    "status": st,
                    "status_label": st_label,
                    "status_raw": str(r.get("status_raw") or ""),
                    "created_at": r.get("created_ms") or 0,
                    "updated_at": r.get("updated_ms") or 0,
                    "created_iso": _ms_to_iso(r.get("created_ms")),
                    "updated_iso": _ms_to_iso(r.get("updated_ms")),
                    "model": r.get("model") or "",
                    "transport": r.get("transport") or "",
                    "is_playground": bool(r.get("is_playground")),
                    "legacy": bool(r.get("legacy")),
                    "has_file": bool(f.get("file")),
                    "file_path": f.get("file") or "",
                    "file_size": f.get("size") or 0,
                    "has_dir": bool(f.get("has_dir")),
                    "context_used": r.get("context_used"),
                    "context_size": r.get("context_size"),
                    "credit_used": r.get("credit_used"),
                    "blank": bool(blank),
                    "blank_dir": bool(blank and _is_auto_blank_workspace_dir(cwd, plat)
                                      and _removable_empty_dir(cwd)),
                    "locations": [location],
                    "warnings": [],
                }
                if not item["title"]:
                    item["title"] = "（无标题）"
                item["untitled"] = item["title"] == "（无标题）"
                key = (plat, sid, cwd if is_local else None)
                cur = aggregated.get(key)
                if cur is None:
                    aggregated[key] = item
                    continue
                # 同一会话可能在多个实例出现：折叠为一条并记录全部来源。
                cur["updated_at"] = max(int(cur.get("updated_at") or 0),
                                        int(item.get("updated_at") or 0))
                cur["updated_iso"] = _ms_to_iso(cur["updated_at"])
                ids = {x.get("instanceId") for x in cur.get("locations") or []}
                if location.get("instanceId") not in ids:
                    cur.setdefault("locations", []).append(location)
                for field in ("has_file", "has_dir"):
                    if item.get(field):
                        cur[field] = True
                if item.get("context_used") is not None:
                    cur["context_used"] = item["context_used"]
                if item.get("context_size") is not None:
                    cur["context_size"] = item["context_size"]
                if item.get("credit_used") is not None:
                    cur["credit_used"] = item["credit_used"]
    items = list(aggregated.values())
    for it in items:
        if len(it.get("locations") or []) > 1:
            it["warnings"].append("该会话同时存在于多个 WorkBuddy 实例")
    # 最近活跃的排前面
    items.sort(key=lambda x: (-(x.get("updated_at") or 0), -(x.get("created_at") or 0), x.get("id") or ""))
    for plat in ORDER:
        plat_counts[plat] = sum(1 for it in items if it["platform"] == plat)
    workspaces = {it["cwd"] for it in items if it.get("cwd")}
    stats = {
        "total": len(items),
        "active": sum(1 for it in items if it["status"] == "active"),
        "pending": sum(1 for it in items if it["status"] == "pending"),
        "completed": sum(1 for it in items if it["status"] == "completed"),
        "terminated": sum(1 for it in items if it["status"] == "terminated"),
        "workspaces": len(workspaces),
        "with_file": sum(1 for it in items if it["has_file"]),
        "blank": sum(1 for it in items if it.get("blank")),
    }
    return {
        "ok": True,
        "generated_at": generated,
        "platforms": [
            {"id": p, "label": LABELS[p], "count": plat_counts.get(p, 0)}
            for p in ORDER
        ],
        "stats": stats,
        "items": items,
        "warnings": warnings,
        "workbuddy_sync": sync_info,
        "sync_by_platform": sync_info.get("platforms") if isinstance(sync_info, dict) else {},
    }


def _find_session(plat: str, sid: str) -> dict | None:
    for it in list_sessions()["items"]:
        if it["platform"] == plat and it["id"] == sid:
            return it
    return None


def open_session_target(plat: str, sid: str, what: str = "dir") -> dict:
    """在 Finder 中打开会话所在工作目录或会话文件。"""
    it = _find_session(plat, sid)
    if not it:
        return {"ok": False, "error": "未找到该会话"}
    if what == "file":
        p = it.get("file_path") or ""
        if not p or not os.path.isfile(p):
            return {"ok": False, "error": "未找到该会话的消息文件（可能为旧版会话，仅保存在客户端索引中）"}
    else:
        p = it.get("cwd") or ""
        if not p or not os.path.isdir(p):
            return {"ok": False, "error": f"工作目录不存在：{p or '—'}"}
    if os.name == "nt":
        if what == "file":
            args = ["explorer", f"/select,{p}"]
        else:
            try:
                os.startfile(p)  # type: ignore[attr-defined]
                return {"ok": True, "path": p, "what": what}
            except OSError:
                args = ["explorer", p]
        popen_kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    elif sys.platform == "darwin":
        args = ["open", "-R", p] if what == "file" else ["open", p]
        popen_kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "start_new_session": True}
    else:
        target = os.path.dirname(p) if what == "file" else p
        args = ["xdg-open", target]
        popen_kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "start_new_session": True}
    try:
        subprocess.Popen(args, **popen_kwargs)
        return {"ok": True, "path": p, "what": what}
    except Exception as exc:
        return {"ok": False, "error": f"打开失败：{exc}"}


def pick_folder(prompt: str = "选择新的工作区目录", default_dir: str = "") -> dict:
    """弹出系统目录选择框（macOS 用 osascript，Windows 用 PowerShell FolderBrowserDialog）。"""
    if os.name == "nt":
        return _pick_folder_windows(prompt, default_dir)
    if not shutil.which("osascript"):
        return {"ok": False, "error": "当前系统不支持目录选择框"}
    def esc_as(s: str) -> str:
        return str(s or "").replace("\\", "\\\\").replace('"', '\\"')
    script = f'POSIX path of (choose folder with prompt "{esc_as(prompt)}"'
    if default_dir and os.path.isdir(default_dir):
        script += f' default location POSIX file "{esc_as(default_dir)}"'
    script += ")"
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired:
        return {"ok": False, "cancelled": True}
    except Exception as exc:
        return {"ok": False, "error": f"打开目录选择框失败：{exc}"}
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "-128" in err or "cancel" in err.lower():
            return {"ok": False, "cancelled": True}
        return {"ok": False, "error": err or "未选择目录"}
    path = (r.stdout or "").strip().rstrip("/")
    if not path:
        return {"ok": False, "cancelled": True}
    if not os.path.isdir(path):
        return {"ok": False, "error": "选择的目录不存在"}
    return {"ok": True, "path": path}


def _pick_folder_windows(prompt: str, default_dir: str) -> dict:
    """Windows 目录选择框：PowerShell + FolderBrowserDialog（临时文件传 UTF-8 路径，不依赖 tkinter）。"""
    def ps_quote(s: str) -> str:
        return "'" + str(s or "").replace("'", "''") + "'"
    initial = default_dir if default_dir and os.path.isdir(default_dir) else ""
    body = (
        "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
        f"$f.Description = {ps_quote(prompt)}; "
        f"$f.SelectedPath = {ps_quote(initial)}; "
        "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {"
        " [System.IO.File]::WriteAllText($outFile, $f.SelectedPath, (New-Object System.Text.UTF8Encoding($false))) }"
    )
    from . import winapi
    try:
        path = winapi.powershell_pick(body, timeout=300)
    except subprocess.TimeoutExpired:
        return {"ok": False, "cancelled": True}
    except Exception as exc:
        return {"ok": False, "error": f"打开目录选择框失败：{exc}"}
    if not path:
        return {"ok": False, "cancelled": True}
    if not os.path.isdir(path):
        return {"ok": False, "error": "选择的目录不存在"}
    return {"ok": True, "path": os.path.normpath(path)}


def _backup_file(path: str, plat: str) -> str:
    """备份一个文件到 data/session_backups；SQLite 使用在线 Backup 生成 WAL 一致快照。"""
    if not path or not os.path.isfile(path):
        return ""
    _reject_symlink(path, "待备份文件")
    base = backup_base_dir()
    os.makedirs(base, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(base, f"{plat}-{os.path.basename(path)}-{ts}.bak")
    n = 1
    while os.path.exists(dst):
        n += 1
        dst = os.path.join(base, f"{plat}-{os.path.basename(path)}-{ts}-{n}.bak")
    if _is_sqlite_file(path):
        _sqlite_online_backup(path, dst)
    else:
        shutil.copy2(path, dst)
    try:
        # 备份文件的 mtime 记录实际备份时刻（copy2 默认沿用源文件时间，不利于保留策略排序）
        os.utime(dst, None)
    except OSError:
        pass
    return dst


def _replace_cwd_in_jsonl(path: str, old: str, new: str, rb: "_FileRollback | None" = None) -> bool:
    """只替换 JSONL 行里 cwd 字段的取值，避免误改对话正文。"""
    if not os.path.isfile(path) or os.path.islink(path):
        return False
    old_raw = old.rstrip("/\\")
    variants = {old_raw, old, old_raw + "/", old_raw + "\\"}
    pats = []
    for v in variants:
        for enc in (json.dumps(v, ensure_ascii=False)[1:-1], json.dumps(v, ensure_ascii=True)[1:-1]):
            esc_v = re.escape(enc)
            pats.append(re.compile(rb'("cwd"\s*:\s*")' + esc_v.encode("utf-8") + rb'(")'))
    tmp = _unique_tmp(path, "rebind")
    try:
        with open(path, "rb") as fi, open(tmp, "wb") as fo:
            changed = False
            for line in fi:
                out = line
                for p in pats:
                    repl = json.dumps(new, ensure_ascii=False)[1:-1].encode("utf-8")
                    out, n = p.subn(lambda m, _r=repl: m.group(1) + _r + m.group(2), out)
                    if n:
                        changed = True
                fo.write(out)
        if changed:
            if rb is not None:
                rb.backup_before_write(path)
            shutil.copystat(path, tmp, follow_symlinks=True)
            os.replace(tmp, path)
        else:
            os.remove(tmp)
        return changed
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _resolve_source_project_dir(root: str, cwd: str) -> str:
    if not root or os.path.islink(root) or not os.path.isdir(root):
        return ""
    slug = _cwd_slug(cwd)
    p = os.path.join(root, slug)
    if p and os.path.isdir(p) and not os.path.islink(p):
        return p
    base = _workspace_base(str(cwd or "").rstrip("/\\"))
    if len(base.encode("utf-8")) > 255:
        prefix = _prefix_at_byte_limit(base, 180)
        try:
            cands = [n for n in os.listdir(root)
                     if n.startswith(prefix) and not os.path.islink(os.path.join(root, n))
                     and os.path.isdir(os.path.join(root, n))]
        except OSError:
            cands = []
        if len(cands) == 1:
            return os.path.join(root, cands[0])
    return ""


def _move_project_dir(root: str, old: str, new: str, rb: "_FileRollback | None" = None) -> tuple[int, int]:
    """把旧工作目录对应的 projects 子目录搬到新 slug，并更新其中 jsonl 的 cwd 字段。
    返回 (移动文件数, 更新 cwd 的文件数)。不覆盖目标位置已有同名文件；失败时通过 rb 回滚。
    """
    if not root or os.path.islink(root) or not os.path.isdir(root):
        return 0, 0
    src = _resolve_source_project_dir(root, old)
    dst = os.path.join(root, _cwd_slug(new))
    if not src or os.path.abspath(src) == os.path.abspath(dst):
        return 0, 0
    own = rb is None
    rb = rb or _FileRollback()
    moved = updated = 0
    try:
        _reject_symlink(src, "工作区消息目录")
        _reject_symlink(dst, "目标工作区消息目录")
        if not os.path.exists(dst):
            rb.move(src, dst)
            moved = sum(len(fs) for _r, _d, fs in os.walk(dst))
        else:
            if not os.path.isdir(dst):
                raise RuntimeError(f"目标路径不是目录：{dst}")
            for name in os.listdir(src):
                s = os.path.join(src, name)
                d = os.path.join(dst, name)
                if os.path.islink(s):
                    raise RuntimeError(f"项目目录中存在符号链接：{s}")
                if os.path.lexists(d):
                    raise RuntimeError(f"目标位置已存在同名文件或目录：{d}")
                rb.move(s, d)
                if os.path.isdir(d):
                    moved += sum(len(fs) for _r, _dd, fs in os.walk(d))
                else:
                    moved += 1
            try:
                if not os.listdir(src):
                    os.rmdir(src)
            except OSError:
                pass
        for r, _ds, fs in os.walk(dst):
            for fn in fs:
                if fn.endswith(".jsonl") and _replace_cwd_in_jsonl(os.path.join(r, fn), old, new, rb):
                    updated += 1
    except Exception:
        if own:
            rb.rollback()
        raise
    if own:
        rb.commit()
    return moved, updated


def _update_json_file(p: str, old: str, new: str, rb: "_FileRollback | None" = None) -> int:
    """更新单个 JSON 文件中的旧工作目录路径（字符串值与对象键）；原子写入，跳过符号链接。"""
    if not p or os.path.islink(p) or not os.path.isfile(p):
        return 0
    try:
        if os.path.getsize(p) > 2_000_000:
            return 0
        raw = Path(p).read_text(encoding="utf-8")
        if os.name != "nt" and (old not in raw and old.replace("\\", "/") not in raw
                                 and json.dumps(old, ensure_ascii=True)[1:-1] not in raw):
            return 0
        data = json.loads(raw)
    except Exception:
        return 0
    old_cmp = old.rstrip("/\\") or old
    new_cmp = new.rstrip("/\\") or new
    old_norm = old_cmp.replace("\\", "/")
    old_key = old_norm.lower() if os.name == "nt" else old_norm

    def map_path(v):
        if not isinstance(v, str):
            return v
        v_norm = v.rstrip("/\\").replace("\\", "/")
        v_key = v_norm.lower() if os.name == "nt" else v_norm
        if v_key == old_key:
            return new
        if v_key.startswith(old_key + "/"):
            return new_cmp + v[len(old_cmp):]
        return v

    def walk(v):
        if isinstance(v, str):
            return map_path(v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            out = {}
            for k, x in v.items():
                nk = map_path(k) if isinstance(k, str) else k
                out[nk] = walk(x)
            return out
        return v

    nd = walk(data)
    if nd == data:
        return 0
    tmp = _unique_tmp(p, "json")
    try:
        if rb is not None:
            rb.backup_before_write(p)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(nd, ensure_ascii=False, indent=2))
            f.flush()
            os.fsync(f.fileno())
        try:
            shutil.copystat(p, tmp, follow_symlinks=True)
        except OSError:
            pass
        os.replace(tmp, p)
        return 1
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _update_json_paths_in_dir(d: str, old: str, new: str, rb: "_FileRollback | None" = None) -> int:
    """更新用户配置目录顶层 JSON 文件中的旧工作目录字符串。"""
    if not d or os.path.islink(d) or not os.path.isdir(d):
        return 0
    changed = 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for n in names:
        if not n.endswith(".json"):
            continue
        p = os.path.join(d, n)
        if os.path.islink(p) or not os.path.isfile(p):
            continue
        changed += _update_json_file(p, old, new, rb)
    return changed


def _update_workbuddy_config_paths(cfg: dict, old: str, new: str, rb: "_FileRollback | None" = None) -> int:
    """更新 WorkBuddy 用户配置、storage/user-*/global/conversations.json 与 workspace-display-names.json。"""
    base_dir = cfg.get("uid_dirs")
    if not base_dir or os.path.islink(base_dir) or not os.path.isdir(base_dir):
        return 0
    changed = 0
    try:
        entries = os.listdir(base_dir)
    except OSError:
        return 0
    for uid in entries:
        d = os.path.join(base_dir, uid)
        if os.path.islink(d) or not os.path.isdir(d):
            continue
        if re.match(r"^[0-9a-fA-F-]{36}$", uid):
            changed += _update_json_paths_in_dir(d, old, new, rb)
    changed += _update_json_file(os.path.join(base_dir, "workspace-display-names.json"), old, new, rb)
    storage = os.path.join(base_dir, "storage")
    if os.path.isdir(storage) and not os.path.islink(storage):
        try:
            s_names = os.listdir(storage)
        except OSError:
            s_names = []
        for n in s_names:
            if not n.startswith("user-"):
                continue
            p = os.path.join(storage, n, "global", "conversations.json")
            changed += _update_json_file(p, old, new, rb)
    return changed


def _update_legacy_vscdb(cfg: dict, old: str, new: str) -> int:
    """更新旧版 vscdb 里的 session:* cwd。"""
    db = cfg.get("vscdb")
    if not db or os.path.islink(db) or not os.path.isfile(db):
        return 0
    n = 0
    con = None
    try:
        con = sqlite3.connect(db, timeout=5)
        rows = con.execute("SELECT key, value FROM ItemTable WHERE key LIKE 'session:%'").fetchall()
        for k, v in rows:
            try:
                d = json.loads(v)
            except Exception:
                continue
            if isinstance(d, dict) and str(d.get("cwd") or ""):
                cur_cwd = os.path.normpath(str(d.get("cwd") or ""))
                if cur_cwd == old:
                    d["cwd"] = new
                    con.execute("UPDATE ItemTable SET value=? WHERE key=?", (json.dumps(d, ensure_ascii=False), k))
                    n += 1
        con.commit()
    except Exception:
        if con is not None:
            try:
                con.rollback()
            except Exception:
                pass
        return 0
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return n


def _rebind_workbuddy(cfg: dict, old: str, new: str, ensure_idle=None) -> dict:
    db = cfg["db"]
    rb = _FileRollback()
    con = None
    changed = moved = updated = json_changed = vsc_changed = 0
    try:
        if db and os.path.islink(db):
            raise RuntimeError(f"数据库不能是符号链接：{db}")
        if db and os.path.isfile(db):
            con = sqlite3.connect(db, timeout=8)
            con.isolation_level = None
            con.execute("BEGIN IMMEDIATE")
            tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            ids: list[str] = []
            if "sessions" in tabs:
                cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
                active = "(deleted_at IS NULL OR deleted_at <= 0)" if "deleted_at" in cols else "1=1"
                clauses = ["cwd=?", active]
                if "transport" in cols:
                    clauses.append("transport='local'")
                where = " AND ".join(clauses)
                ids = [str(r[0]) for r in con.execute(f"SELECT id FROM sessions WHERE {where} ORDER BY id", (old,))]
            if ids:
                moved, updated = _move_project_dir(cfg.get("root") or "", old, new, rb)
                json_changed = _update_workbuddy_config_paths(cfg, old, new, rb)
                ph = ",".join("?" * len(ids))
                where = " AND ".join(["cwd=?", active] if "deleted_at" in cols else ["cwd=?"])
                if "transport" in cols:
                    where += " AND transport='local'"
                cur = con.execute(
                    f"UPDATE sessions SET cwd=? WHERE id IN ({ph}) AND {where}",
                    [new] + ids + [old],
                )
                changed = cur.rowcount or 0
                if changed != len(ids):
                    raise RuntimeError(f"会话索引在重绑过程中发生变化（预期 {len(ids)} 行，实际 {changed} 行），已回滚")
                if "workspaces" in tabs:
                    row = con.execute("SELECT path FROM workspaces WHERE path=?", (old,)).fetchone()
                    if row:
                        if con.execute("SELECT 1 FROM workspaces WHERE path=?", (new,)).fetchone():
                            con.execute("DELETE FROM workspaces WHERE path=?", (old,))
                        else:
                            con.execute("UPDATE workspaces SET path=? WHERE path=?", (new, old))
                    else:
                        con.execute("INSERT OR IGNORE INTO workspaces(path, last_opened_at) VALUES (?, ?)",
                                    (new, int(time.time())))
                if "spaces" in tabs:
                    scols = {r[1] for r in con.execute("PRAGMA table_info(spaces)")}
                    extra = " AND (deleted_at IS NULL OR deleted_at <= 0)" if "deleted_at" in scols else ""
                    for col in ("primary_folder_path", "create_folder_path"):
                        if col in scols:
                            con.execute(f"UPDATE spaces SET {col}=? WHERE {col}=?{extra}", (new, old))
                if "space_folders" in tabs:
                    con.execute("UPDATE space_folders SET path=? WHERE path=?", (new, old))
                if ensure_idle is not None:
                    ensure_idle()
                con.commit()
            else:
                con.rollback()
                raise RuntimeError("此目录已没有可重绑的活跃本地会话记录")
        else:
            moved, updated = _move_project_dir(cfg.get("root") or "", old, new, rb)
            json_changed = _update_workbuddy_config_paths(cfg, old, new, rb)
        vsc_changed = _update_legacy_vscdb(cfg, old, new)
        rb.commit()
    except Exception:
        if con is not None:
            try:
                con.rollback()
            except Exception:
                pass
        rb.rollback()
        raise
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return {"db_rows": changed, "moved_files": moved, "jsonl_updated": updated,
            "workspace_json": json_changed, "legacy_rows": vsc_changed}


def _move_session_files_by_ids(root: str, old: str, new: str, sids: set[str],
                               rb: "_FileRollback | None" = None) -> tuple[int, int]:
    """只移动指定会话的 projects 消息文件/附属目录。

    WorkBuddy Code 国内版与国际版共用 ~/.codebuddy/projects；不能整目录搬运，
    否则会把另一平台在同一工作区的会话文件一起挪走。这里按会话 ID 精确迁移。
    """
    if not root or os.path.islink(root) or not os.path.isdir(root) or not sids:
        return 0, 0
    src_dir = _resolve_source_project_dir(root, old)
    dst_dir = os.path.join(root, _cwd_slug(new))
    if not src_dir or os.path.abspath(src_dir) == os.path.abspath(dst_dir):
        return 0, 0
    own = rb is None
    rb = rb or _FileRollback()
    moved = updated = 0
    try:
        _reject_symlink(dst_dir, "目标工作区消息目录")
        names = os.listdir(src_dir)
        for name in names:
            if not _session_name_matches(name, sids):
                continue
            src = os.path.join(src_dir, name)
            dst = os.path.join(dst_dir, name)
            if os.path.islink(src):
                raise RuntimeError(f"消息目录中存在符号链接：{src}")
            if os.path.lexists(dst):
                raise RuntimeError(f"目标位置已存在同名文件或目录：{dst}")
            rb.move(src, dst)
            moved += 1
            if dst.endswith(".jsonl") and _replace_cwd_in_jsonl(dst, old, new, rb):
                updated += 1
        try:
            if not os.listdir(src_dir):
                os.rmdir(src_dir)
        except OSError:
            pass
    except Exception:
        if own:
            rb.rollback()
        raise
    if own:
        rb.commit()
    return moved, updated


def _bump_catalog_head_revision(con) -> None:
    """更新共享 Catalog 的 head_revision，促使已打开的客户端重新加载整个目录。"""
    mcols = {r[1] for r in con.execute("PRAGMA table_info(catalog_metadata)")}
    if not {"singleton", "head_revision"}.issubset(mcols):
        return
    ccols = {r[1] for r in con.execute("PRAGMA table_info(conversations)")}
    if "revision" in ccols:
        con.execute(
            "UPDATE catalog_metadata SET head_revision = "
            "MAX(head_revision + 2, COALESCE((SELECT MAX(revision) FROM conversations), 0) + 1) "
            "WHERE singleton = 1"
        )
    else:
        con.execute(
            "UPDATE catalog_metadata SET head_revision = COALESCE(head_revision, 0) + 2 "
            "WHERE singleton = 1"
        )


def _rebind_codebuddy(cfg: dict, old: str, new: str, sids: set[str] | None = None,
                      update_history: bool = True, ensure_idle=None) -> dict:
    db = cfg["db"]
    rb = _FileRollback()
    con = None
    changed = moved = updated = hist_updated = vsc_changed = 0
    try:
        if db and os.path.islink(db):
            raise RuntimeError(f"数据库不能是符号链接：{db}")
        ids: list[str] = []
        cols: set[str] = set()
        tabs: set[str] = set()
        if db and os.path.isfile(db):
            con = sqlite3.connect(db, timeout=8)
            con.isolation_level = None
            con.execute("BEGIN IMMEDIATE")
            tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "conversations" in tabs:
                cols = {r[1] for r in con.execute("PRAGMA table_info(conversations)")}
                clauses = []
                params: list = []
                if "display_cwd" in cols:
                    clauses.append("(workspace=? OR display_cwd=?)")
                    params += [old, old]
                elif "workspace" in cols:
                    clauses.append("workspace=?")
                    params.append(old)
                else:
                    clauses.append("0")
                if "deleted_at" in cols:
                    clauses.append("(deleted_at IS NULL OR deleted_at <= 0)")
                if sids:
                    ph = ",".join("?" * len(sids))
                    clauses.append(f"id IN ({ph})")
                    params += sorted(sids)
                where = " AND ".join(clauses)
                ids = [str(r[0]) for r in con.execute(f"SELECT id FROM conversations WHERE {where} ORDER BY id", params)]
        if ids or (not (db and os.path.isfile(db))):
            if sids:
                moved, updated = _move_session_files_by_ids(cfg.get("root") or "", old, new, sids, rb)
            else:
                moved, updated = _move_project_dir(cfg.get("root") or "", old, new, rb)
            # history.jsonl 里的 project 字段没有会话 ID，共享目录下若另一平台也使用该目录则不改写，
            # 避免把国际版历史补全记录误改到国内版的新目录。
            hp = cfg.get("history")
            if update_history and hp and os.path.isfile(hp):
                _reject_symlink(hp, "history.jsonl")
                tmp = _unique_tmp(hp, "rebind")
                try:
                    with open(hp, "rb") as fi, open(tmp, "wb") as fo:
                        for line in fi:
                            out = line
                            if old.encode("utf-8") in out:
                                try:
                                    d = json.loads(line)
                                    if isinstance(d, dict) and d.get("project") == old:
                                        d["project"] = new
                                        out = json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\n"
                                        hist_updated += 1
                                except Exception:
                                    pass
                            fo.write(out)
                    if hist_updated:
                        rb.backup_before_write(hp)
                        shutil.copystat(hp, tmp)
                        os.replace(tmp, hp)
                    else:
                        os.remove(tmp)
                except Exception:
                    try:
                        if os.path.exists(tmp):
                            os.remove(tmp)
                    except OSError:
                        pass
                    raise
        if ids:
            uri = _file_uri(new)
            sets: list[str] = []
            vals: list = []
            if "workspace" in cols:
                sets.append("workspace=?")
                vals.append(new)
            if "display_cwd" in cols:
                sets.append("display_cwd=CASE WHEN display_cwd=? THEN ? ELSE display_cwd END")
                vals += [old, new]
            if "workspace_key" in cols:
                sets.append("workspace_key=?")
                vals.append("uri-v1:" + uri)
            if "workspace_uri" in cols:
                sets.append("workspace_uri=?")
                vals.append(uri)
            if "workspace_display_name" in cols:
                sets.append("workspace_display_name=?")
                vals.append(os.path.basename(new.rstrip("/\\")) or new)
            if sets:
                ph = ",".join("?" * len(ids))
                cur = con.execute(
                    f"UPDATE conversations SET {', '.join(sets)} WHERE id IN ({ph})",
                    vals + ids,
                )
                changed = cur.rowcount or 0
                if changed != len(ids):
                    raise RuntimeError(f"会话索引在重绑过程中发生变化（预期 {len(ids)} 行，实际 {changed} 行），已回滚")
            if "catalog_metadata" in tabs:
                _bump_catalog_head_revision(con)
            if ensure_idle is not None:
                ensure_idle()
            con.commit()
        elif con is not None:
            con.rollback()
        vsc_changed = _update_legacy_vscdb(cfg, old, new)
        rb.commit()
    except Exception:
        if con is not None:
            try:
                con.rollback()
            except Exception:
                pass
        rb.rollback()
        raise
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return {"db_rows": changed, "moved_files": moved, "jsonl_updated": updated,
            "history_updated": hist_updated, "legacy_rows": vsc_changed}


def rebind_workspace(plat: str, old_dir: str, new_dir: str) -> dict:
    """把某平台中工作目录为 old_dir 的本地会话重绑到 new_dir。"""
    if plat not in LABELS:
        return {"ok": False, "error": "不支持的平台"}
    raw_old = str(old_dir or "").strip()
    raw_new = str(new_dir or "").strip()
    if not raw_old:
        return {"ok": False, "error": "原工作目录无效"}
    if not raw_new:
        return {"ok": False, "error": "请输入新的工作目录"}
    exp_old = os.path.expanduser(raw_old)
    exp_new = os.path.expanduser(raw_new)
    if not os.path.isabs(exp_old):
        return {"ok": False, "error": "原工作目录必须使用绝对路径"}
    if not os.path.isabs(exp_new):
        return {"ok": False, "error": "新的工作目录必须使用绝对路径"}
    old = os.path.normpath(exp_old)
    if old in ("", "."):
        return {"ok": False, "error": "原工作目录无效"}
    if not os.path.isdir(exp_new):
        return {"ok": False, "error": f"新工作目录不存在：{exp_new}"}
    try:
        new = os.path.realpath(exp_new)
    except Exception:
        new = os.path.normpath(exp_new)
    if not os.path.isdir(new):
        return {"ok": False, "error": f"新工作目录不存在：{new}"}
    same = old == new
    if not same:
        try:
            if os.path.isdir(old) and os.path.realpath(old) == new:
                same = True
        except Exception:
            pass
    if same:
        return {"ok": False, "error": "新旧工作目录相同，无需更换"}
    if plat not in ("workbuddy", "workbuddy_ai", "codebuddy_cn"):
        return {"ok": False, "error": "WorkBuddy Code 国际版暂不支持更换工作区目录"}
    try:
        with _SESSION_SYNC_LOCK:
            _ensure_client_idle(plat)
            source_warnings: list[str] = []
            sources = _session_sources(plat, source_warnings)
            all_items = list_sessions()["items"]
            targets = [
                it for it in all_items
                if it["platform"] == plat
                and _same_dir(it.get("cwd") or "", old)
                and str(it.get("transport") or "").lower() != "cloud"
                and not it.get("legacy")
            ]
            if not targets:
                return {"ok": False, "error": "此目录已没有待重绑的本地会话，请刷新列表后重试"}
            involved = {str(loc.get("instanceId") or "")
                        for it in targets for loc in (it.get("locations") or [])}
            picked = [(loc, scfg) for loc, scfg, _prio in sources
                      if str(loc.get("instanceId") or "") in involved]
            if not picked:
                picked = [(sources[0][0], sources[0][1])]
            for _loc, scfg in picked:
                for label, path in (("数据库", scfg.get("db")), ("消息根目录", scfg.get("root")),
                                    ("旧版索引", scfg.get("vscdb"))):
                    if path and os.path.islink(path):
                        return {"ok": False, "error": f"{label}不能是符号链接：{path}"}
            backups: list[str] = []
            try:
                for _loc, scfg in picked:
                    db = scfg.get("db")
                    if db and os.path.isfile(db):
                        b = _backup_file(db, plat)
                        if b:
                            backups.append(b)
                    vscdb = scfg.get("vscdb")
                    if vscdb and os.path.isfile(vscdb):
                        b = _backup_file(vscdb, plat + "-vscdb")
                        if b:
                            backups.append(b)
            except Exception as exc:
                # 失败不清理备份，保留操作前恢复点
                return {"ok": False, "error": f"备份失败：{exc}", "backups": backups}
            ensure_idle = lambda: _ensure_client_idle(plat)
            sids = {it["id"] for it in targets if _safe_session_id(it["id"])}
            other_shared = any(
                it["platform"] != plat
                and _same_dir(it.get("cwd") or "", old)
                and str(it.get("transport") or "").lower() != "cloud"
                for it in all_items
            )
            totals = {"db_rows": 0, "moved_files": 0, "jsonl_updated": 0,
                      "history_updated": 0, "legacy_rows": 0, "workspace_json": 0}
            done = 0
            for loc, scfg in picked:
                try:
                    if plat in ("workbuddy", "workbuddy_ai"):
                        try:
                            part = _rebind_workbuddy(scfg, old, new, ensure_idle=ensure_idle)
                        except Exception as exc:
                            if "此目录已没有可重绑的活跃本地会话记录" in str(exc):
                                continue
                            raise
                    else:
                        is_default_source = str(loc.get("instanceId") or "") in ("", "default")
                        part = _rebind_codebuddy(
                            scfg, old, new, sids=sids,
                            update_history=(not other_shared) or not is_default_source,
                            ensure_idle=ensure_idle)
                except Exception as exc:
                    prefix = f"重绑失败（已处理 {done} 个来源，备份已保留）" if done else "重绑失败"
                    return {"ok": False, "error": f"{prefix}：{exc}", "backups": backups}
                for key in totals:
                    if key in part:
                        totals[key] += int(part.get(key) or 0)
                done += 1
            if done == 0:
                return {"ok": False, "error": "此目录已没有待重绑的本地会话，请刷新列表后重试"}
            res = dict(totals)
            res.update({
                "ok": True,
                "platform": plat,
                "platform_label": LABELS[plat],
                "old_dir": old,
                "new_dir": new,
                "rebound": int(totals.get("db_rows") or 0),
                "targets": len(targets),
                "backups": backups,
            })
            if source_warnings:
                res["warnings"] = list(source_warnings)
            if backups:
                try:
                    prune_session_backups()
                except Exception:
                    pass
            return res
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ================= 会话删除（单条 / 整个工作目录的本地会话） =================

def _safe_session_id(sid: str) -> bool:
    s = str(sid or "")
    return bool(s) and s not in (".", "..") and "/" not in s and "\\" not in s \
        and os.path.basename(s) == s and len(s) <= 256


def _norm_dir(p: str) -> str:
    p = str(p or "").strip()
    if not p:
        return ""
    try:
        return os.path.normpath(os.path.expanduser(p))
    except Exception:
        return p.rstrip("/\\")


def _same_dir(a: str, b: str) -> bool:
    """跨平台路径相等判断（Windows 忽略大小写与正/反斜杠）。"""
    da, db = _norm_dir(a), _norm_dir(b)
    if not da or not db:
        return False
    return os.path.normcase(da) == os.path.normcase(db)


def _delete_backup_base() -> str:
    base = backup_base_dir()
    os.makedirs(base, exist_ok=True)
    return base


def _delete_rows_in_conn(con: sqlite3.Connection, table: str, sids: set[str]) -> tuple[int, set[str]]:
    deleted = 0
    matched: set[str] = set()
    if not table or not sids:
        return 0, set()
    ph = ",".join("?" * len(sids))
    rows = con.execute(f'SELECT id FROM "{table}" WHERE id IN ({ph})', tuple(sids)).fetchall()
    matched = {str(r[0]) for r in rows if r and r[0] is not None}
    if not matched:
        return 0, set()
    tabs = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    # 再清理附属表（外键子表 / usage / 事件表），最后删除主表记录
    for t in tabs:
        if t == table or t.startswith("sqlite_"):
            continue
        try:
            cols = {r[1] for r in con.execute(f'PRAGMA table_info("{t}")')}
        except Exception:
            continue
        for col in ("session_id", "conversation_id"):
            if col not in cols:
                continue
            for sid in matched:
                try:
                    con.execute(f'DELETE FROM "{t}" WHERE "{col}"=?', (sid,))
                except Exception:
                    pass
    for sid in matched:
        cur = con.execute(f'DELETE FROM "{table}" WHERE id=?', (sid,))
        deleted += max(cur.rowcount or 0, 0)
    # CodeBuddy Catalog 删除后 bump head_revision，促使打开的客户端重新加载整个目录
    if table == "conversations" and "catalog_metadata" in tabs:
        try:
            _bump_catalog_head_revision(con)
        except Exception:
            pass
    return deleted, matched


def _delete_sqlite_rows(cfg: dict, plat: str, sids: set[str]) -> tuple[int, set[str]]:
    """删除平台主表记录以及所有以 session_id / conversation_id 关联的附属表记录。
    返回 (主表删除行数, 实际命中并删除的主表会话 ID 集合)。"""
    db = cfg.get("db")
    table = cfg.get("table")
    if not db or not table or not sids or not os.path.isfile(db):
        return 0, set()
    _reject_symlink(db, "数据库")
    con = sqlite3.connect(db, timeout=8)
    con.isolation_level = None
    try:
        con.execute("BEGIN IMMEDIATE")
        deleted, matched = _delete_rows_in_conn(con, table, sids)
        if not matched:
            con.rollback()
            return 0, set()
        con.commit()
        return deleted, matched
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        con.close()


def _vsc_delete_in_conn(con: sqlite3.Connection, sids: set[str], *, attached: bool = False) -> tuple[int, set[str]]:
    n = 0
    matched_ids: set[str] = set()
    table = "legacy.ItemTable" if attached else "main.ItemTable"
    rows = con.execute(f"SELECT key, value FROM {table} WHERE key LIKE 'session:%'").fetchall()
    for k, v in rows:
        key = str(k or "")
        sid = key[8:] if key.startswith("session:") else ""
        hit = sid if sid in sids else ""
        if not hit:
            try:
                d = json.loads(v)
                cid = str(d.get("conversationId") or "") if isinstance(d, dict) else ""
                hit = cid if cid in sids else ""
            except Exception:
                hit = ""
        if hit:
            cur = con.execute(f"DELETE FROM {table} WHERE key=?", (k,))
            n += max(cur.rowcount or 0, 0)
            if cur.rowcount:
                matched_ids.add(hit)
    return n, matched_ids


def _delete_vscdb_rows(cfg: dict, sids: set[str]) -> tuple[int, set[str]]:
    """删除旧版 vscdb 中 session:<id> 的索引记录，返回 (删除条数, 命中的会话 ID 集合)。"""
    db = cfg.get("vscdb")
    if not db or not sids or not os.path.isfile(db):
        return 0, set()
    _reject_symlink(db, "旧版索引")
    con = sqlite3.connect(db, timeout=8)
    con.isolation_level = None
    try:
        con.execute("BEGIN IMMEDIATE")
        n, matched_ids = _vsc_delete_in_conn(con, sids)
        con.commit()
        return n, matched_ids
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        con.close()


def _source_roots(plat: str) -> list[str]:
    """平台所有会话来源（默认实例 + 多实例）的项目消息根目录，按真实路径去重。"""
    warnings: list[str] = []
    roots: list[str] = []
    seen: set[str] = set()
    for _loc, cfg, _prio in _session_sources(plat, warnings):
        root = str(cfg.get("root") or "")
        if not root:
            continue
        real = os.path.realpath(root)
        if real in seen:
            continue
        seen.add(real)
        roots.append(root)
    return roots


def _archive_session_files(plat: str, sids: set[str]) -> dict:
    """把被删除会话在 projects 目录下的消息文件/附属目录移入备份区（可恢复，不直接永久删除）。"""
    out = {"files_moved": 0, "dirs_moved": 0, "backup_dir": "", "errors": []}
    roots = [r for r in _source_roots(plat)
             if r and not os.path.islink(r) and os.path.isdir(r)]
    if not roots or not sids:
        return out
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = os.path.join(_delete_backup_base(), "deleted", f"{ts}-{plat}")
    # 避免同一秒内多次删除撞目录
    n = 1
    cand = base
    while os.path.exists(cand):
        n += 1
        cand = f"{base}-{n}"
    base = cand
    moved_any = False

    def _unique_dst(root_slug: str, name: str) -> str:
        cand_path = os.path.join(base, root_slug, name)
        if not os.path.lexists(cand_path):
            return cand_path
        suffix = 2
        while True:
            cand_path = os.path.join(base, f"{root_slug}~{suffix}", name)
            if not os.path.lexists(cand_path):
                return cand_path
            suffix += 1

    for root in roots:
        try:
            slugs = os.listdir(root)
        except OSError as exc:
            out["errors"].append(str(exc))
            continue
        for slug in slugs:
            sd = os.path.join(root, slug)
            if os.path.islink(sd) or not os.path.isdir(sd):
                continue
            try:
                names = os.listdir(sd)
            except OSError:
                continue
            for name in names:
                p = os.path.join(sd, name)
                if os.path.islink(p):
                    continue
                is_file = os.path.isfile(p)
                is_dir = os.path.isdir(p)
                match = False
                if is_file and _session_name_matches(name, sids):
                    match = True
                elif is_dir and name in sids:
                    match = True
                if not match:
                    continue
                dst = _unique_dst(slug, name)
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.move(p, dst)
                    moved_any = True
                    if is_dir:
                        out["dirs_moved"] += 1
                    else:
                        out["files_moved"] += 1
                except Exception as exc:
                    out["errors"].append(f"{p}: {exc}")
    if moved_any:
        out["backup_dir"] = base
    return out


def _delete_sessions_impl(plat: str, sids: set[str]) -> dict:
    with _SESSION_SYNC_LOCK:
        source_warnings: list[str] = []
        sources = _session_sources(plat, source_warnings)
        backups: list[str] = []
        warnings = list(source_warnings)
        db_deleted = vsc_deleted = 0
        removed_ids: set[str] = set()
        no_match = "未能在本地数据库中找到该会话记录，已取消删除"
        for _loc, cfg, _prio in sources:
            db = cfg.get("db")
            vscdb = cfg.get("vscdb")
            table = cfg.get("table")
            has_main = bool(db and table and os.path.isfile(db))
            has_legacy = bool(vscdb and os.path.isfile(vscdb))
            if not (has_main or has_legacy):
                continue
            try:
                if has_main:
                    b = _backup_file(db, plat)
                    if b:
                        backups.append(b)
                if has_legacy:
                    b = _backup_file(vscdb, plat + "-vscdb")
                    if b:
                        backups.append(b)
            except Exception as exc:
                return {"ok": False, "error": f"备份失败：{exc}", "backups": backups}
            both = has_main and has_legacy
            conn = None
            restore_wal: list[str] = []
            try:
                _reject_symlink(db, "数据库")
                _reject_symlink(vscdb, "旧版索引")
                conn = sqlite3.connect(_sqlite_uri(db if has_main else vscdb, "rw"), uri=True, timeout=8)
                conn.isolation_level = None
                if both:
                    conn.execute("ATTACH DATABASE ? AS legacy", (_sqlite_uri(vscdb, "rw"),))
                    # SQLite 只有在两个文件都用持久回滚日志时才保证跨库原子提交。
                    for schema in ("main", "legacy"):
                        original = conn.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0]
                        mode = conn.execute(f"PRAGMA {schema}.journal_mode = DELETE").fetchone()[0]
                        if mode != "delete":
                            raise RuntimeError("无法取得两处数据库的写入权限，请退出对应客户端后重试")
                        if original == "wal":
                            restore_wal.append(schema)
                        conn.execute(f"PRAGMA {schema}.synchronous = FULL")
                conn.execute("BEGIN IMMEDIATE")
                if both and any(conn.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0] != "delete"
                                for schema in ("main", "legacy")):
                    raise RuntimeError("会话数据库日志模式已变化，请退出对应客户端后重试")
                src_db_deleted = src_vsc_deleted = 0
                src_db_ids: set[str] = set()
                src_vsc_ids: set[str] = set()
                if has_main:
                    src_db_deleted, src_db_ids = _delete_rows_in_conn(conn, table, sids)
                if has_legacy:
                    src_vsc_deleted, src_vsc_ids = _vsc_delete_in_conn(conn, sids, attached=both)
                src_removed = src_db_ids | src_vsc_ids
                if not src_removed:
                    conn.rollback()
                    continue
                conn.commit()
                db_deleted += src_db_deleted
                vsc_deleted += src_vsc_deleted
                removed_ids |= src_removed
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.rollback()
                    except sqlite3.Error as rollback_error:
                        warnings.append(f"无法回滚会话数据库事务：{rollback_error}")
                partial = f"（此前已删除 {len(removed_ids)} 条）" if removed_ids else ""
                return {"ok": False, "error": f"删除失败：{exc}{partial}",
                        "backups": backups, "warnings": warnings}
            finally:
                if conn is not None:
                    for schema in restore_wal:
                        try:
                            mode = conn.execute(f"PRAGMA {schema}.journal_mode = WAL").fetchone()[0]
                            if mode != "wal":
                                raise RuntimeError(f"journal_mode={mode}")
                        except Exception as exc:
                            warnings.append(f"无法恢复会话数据库的 WAL 模式（{schema}）：{exc}")
                    conn.close()
        if not removed_ids:
            res = {"ok": False, "error": no_match, "backups": backups}
            if warnings:
                res["warnings"] = warnings
            return res
        archived = _archive_session_files(plat, removed_ids)
        # 账号缓存/列表缓存无需特殊清理，list_sessions 直接读本地库
        res = {
            "ok": True,
            "platform": plat,
            "platform_label": LABELS.get(plat, plat),
            "deleted": len(removed_ids),
            "db_rows": db_deleted,
            "legacy_rows": vsc_deleted,
            "files_moved": archived["files_moved"],
            "dirs_moved": archived["dirs_moved"],
            "backup_dir": archived["backup_dir"],
            "backups": backups,
        }
        warnings.extend(archived["errors"][:5])
        if warnings:
            res["warnings"] = warnings
        if backups:
            try:
                prune_session_backups()
            except Exception:
                pass
        return res


def delete_session(plat: str, sid: str) -> dict:
    """删除单条本地会话：备份数据库 → 删除数据库/旧版索引记录 → 将消息文件归档到备份区。"""
    if plat not in LABELS:
        return {"ok": False, "error": "不支持的平台"}
    with _SESSION_SYNC_LOCK:
        return _delete_session_locked(plat, sid)


def _delete_session_locked(plat: str, sid: str) -> dict:
    sid = str(sid or "").strip()
    if not _safe_session_id(sid):
        return {"ok": False, "error": "会话 ID 无效"}
    # 必须存在于当前可见会话中，避免误删已删除/软删除记录
    target = next((it for it in list_sessions()["items"]
                   if it["platform"] == plat and it["id"] == sid), None)
    if not target:
        return {"ok": False, "error": "未找到该会话，可能已被删除或客户端已更新，请刷新后重试"}
    if str(target.get("transport") or "").lower() == "cloud":
        return {"ok": False, "error": "云端会话不支持本地删除，请在客户端内操作"}
    return _delete_sessions_impl(plat, {sid})


def delete_workspace_sessions(plat: str, cwd: str) -> dict:
    """删除某平台某个工作目录分组下的全部本地会话（只删会话数据，不删用户真实源码目录）。"""
    if plat not in LABELS:
        return {"ok": False, "error": "不支持的平台"}
    with _SESSION_SYNC_LOCK:
        return _delete_workspace_sessions_locked(plat, cwd)


def _delete_workspace_sessions_locked(plat: str, cwd: str) -> dict:
    raw_cwd = str(cwd or "").strip()
    if not raw_cwd:
        return {"ok": False, "error": "工作目录为空，无法按目录删除会话"}
    target_dir = _norm_dir(raw_cwd)
    if not target_dir:
        return {"ok": False, "error": "工作目录无效"}
    all_items = list_sessions()["items"]
    targets = [
        it for it in all_items
        if it["platform"] == plat
        and _same_dir(it.get("cwd") or "", target_dir)
        and str(it.get("transport") or "").lower() != "cloud"
        and not it.get("legacy")
    ]
    if not targets:
        return {"ok": False, "error": "此工作目录下已没有可删除的本地会话，请刷新列表后重试"}
    sids = {it["id"] for it in targets if _safe_session_id(it["id"])}
    if not sids:
        return {"ok": False, "error": "未找到可删除的会话记录"}
    res = _delete_sessions_impl(plat, sids)
    if res.get("ok"):
        res.update({"cwd": cwd or "", "workspace_name": os.path.basename(target_dir.rstrip("/\\")) if target_dir else "未知目录",
                    "targets": len(sids), "remaining": max(0, len(sids) - int(res.get("deleted") or 0))})
    return res


def delete_blank_sessions() -> dict:
    """一键删除全部平台的空白会话（无标题、无消息内容、无用量），并清理客户端自动创建的空目录。

    安全约束：
    - 只删除判定为空白会话的本地记录与（0 字节/空的）消息文件，有标题/有内容的会话不受影响；
    - 只移除明确匹配客户端自动会话目录命名、且确实为空的目录（最多含 .DS_Store）；
      真实项目目录（如 ~/Documents/...）绝不会被删除；
    - 每个平台的数据库/旧索引仍走正常删除流程，删除前自动备份并归档消息文件。
    """
    with _SESSION_SYNC_LOCK:
        return _delete_blank_sessions_locked()


def _delete_blank_sessions_locked() -> dict:
    data = list_sessions()
    blanks = [it for it in (data.get("items") or []) if it.get("blank")]
    out = {
        "ok": True,
        "deleted": 0,
        "platforms": {},
        "folders_removed": [],
        "folders_skipped": [],
        "warnings": [],
    }
    if not blanks:
        return out
    by_plat: dict[str, list[dict]] = {}
    for it in blanks:
        by_plat.setdefault(it.get("platform") or "", []).append(it)
    errors: list[str] = []
    for plat in ORDER:
        targets = by_plat.get(plat) or []
        if not targets:
            continue
        sids = {it["id"] for it in targets if _safe_session_id(it["id"])}
        label = LABELS.get(plat, plat)
        if not sids:
            errors.append(f"{label}：未找到可删除的空白会话记录")
            continue
        res = _delete_sessions_impl(plat, sids)
        detail = {
            "deleted": int(res.get("deleted") or 0),
            "targets": len(sids),
            "backup_dir": res.get("backup_dir") or "",
            "backups": res.get("backups") or [],
        }
        if not res.get("ok"):
            detail["error"] = res.get("error") or "删除失败"
            out["platforms"][plat] = detail
            errors.append(f"{label}：{detail['error']}")
            continue
        out["deleted"] += detail["deleted"]
        if res.get("warnings"):
            out["warnings"].extend(res["warnings"])
        complete = detail["deleted"] == len(sids)
        if not complete:
            out["warnings"].append(f"{label}：仅删除 {detail['deleted']}/{len(sids)} 个空白会话，已跳过自动目录清理")
        if complete:
            for it in targets:
                fp = it.get("file_path") or ""
                if fp and _cleanup_empty_project_slug(fp):
                    out["folders_removed"].append(os.path.dirname(os.path.abspath(os.path.expanduser(fp))))
                cwd = it.get("cwd") or ""
                if not _is_auto_blank_workspace_dir(cwd, plat):
                    continue
                if not os.path.exists(cwd):
                    continue
                if _remove_empty_auto_dir(cwd):
                    out["folders_removed"].append(cwd)
                else:
                    out["folders_skipped"].append({"path": cwd, "reason": "目录非空，已保留"})
        out["platforms"][plat] = detail
    # 去重且保持顺序
    out["folders_removed"] = list(dict.fromkeys(out["folders_removed"]))
    if errors:
        out["ok"] = False
        out["error"] = "；".join(errors)
    return out

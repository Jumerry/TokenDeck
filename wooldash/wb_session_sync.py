"""WorkBuddy 本地会话跨账号同步（对齐 Cockpit Tools 实现）。

WorkBuddy 5.x 将会话正文按 UID 存放在
``~/Library/Application Support/WorkBuddyExtension/Data/<uid>/<IDE>/<uid>/history``，
并在 ``~/.workbuddy/workbuddy.db`` 中按 ``user_id`` 过滤 ``sessions`` / ``spaces``。
切号时（本工具在检测到登录 UID 变化后）把来源账号的本地会话合并到当前账号：

1. 复制/合并会话正文、工作区索引、recent.json 与辅助目录（check-point /
   file-tree / plan-task / genie-cache / connectors）；
2. 仅重映射本地且未删除的 ``sessions``（``transport='local'`` 且
   ``deleted_at IS NULL OR deleted_at = -1``）以及未删除的本地 ``spaces``，
   云缓存行与已删除记录保持原归属；目标账号已有同键本地空间时直接复用
   （对齐 Cockpit ``matching_local_spaces``），不产生重复工作区；
3. 重映射会话的 ``space_id`` 到复用/已有目标空间，其余孤儿引用置空
   （修复 5.12+ JOIN spaces 过滤导致的会话不可见）；
4. 重映射旧版 ``codebuddy-sessions.vscdb`` 中 ``session:*`` 记录的 ``userId``；
5. 合并 ``~/.workbuddy/storage/user-<uid>-*/conversations.json`` 里的置顶项；
6. 兼容旧版 ``sidebar-list-snapshot.json`` / ``startup-route.json`` 快照。

所有写操作前按需备份到 ``data/session_backups``（可用 WOOL_SESSION_BACKUP_DIR 覆盖），
任何数据库写入都在 ``BEGIN IMMEDIATE`` 事务内完成并校验 ``PRAGMA data_version``。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from . import proc_utils
from .backup_retention import backup_base_dir as _backup_base_dir

SYNC_META_KEY = "workbuddy_session_sync"
SYNC_PLATFORMS = ("workbuddy", "workbuddy_ai", "codebuddy_cn", "codebuddy")
SYNC_PLATFORM_LABELS = {
    "workbuddy": "WorkBuddy 国内版",
    "workbuddy_ai": "WorkBuddy 国际版",
    "codebuddy_cn": "WorkBuddy Code 国内版",
    "codebuddy": "WorkBuddy Code 国际版",
}
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SYNC_LOCK = threading.RLock()
_SWITCH_TLS = threading.local()
_SYNC_WATCHER_STARTED = False
_ACTIVE_JOURNALS: set[str] = set()
_LEGACY_VSCDB_NAME = "codebuddy-sessions.vscdb"
_AUX_KINDS = ("check-point", "file-tree", "plan-task", "genie-cache", "connectors")
_ACTIVE_DELETED_SQL = "(deleted_at IS NULL OR deleted_at = -1)"


def _home() -> str:
    return os.path.expanduser("~")


def _support_dir(home: str) -> str:
    """Electron userData 根目录：macOS ~/Library/Application Support，Windows %APPDATA%。"""
    from . import ospaths
    return ospaths.app_support_base(home)


def _shared_dir(home: str) -> str:
    """扩展共享数据根目录：macOS ~/Library/Application Support，Windows %LOCALAPPDATA%。"""
    from . import ospaths
    return ospaths.shared_data_base(home)


def _safe_component(v) -> str:
    """校验为安全的单级路径组件（对齐 Cockpit validate_uid，不强制 UUID 格式）。"""
    raw = str(v or "")
    if not raw or raw != raw.strip():
        return ""
    if any(ch in raw for ch in ("/", "\\", "\0")) or ".." in raw or raw in (".", ".."):
        return ""
    if os.path.basename(raw) != raw:
        return ""
    return raw


def _valid_uid(v) -> str:
    return _safe_component(v)


def _read_json_file(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _write_json_atomic(path: str, obj) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tokenwool-{os.getpid()}-{time.time_ns()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _reject_symlink(path: str) -> None:
    try:
        if os.path.islink(path):
            raise RuntimeError(f"拒绝通过符号链接读写 WorkBuddy 会话: {path}")
    except OSError:
        pass


_ROLLBACK_TABLE_FIELDS: dict[str, dict[str, list[str]]] = {
    "workbuddy_db": {
        "sessions": ["user_id", "space_id"],
        "spaces": ["user_id"],
    },
    "legacy_db": {
        "ItemTable": ["value"],
    },
    "codebuddy_catalog": {
        "conversations": ["user_id", "revision"],
        "conversation_runtime_sources": ["user_id"],
        "catalog_applied_events": ["user_id"],
        "catalog_metadata": ["head_revision"],
    },
}


class _NoopBackup:
    """计算 post-image 时使用：不做任何备份 / 记账。"""

    def track_sqlite(self, *args, **kwargs):
        return ""


def _project_post_image(snapshot: str, meta: dict) -> str:
    """在原始快照的临时副本上重放同一迁移，得到预期 post-image（对齐 Cockpit rollback）。"""
    mode = str(meta.get("mode") or "")
    if mode not in _ROLLBACK_TABLE_FIELDS:
        return ""
    tmpdir = tempfile.mkdtemp(prefix=".projected-", dir=os.path.dirname(snapshot))
    expected = os.path.join(tmpdir, "expected.db")
    try:
        shutil.copy2(snapshot, expected)
        source_uids = [str(u) for u in (meta.get("source_uids") or []) if str(u)]
        target = str(meta.get("target_uid") or "")
        selected_by_uid = None
        raw_sel = meta.get("selected_by_uid")
        if isinstance(raw_sel, dict):
            selected_by_uid = {str(k): set(str(v) for v in (vals or []))
                               for k, vals in raw_sel.items()}
        noop = _NoopBackup()
        if mode == "workbuddy_db":
            _remap_workbuddy_db(expected, source_uids, target, noop)
        elif mode == "legacy_db":
            _remap_legacy_db(expected, source_uids, target, noop,
                             selected_by_uid=selected_by_uid)
        else:
            _remap_codebuddy_catalog(expected, source_uids, target, noop,
                                     selected_by_uid=selected_by_uid)
        return expected
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return ""


def _restore_projected_rows(live_path: str, original_path: str, projected_path: str,
                            table: str, changed_fields: list[str]) -> int | None:
    """只把仍等于 post-image 的行恢复为原始值；并发改动（已不同于 post-image）保持不动。

    返回冲突（保留）的行数；表结构发生变化 / 无法确定主键时返回 None，由调用方按冲突
    跳过该表（对齐 Cockpit workbuddy_session_rollback.rs），不退回整库恢复。
    """
    def _quote(name: str) -> str:
        return '"' + str(name).replace('"', '""') + '"'

    con = sqlite3.connect(live_path, timeout=8)
    try:
        con.execute("ATTACH DATABASE ? AS original", (original_path,))
        con.execute("ATTACH DATABASE ? AS projected", (projected_path,))
        info_o = con.execute(f"PRAGMA original.table_info({_quote(table)})").fetchall()
        if not info_o:
            return 0
        info_live = con.execute(f"PRAGMA main.table_info({_quote(table)})").fetchall()
        cols = [r[1] for r in info_o]
        if cols != [r[1] for r in info_live]:
            return None
        pk_cols = [r[1] for r in sorted(info_o, key=lambda r: r[5]) if r[5] > 0]
        if not pk_cols:
            return None
        fields = [f for f in changed_fields if f in cols]
        if not fields:
            return 0

        def _rows(schema: str) -> dict[tuple, dict]:
            cur = con.execute(f"SELECT * FROM {schema}.{_quote(table)}")
            names = [d[0] for d in cur.description]
            out: dict[tuple, dict] = {}
            for row in cur.fetchall():
                item = dict(zip(names, row))
                out[tuple(item.get(c) for c in pk_cols)] = item
            return out

        original = _rows("original")
        projected = _rows("projected")
        live = _rows("main")
        updates: list[tuple[tuple, dict]] = []
        conflicts = 0
        for key, orig in original.items():
            proj = projected.get(key)
            if proj is None:
                continue
            if all(orig.get(f) == proj.get(f) for f in fields):
                continue
            cur = live.get(key)
            if cur is None or (cur != orig and cur != proj):
                conflicts += 1
                continue
            if cur == proj:
                updates.append((key, orig))
        if updates:
            con.execute("BEGIN IMMEDIATE")
            sets = ", ".join(f"{_quote(f)} = ?" for f in fields)
            where = " AND ".join(f"{_quote(c)} = ?" for c in pk_cols)
            for key, orig in updates:
                con.execute(
                    f"UPDATE main.{_quote(table)} SET {sets} WHERE {where}",
                    [orig.get(f) for f in fields] + list(key),
                )
            con.execute("COMMIT")
        return conflicts
    finally:
        con.close()


class _TransferBackup:
    """按需创建备份目录与事务日志；未发生任何写操作时不留空目录。

    每次写文件 / 目录 / SQLite 前先记录原始状态与备份；同步中途失败时可按逆序
    完整回滚已改写内容（对齐 Cockpit 的会话迁移 journal / rollback 语义），
    正常完成则提交并移除日志。
    """

    def __init__(self, reason: str = "sync", namespace: str = "wb"):
        safe_reason = re.sub(r"[^0-9A-Za-z_-]+", "-", str(reason or "sync")).strip("-") or "sync"
        safe_ns = re.sub(r"[^0-9A-Za-z_-]+", "-", str(namespace or "wb")).strip("-") or "wb"
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.root = os.path.join(_backup_base_dir(), f"{safe_ns}-sync-{safe_reason}-{ts}-{time.time_ns() % 1000000:06d}")
        self._created = False
        self._steps: list[dict] = []
        self._seen: set[str] = set()
        self._journal_path = os.path.join(self.root, "journal.json")
        self._finished = False
        self.rollback_errors: list[str] = []

    def ensure(self) -> str:
        if not self._created:
            os.makedirs(self.root, exist_ok=True)
            try:
                os.chmod(self.root, 0o700)
            except OSError:
                pass
            self._created = True
        return self.root

    def target(self, *parts: str) -> str:
        self.ensure()
        p = os.path.join(self.root, *[str(x) for x in parts if str(x)])
        os.makedirs(os.path.dirname(p), exist_ok=True)
        return p

    def _save_journal(self, state: str = "pending") -> None:
        self.ensure()
        payload = {
            "version": 1,
            "state": state,
            "pid": os.getpid(),
            "pid_start": proc_utils.self_start_token(),
            "created_at": int(time.time()),
            "steps": self._steps,
        }
        tmp = f"{self._journal_path}.tmp-{os.getpid()}-{time.time_ns()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, self._journal_path)
        if state == "pending":
            _ACTIVE_JOURNALS.add(self._journal_path)
        else:
            _ACTIVE_JOURNALS.discard(self._journal_path)

    def _auto_backup_path(self, kind: str, path: str) -> str:
        idx = len(self._steps)
        base = os.path.basename(path.rstrip("/\\")) or "item"
        return self.target("originals", f"{idx:04d}-{kind}-{base}")

    def _record(self, kind: str, path: str, existed: bool, backup_dst: str = "",
                rollback: dict | None = None) -> None:
        abs_path = os.path.abspath(path)
        if abs_path in self._seen:
            return
        self._seen.add(abs_path)
        rel = ""
        if backup_dst:
            try:
                rel = os.path.relpath(backup_dst, self.root)
            except ValueError:
                rel = backup_dst
        step = {
            "kind": kind,
            "path": abs_path,
            "existed": bool(existed),
            "backup": rel,
        }
        if isinstance(rollback, dict) and rollback.get("mode"):
            step["rollback"] = rollback
        self._steps.append(step)
        if not self._finished:
            self._save_journal("pending")

    def track_file(self, path: str, backup_dst: str = "") -> None:
        abs_path = os.path.abspath(path)
        if abs_path in self._seen:
            return
        existed = os.path.isfile(abs_path)
        if existed:
            dst = backup_dst or self._auto_backup_path("file", abs_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not os.path.exists(dst):
                shutil.copy2(abs_path, dst)
        else:
            dst = ""
        self._record("file", abs_path, existed, dst)

    def track_dir(self, path: str, backup_dst: str = "") -> None:
        abs_path = os.path.abspath(path)
        if abs_path in self._seen:
            return
        existed = os.path.isdir(abs_path) and not os.path.islink(abs_path)
        if existed:
            dst = backup_dst or self._auto_backup_path("dir", abs_path)
            if os.path.exists(dst):
                shutil.rmtree(dst, ignore_errors=True)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _copy_dir_recursive(abs_path, dst)
        else:
            dst = ""
        self._record("dir", abs_path, existed, dst)

    def backup_file(self, src: str, *parts: str) -> str:
        dst = self.target(*parts)
        self.track_file(src, backup_dst=dst)
        return dst

    def backup_dir(self, src: str, *parts: str) -> str:
        dst = self.target(*parts)
        self.track_dir(src, backup_dst=dst)
        return dst

    def track_sqlite(self, path: str, con: sqlite3.Connection, *parts: str,
                     rollback: dict | None = None) -> str:
        abs_path = os.path.abspath(path)
        if abs_path in self._seen:
            return ""
        existed = os.path.isfile(abs_path)
        dst = ""
        if existed:
            dst = self.target(*parts) if parts else self._auto_backup_path("sqlite", abs_path)
            if not os.path.exists(dst):
                out = sqlite3.connect(dst, timeout=8)
                try:
                    con.backup(out)
                    try:
                        out.execute("PRAGMA journal_mode = DELETE")
                    except sqlite3.Error:
                        pass
                    status = out.execute("PRAGMA quick_check(1)").fetchone()
                    if not status or status[0] != "ok":
                        raise RuntimeError(
                            f"WorkBuddy 会话数据库备份完整性校验失败: {status[0] if status else 'unknown'}"
                        )
                finally:
                    out.close()
        self._record("sqlite", abs_path, existed, dst, rollback=rollback)
        return dst

    def backup_sqlite(self, con: sqlite3.Connection, *parts: str, path: str = "") -> str:
        if path:
            return self.track_sqlite(path, con, *parts)
        dst = self.target(*parts)
        if os.path.exists(dst):
            return dst
        out = sqlite3.connect(dst, timeout=8)
        try:
            con.backup(out)
            try:
                out.execute("PRAGMA journal_mode = DELETE")
            except sqlite3.Error:
                pass
            status = out.execute("PRAGMA quick_check(1)").fetchone()
            if not status or status[0] != "ok":
                raise RuntimeError(f"WorkBuddy 会话数据库备份完整性校验失败: {status[0] if status else 'unknown'}")
        finally:
            out.close()
        return dst

    def _remove_path(self, path: str) -> None:
        if not os.path.lexists(path):
            return
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)

    def _restore_step(self, step: dict) -> None:
        path = str(step.get("path") or "")
        if not path:
            return
        kind = str(step.get("kind") or "file")
        existed = bool(step.get("existed"))
        backup_rel = str(step.get("backup") or "")
        backup_path = os.path.join(self.root, backup_rel) if backup_rel else ""
        if kind == "sqlite":
            if existed:
                if not backup_path or not os.path.isfile(backup_path):
                    raise RuntimeError(f"缺少数据库备份快照：{path}")
                if not os.path.exists(path):
                    # 客户端在同步窗口内删除了数据库：视为独立编辑，不回滚重建（对齐 Cockpit）。
                    return
                rollback_meta = step.get("rollback")
                if isinstance(rollback_meta, dict) and rollback_meta.get("mode"):
                    spec = _ROLLBACK_TABLE_FIELDS.get(str(rollback_meta.get("mode")) or "", {})
                    expected = _project_post_image(backup_path, rollback_meta) if spec else ""
                    if expected:
                        try:
                            for table, fields in spec.items():
                                # 表结构被客户端升级替换时跳过该表（保留冲突），绝不退回整库恢复。
                                _restore_projected_rows(path, backup_path, expected, table, fields)
                        finally:
                            shutil.rmtree(os.path.dirname(expected), ignore_errors=True)
                        return
                # 仅当无法构建 post-image（备份不可读 / 未知回滚模式）时才退回整库快照恢复。
                src = sqlite3.connect(backup_path, timeout=8)
                dst = sqlite3.connect(path, timeout=8)
                try:
                    src.backup(dst)
                    try:
                        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.Error:
                        pass
                    dst.commit()
                finally:
                    dst.close()
                    src.close()
            else:
                for suffix in ("", "-wal", "-shm"):
                    self._remove_path(path + suffix)
            return
        if kind == "dir":
            if existed:
                if not backup_path or not os.path.isdir(backup_path):
                    raise RuntimeError(f"缺少目录备份：{path}")
                self._remove_path(path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                _copy_dir_recursive(backup_path, path)
            else:
                self._remove_path(path)
            return
        if existed:
            if not backup_path or not os.path.isfile(backup_path):
                raise RuntimeError(f"缺少文件备份：{path}")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            shutil.copy2(backup_path, path)
        else:
            self._remove_path(path)

    def rollback(self) -> bool:
        errors: list[str] = []
        for step in reversed(self._steps):
            try:
                self._restore_step(step)
            except Exception as exc:
                errors.append(f"{step.get('path')}: {exc}")
        self.rollback_errors = errors
        self._finished = True
        if self._created:
            try:
                # 回滚失败时保留 pending 状态，下次进程启动或同步时继续重试恢复。
                self._save_journal("rolled_back" if not errors else "pending")
            except Exception:
                pass
        if errors:
            _ACTIVE_JOURNALS.discard(self._journal_path)
            try:
                print(f"[session-sync] 回滚未完成，已保留事务日志待重试：{self._journal_path}；"
                      + "；".join(errors[:3]), file=sys.stderr, flush=True)
            except Exception:
                pass
        return not errors

    def commit(self) -> None:
        self._finished = True
        _ACTIVE_JOURNALS.discard(self._journal_path)
        try:
            if os.path.exists(self._journal_path):
                os.remove(self._journal_path)
        except OSError:
            pass
        # 清掉仅用于回滚的内部原始拷贝时保留用户要求的业务备份内容；
        # 为避免备份目录过大，删除 originals/ 下已由正常备份路径覆盖的重复项。
        try:
            originals = os.path.join(self.root, "originals")
            if os.path.isdir(originals):
                shutil.rmtree(originals, ignore_errors=True)
        except Exception:
            pass

    def path(self) -> str:
        return self.root if self._created else ""


def begin_switch_journal(platform: str, files: list[str],
                         reason: str = "account_switch") -> _TransferBackup:
    """为整次切号建立持久 journal：登录文件、标记与后续会话迁移共用一份。"""
    backup = _TransferBackup(reason, namespace=f"switch-{_safe_component(platform)}")
    for path in files:
        if path:
            backup.track_file(path)
    backup._save_journal("pending")
    return backup


def _active_backup() -> _TransferBackup | None:
    value = getattr(_SWITCH_TLS, "backup", None)
    return value if isinstance(value, _TransferBackup) else None


@contextmanager
def activate_backup(backup: _TransferBackup):
    previous = getattr(_SWITCH_TLS, "backup", None)
    _SWITCH_TLS.backup = backup
    try:
        yield backup
    finally:
        _SWITCH_TLS.backup = previous


def _recover_pending_journals() -> None:
    """恢复上次进程异常退出遗留的会话同步事务（对齐 Cockpit journal 恢复）。"""
    base = _backup_base_dir()
    if not os.path.isdir(base):
        return
    try:
        names = os.listdir(base)
    except OSError:
        return
    for name in names:
        if "-sync-" not in name:
            continue
        jp = os.path.join(base, name, "journal.json")
        if not os.path.isfile(jp):
            continue
        if jp in _ACTIVE_JOURNALS:
            continue
        try:
            with open(jp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("state") != "pending":
            continue
        pid = data.get("pid")
        if isinstance(pid, int) and pid > 0 and pid != os.getpid():
            if proc_utils.same_process(pid, str(data.get("pid_start") or "")):
                continue
        helper = _TransferBackup.__new__(_TransferBackup)
        helper.root = os.path.join(base, name)
        helper._created = True
        helper._steps = data.get("steps") if isinstance(data.get("steps"), list) else []
        helper._seen = set()
        helper._journal_path = jp
        helper._finished = False
        helper.rollback_errors = []
        helper.rollback()


# ---------------- 文件级会话正文同步（对齐 codebuddy_session_transfer.rs） ----------------

def _validate_conversation_id(cid: str) -> bool:
    return bool(cid) and "/" not in cid and "\\" not in cid and ".." not in cid


def _iso_to_ms(value) -> int | None:
    if not isinstance(value, str):
        return None
    t = value.strip()
    if not t:
        return None
    try:
        if t.endswith("Z"):
            t = t[:-1] + "+00:00"
        dt = datetime.fromisoformat(t)
        if dt.tzinfo is None:
            return None
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def _conv_timestamp_ms(conv) -> int:
    if not isinstance(conv, dict):
        return 0
    value = conv.get("lastMessageAt")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    parsed = _iso_to_ms(value)
    return parsed if parsed is not None else 0


def _copy_dir_recursive(src: str, dst: str) -> None:
    _reject_symlink(src)
    if os.path.isdir(src):
        os.makedirs(dst, exist_ok=True)
        for name in os.listdir(src):
            s = os.path.join(src, name)
            d = os.path.join(dst, name)
            if os.path.islink(s):
                raise RuntimeError(f"拒绝复制符号链接: {s}")
            if os.path.isdir(s):
                _copy_dir_recursive(s, d)
            elif os.path.isfile(s):
                os.makedirs(os.path.dirname(d), exist_ok=True)
                shutil.copy2(s, d)
    elif os.path.isfile(src):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    else:
        raise RuntimeError(f"不支持的 WorkBuddy 会话文件类型: {src}")


def _same_directory(a: str, b: str) -> bool:
    """判断两个路径是否指向同一目录（Windows 联接 / 符号链接共享目录场景）。"""
    try:
        return os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b)
    except OSError:
        return False


def _copy_dir_atomic(src: str, dst: str) -> None:
    if os.path.exists(dst):
        return
    _reject_symlink(dst)
    parent = os.path.dirname(dst)
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, f".tokenwool-session-tmp-{os.getpid()}-{time.time_ns()}")
    try:
        _copy_dir_recursive(src, tmp)
        os.rename(tmp, dst)
    finally:
        if os.path.exists(tmp):
            shutil.rmtree(tmp, ignore_errors=True)


def _replace_dir_atomic(src: str, dst: str) -> None:
    _reject_symlink(dst)
    parent = os.path.dirname(dst)
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, f".tokenwool-session-replace-{os.getpid()}-{time.time_ns()}")
    old = os.path.join(parent, f".tokenwool-session-old-{os.getpid()}-{time.time_ns()}")
    try:
        _copy_dir_recursive(src, tmp)
        if os.path.exists(dst):
            os.rename(dst, old)
        try:
            os.rename(tmp, dst)
        except Exception:
            if os.path.exists(old):
                os.rename(old, dst)
            raise
        if os.path.exists(old):
            shutil.rmtree(old, ignore_errors=True)
    finally:
        if os.path.exists(tmp):
            shutil.rmtree(tmp, ignore_errors=True)


def _read_workspace_index(path: str, allow_empty: bool = False):
    """读取工作区 index.json；损坏或结构无效时抛错中止，allow_empty 时仅零字节视为可跳过。"""
    _reject_symlink(path)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except OSError as exc:
        raise RuntimeError(f"读取工作区索引失败：{path}: {exc}") from exc
    if raw == "":
        if allow_empty:
            return None
        raise RuntimeError(f"工作区索引为零字节：{path}")
    try:
        value = json.loads(raw)
    except Exception as exc:
        raise RuntimeError(f"解析工作区索引失败：{path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"工作区索引结构无效：{path}")
    if "conversations" in value and not isinstance(value["conversations"], list):
        raise RuntimeError(f"工作区索引结构无效：{path}")
    return value


def _read_workspace_recent(path: str):
    _reject_symlink(path)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else None
    except Exception:
        return None


def _apply_workspace_recent(items: list, recent) -> None:
    if not isinstance(recent, dict):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = item.get("id")
        if not isinstance(cid, str):
            continue
        ts = recent.get(cid)
        if isinstance(ts, str) and _iso_to_ms(ts) is not None:
            item["lastMessageAt"] = ts


def _update_workspace_recent(recent: dict, cid: str, conv: dict) -> bool:
    ts = conv.get("lastMessageAt") if isinstance(conv, dict) else None
    if isinstance(ts, str) and _iso_to_ms(ts) is not None:
        if recent.get(cid) == ts:
            return False
        recent[cid] = ts
        return True
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        try:
            iso = datetime.fromtimestamp(float(ts) / 1000.0, timezone.utc).isoformat().replace("+00:00", "Z")
        except Exception:
            iso = None
        if iso:
            if recent.get(cid) == iso:
                return False
            recent[cid] = iso
            return True
    return recent.pop(cid, None) is not None


def _copy_auxiliary_workspace_roots(src_acct: str, dst_acct: str, ws_name: str,
                                    backup: _TransferBackup | None = None) -> None:
    for kind in _AUX_KINDS:
        src = os.path.join(src_acct, kind, ws_name)
        if os.path.isdir(src) and not os.path.islink(src):
            dst = os.path.join(dst_acct, kind, ws_name)
            if backup is not None:
                backup.track_dir(dst)
            _copy_dir_atomic(src, dst)


def _copy_auxiliary_conversation(src_acct: str, dst_acct: str, ws_name: str, cid: str,
                                 replace: bool, backup: _TransferBackup, backup_prefix: tuple) -> None:
    for kind in _AUX_KINDS:
        src = os.path.join(src_acct, kind, ws_name, cid)
        if not os.path.isdir(src) or os.path.islink(src):
            continue
        dst = os.path.join(dst_acct, kind, ws_name, cid)
        if replace and os.path.exists(dst):
            backup.backup_dir(dst, *backup_prefix, "auxiliary", kind, cid)
            _replace_dir_atomic(src, dst)
        elif not os.path.exists(dst):
            backup.track_dir(dst)
            _copy_dir_atomic(src, dst)


def _merge_workspace_history(src_ws: str, dst_ws: str, src_acct: str, dst_acct: str, ws_name: str,
                             backup: _TransferBackup, label: str, ide_name: str,
                             allow_empty: bool = False, available: set[str] | None = None) -> dict:
    report = {"added": 0, "replaced": 0, "skipped": 0, "skipped_empty_index_workspaces": 0}
    src_index_path = os.path.join(src_ws, "index.json")
    if not os.path.isfile(src_index_path):
        return report
    src_index = _read_workspace_index(src_index_path, allow_empty=allow_empty)
    if src_index is None:
        # 零字节索引：保留工作区原状并让上层只迁移确认可用的会话
        report["skipped_empty_index_workspaces"] = 1
        report["skipped"] += 1
        return report
    src_convs = [c for c in (src_index.get("conversations") or []) if isinstance(c, dict)]
    backup_prefix = ("history", label, ide_name, ws_name)

    def _copy_aux_ws() -> None:
        _copy_auxiliary_workspace_roots(src_acct, dst_acct, ws_name, backup)

    if not os.path.exists(dst_ws):
        backup.track_dir(dst_ws)
        _copy_dir_atomic(src_ws, dst_ws)
        _copy_aux_ws()
        report["added"] += len(src_convs)
        if available is not None:
            for conv in src_convs:
                cid = conv.get("id")
                if (isinstance(cid, str) and _validate_conversation_id(cid)
                        and os.path.isdir(os.path.join(dst_ws, cid))):
                    available.add(cid)
        return report

    if not os.path.isdir(dst_ws) or os.path.islink(dst_ws):
        raise RuntimeError(f"WorkBuddy 目标工作区路径不是目录: {dst_ws}")
    dst_index_path = os.path.join(dst_ws, "index.json")
    if os.path.isfile(dst_index_path):
        dst_index = _read_workspace_index(dst_index_path, allow_empty=allow_empty)
    else:
        dst_index = None
    if dst_index is None:
        # 目标索引缺失/损坏/零字节时，仅当目录里没有任何其他会话数据才允许初始化，
        # 且必须先备份原始索引（如存在）再写入。
        names = [n for n in os.listdir(dst_ws) if n != "index.json"] if os.path.isdir(dst_ws) else []
        if names:
            report["skipped_empty_index_workspaces"] = 1
            report["skipped"] += 1
            return report
        if os.path.isfile(dst_index_path):
            backup.backup_file(dst_index_path, *backup_prefix, "index.json")
        else:
            backup.track_file(dst_index_path)
        dst_index = {k: v for k, v in src_index.items() if k not in ("current", "conversations")}
        dst_index["conversations"] = []
        _write_json_atomic(dst_index_path, dst_index)

    src_recent = _read_workspace_recent(os.path.join(src_ws, "recent.json"))
    dst_recent_path = os.path.join(dst_ws, "recent.json")
    dst_recent = _read_workspace_recent(dst_recent_path)
    if src_recent is not None and dst_recent is None:
        dst_recent = {}
    recent_changed = False

    src_convs = [dict(c) for c in src_convs if isinstance(c, dict)]
    dst_convs = [dict(c) for c in (dst_index.get("conversations") or []) if isinstance(c, dict)]
    _apply_workspace_recent(src_convs, src_recent)
    _apply_workspace_recent(dst_convs, dst_recent)

    merged: list[dict] = []
    positions: dict[str, int] = {}
    index_changed = False
    for conv in dst_convs:
        cid = conv.get("id")
        if isinstance(cid, str) and cid:
            if cid in positions:
                if _conv_timestamp_ms(conv) > _conv_timestamp_ms(merged[positions[cid]]):
                    merged[positions[cid]] = conv
                index_changed = True
                continue
            positions[cid] = len(merged)
        merged.append(conv)

    for src_conv in src_convs:
        cid = src_conv.get("id")
        if not isinstance(cid, str) or not _validate_conversation_id(cid):
            continue
        src_conv_dir = os.path.join(src_ws, cid)
        if not os.path.isdir(src_conv_dir) or os.path.islink(src_conv_dir):
            continue
        if available is not None:
            available.add(cid)
        target_idx = positions.get(cid)
        if target_idx is None:
            dst_conv_dir = os.path.join(dst_ws, cid)
            _reject_symlink(dst_conv_dir)
            existed = os.path.exists(dst_conv_dir)
            if existed and not os.path.isdir(dst_conv_dir):
                raise RuntimeError(f"WorkBuddy 目标会话路径不是目录: {dst_conv_dir}")
            if existed:
                backup.backup_dir(dst_conv_dir, *backup_prefix, "orphaned-conversations", cid)
                _replace_dir_atomic(src_conv_dir, dst_conv_dir)
            else:
                backup.track_dir(dst_conv_dir)
                _copy_dir_atomic(src_conv_dir, dst_conv_dir)
            _copy_auxiliary_conversation(src_acct, dst_acct, ws_name, cid, existed, backup, backup_prefix)
            if dst_recent is not None:
                recent_changed |= _update_workspace_recent(dst_recent, cid, src_conv)
            positions[cid] = len(merged)
            merged.append(src_conv)
            report["added"] += 1
            index_changed = True
        else:
            dst_conv_dir = os.path.join(dst_ws, cid)
            _reject_symlink(dst_conv_dir)
            if os.path.exists(dst_conv_dir) and not os.path.isdir(dst_conv_dir):
                raise RuntimeError(f"WorkBuddy 目标会话路径不是目录: {dst_conv_dir}")
            if (not os.path.isdir(dst_conv_dir)
                    or _conv_timestamp_ms(src_conv) > _conv_timestamp_ms(merged[target_idx])):
                if os.path.isdir(dst_conv_dir):
                    backup.backup_dir(dst_conv_dir, *backup_prefix, "conversations", cid)
                else:
                    backup.track_dir(dst_conv_dir)
                _replace_dir_atomic(src_conv_dir, dst_conv_dir)
                _copy_auxiliary_conversation(src_acct, dst_acct, ws_name, cid, True, backup, backup_prefix)
                if dst_recent is not None:
                    recent_changed |= _update_workspace_recent(dst_recent, cid, src_conv)
                merged[target_idx] = src_conv
                report["replaced"] += 1
                index_changed = True

    merged.sort(key=_conv_timestamp_ms, reverse=True)
    dst_index["conversations"] = merged
    src_current = src_index.get("current")
    if isinstance(src_current, str) and src_current:
        if any(isinstance(c, dict) and c.get("id") == src_current for c in merged):
            if dst_index.get("current") != src_current:
                dst_index["current"] = src_current
                index_changed = True

    if index_changed:
        if os.path.isfile(dst_index_path):
            backup.backup_file(dst_index_path, *backup_prefix, "index.json")
        else:
            backup.track_file(dst_index_path)
        _write_json_atomic(dst_index_path, dst_index)
    if dst_recent is not None and recent_changed:
        if os.path.isfile(dst_recent_path):
            backup.backup_file(dst_recent_path, *backup_prefix, "recent.json")
        else:
            backup.track_file(dst_recent_path)
        _write_json_atomic(dst_recent_path, dst_recent)
    return report


def _account_has_history(extension_data_dir: str, uid: str) -> bool:
    acct = os.path.join(extension_data_dir, uid)
    if not os.path.isdir(acct) or os.path.islink(acct):
        return False
    try:
        for name in os.listdir(acct):
            ide_dir = os.path.join(acct, name)
            if os.path.isdir(ide_dir) and not os.path.islink(ide_dir):
                if os.path.isdir(os.path.join(ide_dir, uid, "history")):
                    return True
    except OSError:
        return False
    return False


def _select_extension_data_roots(home: str, source_uid: str) -> list[tuple[str, str]]:
    base = _shared_dir(home)
    current = os.path.join(base, "WorkBuddyExtension", "Data")
    if _account_has_history(current, source_uid):
        return [("workbuddy-extension", current)]
    legacy = os.path.join(base, "CodeBuddyExtension", "Data")
    if _account_has_history(legacy, source_uid):
        return [("legacy-codebuddy-extension", legacy)]
    return []


def _sync_history_between_accounts(ext_dir: str, source_uid: str, target_uid: str,
                                   backup: _TransferBackup, label: str,
                                   allow_empty: bool = False,
                                   available: set[str] | None = None) -> dict:
    out = {"added": 0, "replaced": 0, "workspaces": 0, "skipped_empty_index_workspaces": 0}
    src_outer = os.path.join(ext_dir, source_uid)
    if not os.path.isdir(src_outer) or os.path.islink(src_outer):
        return out
    dst_outer = os.path.join(ext_dir, target_uid)
    _reject_symlink(dst_outer)
    # 账号目录若通过 Windows 联接指向同一份历史（客户端“共享本地空间”），
    # 再合并只会原地复制，直接跳过文件层，仅保留数据库归属重映射。
    if _same_directory(src_outer, dst_outer):
        return out
    for ide_name in sorted(os.listdir(src_outer)):
        ide_src = os.path.join(src_outer, ide_name)
        if not os.path.isdir(ide_src) or os.path.islink(ide_src):
            continue
        src_acct = os.path.join(ide_src, source_uid)
        src_history = os.path.join(src_acct, "history")
        if not os.path.isdir(src_history):
            continue
        dst_ide = os.path.join(ext_dir, target_uid, ide_name)
        _reject_symlink(dst_ide)
        dst_acct = os.path.join(dst_ide, target_uid)
        if _same_directory(src_acct, dst_acct):
            continue
        for ws_name in sorted(os.listdir(src_history)):
            src_ws = os.path.join(src_history, ws_name)
            if not os.path.isdir(src_ws) or os.path.islink(src_ws):
                continue
            dst_ws = os.path.join(dst_acct, "history", ws_name)
            _reject_symlink(dst_ws)
            rep = _merge_workspace_history(src_ws, dst_ws, src_acct, dst_acct, ws_name,
                                           backup, label, ide_name,
                                           allow_empty=allow_empty, available=available)
            out["workspaces"] += 1
            out["added"] += rep["added"]
            out["replaced"] += rep["replaced"]
            out["skipped_empty_index_workspaces"] += int(rep.get("skipped_empty_index_workspaces") or 0)
    return out


# ---------------- 数据库同步 ----------------

def _sqlite_connect(path: str, readonly: bool = False) -> sqlite3.Connection:
    _reject_symlink(path)
    if readonly:
        from . import ospaths
        con = ospaths.sqlite_connect_ro(path, timeout=8)
    else:
        con = sqlite3.connect(path, timeout=8)
        con.isolation_level = None
    return con


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')}


def _has_table(con: sqlite3.Connection, table: str) -> bool:
    return con.execute(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)", (table,)
    ).fetchone()[0] == 1


def _matching_local_spaces(con: sqlite3.Connection, sp_cols: set[str],
                           source_uids: list[str], target_uid: str,
                           tabs: set[str]) -> dict[str, str] | None:
    """对齐 Cockpit `matching_local_spaces`：复用目标账号已有的同键本地空间。

    同键 = 同一设备、名称、来源类型、主/建目录与目录列表。命中时来源空间不再搬移，
    其余同键来源空间改指向它，避免切号往返后出现重复工作区。结构不满足时返回 None，
    调用方退回整体搬移来源空间。
    """
    needed = {"transport", "device_id", "name", "primary_folder_path",
              "create_folder_path", "source_kind", "status", "created_at"}
    if not needed.issubset(sp_cols) or "space_folders" not in tabs:
        return None
    if not {"space_id", "path"}.issubset(_table_columns(con, "space_folders")):
        return None
    ph = ",".join("?" for _ in source_uids)
    active = f" AND {_ACTIVE_DELETED_SQL}" if "deleted_at" in sp_cols else ""
    rows = con.execute(
        f"SELECT id, user_id, device_id, name, source_kind, created_at, "
        f"COALESCE(primary_folder_path, create_folder_path) AS folder "
        f"FROM spaces WHERE (user_id IN ({ph}) OR user_id = ?) "
        f"AND transport = 'local' AND status = 'active'{active} "
        f"AND COALESCE(primary_folder_path, create_folder_path, '') != ''",
        list(source_uids) + [target_uid],
    ).fetchall()
    if not rows:
        return {}
    ids = [str(r[0]) for r in rows]
    paths: dict[str, list[str]] = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        ph2 = ",".join("?" for _ in chunk)
        for sid, path in con.execute(
                f"SELECT space_id, path FROM space_folders WHERE space_id IN ({ph2}) "
                f"ORDER BY space_id, path", chunk):
            paths.setdefault(str(sid), []).append(str(path))
    groups: dict[tuple, list[tuple]] = {}
    for r in rows:
        sid = str(r[0])
        key = (r[2], r[3], r[4], r[6], tuple(paths.get(sid, ())))
        created = r[5] if isinstance(r[5], (int, float)) and not isinstance(r[5], bool) else float("-inf")
        owner = str(r[1])
        groups.setdefault(key, []).append((0 if owner == target_uid else 1, created, sid, owner))
    mapping: dict[str, str] = {}
    for items in groups.values():
        items.sort()
        dest = items[0][2]
        for _, _, sid, owner in items:
            if sid != dest and owner != target_uid:
                mapping[sid] = dest
    return mapping


def _remap_workbuddy_db(db_path: str, source_uids: list[str], target_uid: str,
                        backup: _TransferBackup) -> dict:
    out = {"sessions": 0, "spaces": 0, "orphan_space_ids": 0}
    if not db_path or not os.path.isfile(db_path) or not source_uids:
        return out
    source_uids = [uid for uid in dict.fromkeys(source_uids) if uid and uid != target_uid]
    if not source_uids:
        return out
    con = _sqlite_connect(db_path)
    try:
        tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sessions" not in tabs:
            return out
        s_cols = _table_columns(con, "sessions")
        sp_cols = _table_columns(con, "spaces") if "spaces" in tabs else set()
        if "user_id" not in s_cols:
            return out
        s_active = _ACTIVE_DELETED_SQL if "deleted_at" in s_cols else "1=1"
        s_local = " AND transport = 'local'" if "transport" in s_cols else ""
        ph = ",".join("?" for _ in source_uids)

        space_map: dict[str, str] | None = None
        if "spaces" in tabs and {"id", "user_id"}.issubset(sp_cols) and "space_id" in s_cols:
            space_map = _matching_local_spaces(con, sp_cols, source_uids, target_uid, tabs)
        reuse = space_map is not None

        sp_where = ""
        sp_args: list = []
        if "spaces" in tabs and {"id", "user_id"}.issubset(sp_cols):
            clauses = [f"user_id IN ({ph})", "user_id != ?"]
            sp_args = list(source_uids) + [target_uid]
            if "deleted_at" in sp_cols:
                clauses.append(_ACTIVE_DELETED_SQL)
            if "transport" in sp_cols:
                clauses.append("transport = 'local'")
            if reuse and space_map:
                excluded = sorted(space_map)
                clauses.append(f"id NOT IN ({','.join('?' for _ in excluded)})")
                sp_args.extend(excluded)
            sp_where = " AND ".join(clauses)

        sess_where = f"user_id IN ({ph}) AND user_id != ? AND {s_active}{s_local}"
        sess_args = list(source_uids) + [target_uid]
        session_updates = con.execute(
            f"SELECT EXISTS(SELECT 1 FROM sessions WHERE {sess_where})", sess_args
        ).fetchone()[0] == 1
        space_updates = bool(sp_where) and con.execute(
            f"SELECT EXISTS(SELECT 1 FROM spaces WHERE {sp_where})", sp_args
        ).fetchone()[0] == 1
        if not session_updates and not space_updates:
            return out

        data_version = con.execute("PRAGMA data_version").fetchone()[0]
        backup.track_sqlite(
            db_path, con, "database", "workbuddy.db",
            rollback={"mode": "workbuddy_db", "source_uids": list(source_uids),
                      "target_uid": target_uid})
        con.execute("BEGIN IMMEDIATE")
        try:
            if con.execute("PRAGMA data_version").fetchone()[0] != data_version:
                raise RuntimeError("WorkBuddy 会话数据库已被其他进程修改，请重试")
            if space_updates:
                cur = con.execute(
                    f"UPDATE spaces SET user_id = ? WHERE {sp_where}",
                    [target_uid] + sp_args
                )
                out["spaces"] = cur.rowcount or 0
            if session_updates:
                if "space_id" in s_cols and "spaces" in tabs:
                    # 5.12+ 客户端用 JOIN spaces 过滤会话：复用同键目标空间，
                    # 保留目标账号已有空间引用，其余孤儿引用置空（对齐 Cockpit）。
                    target_spaces = {
                        str(r[0]) for r in con.execute(
                            "SELECT id FROM spaces WHERE user_id = ?"
                            + (f" AND {_ACTIVE_DELETED_SQL}" if "deleted_at" in sp_cols else ""),
                            (target_uid,),
                        )
                    }
                    rows = con.execute(
                        f"SELECT id, space_id FROM sessions WHERE {sess_where}", sess_args
                    ).fetchall()
                    for sid, old_space in rows:
                        if old_space is None or str(old_space) in ("", "-1"):
                            new_space = old_space
                        elif space_map and str(old_space) in space_map:
                            new_space = space_map[str(old_space)]
                        elif str(old_space) in target_spaces:
                            new_space = old_space
                        else:
                            new_space = None
                            out["orphan_space_ids"] += 1
                        con.execute(
                            "UPDATE sessions SET user_id = ?, space_id = ? WHERE id = ?",
                            (target_uid, new_space, sid),
                        )
                        out["sessions"] += 1
                else:
                    cur = con.execute(
                        f"UPDATE sessions SET user_id = ? WHERE {sess_where}",
                        [target_uid] + sess_args
                    )
                    out["sessions"] = cur.rowcount or 0
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return out
    finally:
        con.close()


def _remap_legacy_db(db_path: str, source_uids: list[str], target_uid: str,
                     backup: _TransferBackup,
                     selected_by_uid: dict[str, set[str]] | None = None) -> int:
    if not db_path or not os.path.isfile(db_path) or not source_uids:
        return 0
    con = _sqlite_connect(db_path)
    try:
        if not _has_table(con, "ItemTable"):
            return 0
        conditions: list[str] = []
        cond_args: list = []
        for src in source_uids:
            selected = None
            if selected_by_uid is not None and src in selected_by_uid:
                selected = selected_by_uid[src]
                if not selected:
                    continue
            if selected is None:
                conditions.append("json_extract(value, '$.userId') = ?")
                cond_args.append(src)
            else:
                ph_sel = ",".join("?" for _ in sorted(selected))
                conditions.append(
                    f"(json_extract(value, '$.userId') = ? AND json_extract(value, '$.conversationId') IN ({ph_sel}))"
                )
                cond_args.extend([src] + sorted(selected))
        if not conditions:
            return 0
        filt = (
            "key LIKE 'session:%' AND CASE WHEN typeof(value) = 'text' AND json_valid(value) "
            f"THEN ({' OR '.join(conditions)}) ELSE 0 END"
        )
        if con.execute(f"SELECT EXISTS(SELECT 1 FROM ItemTable WHERE {filt})", cond_args).fetchone()[0] != 1:
            return 0
        data_version = con.execute("PRAGMA data_version").fetchone()[0]
        backup.track_sqlite(
            db_path, con, "legacy-database", os.path.basename(db_path),
            rollback={"mode": "legacy_db", "source_uids": list(source_uids),
                      "target_uid": target_uid,
                      "selected_by_uid": ({str(k): sorted(str(v) for v in vals)
                                           for k, vals in selected_by_uid.items()}
                                          if selected_by_uid else None)})
        con.execute("BEGIN IMMEDIATE")
        try:
            if con.execute("PRAGMA data_version").fetchone()[0] != data_version:
                raise RuntimeError("WorkBuddy 旧版会话数据库已被其他进程修改，请重试")
            cur = con.execute(
                f"UPDATE ItemTable SET value = json_set(value, '$.userId', ?) WHERE {filt}",
                [target_uid] + cond_args
            )
            changed = cur.rowcount or 0
            con.execute("COMMIT")
            return changed
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        con.close()


def _remap_codebuddy_catalog(db_path: str, source_uids: list[str], target_uid: str,
                             backup: _TransferBackup,
                             selected_by_uid: dict[str, set[str]] | None = None) -> dict:
    """WorkBuddy Code（Cockpit codebuddy_session_transfer.rs 对齐）Catalog 归属迁移。
    只重映射未删除的会话；已删除记录保持原归属，同时更新版本号让客户端刷新目录。
    selected_by_uid 中指定的来源 UID 只迁移确认可用的会话 ID，且跳过 aux 表。"""
    out = {"conversations": 0, "runtime_sources": 0, "applied_events": 0, "head_revision": 0}
    if not db_path or not os.path.isfile(db_path) or not source_uids:
        return out
    con = _sqlite_connect(db_path)
    try:
        if not _has_table(con, "conversations"):
            return out
        cols = _table_columns(con, "conversations")
        if "user_id" not in cols:
            return out
        active = "(deleted_at IS NULL OR deleted_at < 0)" if "deleted_at" in cols else "1=1"
        aux_tables = [t for t in ("conversation_runtime_sources", "catalog_applied_events")
                      if _has_table(con, t) and "user_id" in _table_columns(con, t)]
        has_meta = _has_table(con, "catalog_metadata") and {"head_revision", "singleton"}.issubset(_table_columns(con, "catalog_metadata"))

        plans: list[dict] = []
        for src in source_uids:
            selected = None
            if selected_by_uid is not None and src in selected_by_uid:
                selected = selected_by_uid[src]
                if not selected:
                    continue
            clauses = ["user_id = ?", "user_id != ?", active]
            params: list = [src, target_uid]
            if selected is not None:
                ph_sel = ",".join("?" for _ in sorted(selected))
                clauses.append(f"id IN ({ph_sel})")
                params.extend(sorted(selected))
            where = " AND ".join(clauses)
            exists = con.execute(f"SELECT EXISTS(SELECT 1 FROM conversations WHERE {where})", params).fetchone()[0] == 1
            if exists:
                plans.append({"src": src, "where": where, "params": params, "selected": selected})
        if not plans:
            return out

        data_version = con.execute("PRAGMA data_version").fetchone()[0]
        backup.track_sqlite(
            db_path, con, "codebuddy-catalog", "codebuddy.db",
            rollback={"mode": "codebuddy_catalog", "source_uids": list(source_uids),
                      "target_uid": target_uid,
                      "selected_by_uid": ({str(k): sorted(str(v) for v in vals)
                                           for k, vals in selected_by_uid.items()}
                                          if selected_by_uid else None)})
        con.execute("BEGIN IMMEDIATE")
        try:
            if con.execute("PRAGMA data_version").fetchone()[0] != data_version:
                raise RuntimeError("WorkBuddy Code 会话数据库已被其他进程修改，请重试")
            sets = ["user_id = ?"]
            if "revision" in cols:
                sets.append("revision = COALESCE(revision, 0) + 1")
            for plan in plans:
                cur = con.execute(
                    f"UPDATE conversations SET {', '.join(sets)} WHERE {plan['where']}",
                    [target_uid] + plan["params"]
                )
                moved = cur.rowcount or 0
                out["conversations"] += moved
                if moved > 0 and plan["selected"] is None:
                    # 部分迁移（selected 非空）没有可靠的会话映射，不能整体搬迁 aux 表
                    for table in aux_tables:
                        cur = con.execute(
                            f"UPDATE {table} SET user_id = ? WHERE user_id = ? AND user_id != ?",
                            [target_uid, plan["src"], target_uid]
                        )
                        key = "runtime_sources" if table == "conversation_runtime_sources" else "applied_events"
                        out[key] += cur.rowcount or 0
            if out["conversations"] > 0 and has_meta:
                cur = con.execute(
                    "UPDATE catalog_metadata SET head_revision = "
                    "MAX(head_revision + 2, COALESCE((SELECT MAX(revision) FROM conversations), 0) + 1) "
                    "WHERE singleton = 1"
                )
                out["head_revision"] = cur.rowcount or 0
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return out
    finally:
        con.close()


def _legacy_vscdb_active_uids(db_path: str) -> list[str]:
    """旧版 codebuddy-sessions.vscdb 中尚未删除的 session:* 的 userId 集合。"""
    if not db_path or not os.path.isfile(db_path):
        return []
    try:
        con = _sqlite_connect(db_path, readonly=True)
        try:
            if not _has_table(con, "ItemTable"):
                return []
            vals: set[str] = set()
            for (raw,) in con.execute("SELECT value FROM ItemTable WHERE key LIKE 'session:%'"):
                try:
                    d = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                if d.get("deletedAt"):
                    continue
                uid = _valid_uid(d.get("userId"))
                if uid:
                    vals.add(uid)
            return sorted(vals)
        finally:
            con.close()
    except Exception:
        return []


def _platform_account_uids(platform: str) -> set[str]:
    try:
        from . import wb
        return {str(a.get("uid") or "") for a in wb.read_accounts(platform)
                if _valid_uid(a.get("uid"))}
    except Exception:
        return set()


# ---------------- 置顶任务同步 ----------------

def _storage_root(config_dir: str) -> str:
    return os.path.join(config_dir, "storage")


def _workbuddy_auth_path(config_dir: str) -> str:
    """桌面端认证文件路径：国际版新版文件名为 workbuddy-desktop-ai.info。"""
    name = ("workbuddy-desktop-ai.info"
            if os.path.basename(os.path.normpath(config_dir)) == ".workbuddy-ai"
            else "workbuddy-desktop.info")
    path = os.path.join(config_dir, "auth", name)
    if os.path.exists(path + ".logged-out") or os.path.exists(path):
        return path
    if name != "workbuddy-desktop.info":
        legacy = os.path.join(config_dir, "auth", "workbuddy-desktop.info")
        if os.path.exists(legacy) or os.path.exists(legacy + ".logged-out"):
            return legacy
    return path


def _account_enterprise_id(config_dir: str, uid: str) -> str:
    """读取本地登录信息中的 enterprise_id，缺省为 personal（对齐 Cockpit account scope）。"""
    auth_file = _workbuddy_auth_path(config_dir)
    if os.path.exists(auth_file + ".logged-out"):
        return "personal"
    info = _read_json_file(auth_file)
    candidates = []
    if isinstance(info, dict):
        candidates.extend([info, info.get("account") if isinstance(info.get("account"), dict) else None])
    snap = _read_json_file(os.path.join(config_dir, "storage", "skeleton", "account-snapshot.json"))
    if isinstance(snap, dict):
        primary = snap.get("primary") if isinstance(snap.get("primary"), dict) else {}
        if not primary.get("uid") or str(primary.get("uid")) == str(uid):
            candidates.append(primary)
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        if obj.get("uid") and str(obj.get("uid")) != str(uid):
            continue
        for key in ("enterpriseId", "enterprise_id"):
            val = obj.get(key)
            if isinstance(val, str):
                safe = _safe_component(val)
                if safe and safe != "personal":
                    return safe
    return "personal"


def _pin_paths_for_uid(config_dir: str, uid: str, enterprise_id: str | None = None) -> list[str]:
    """按精确 enterprise_id（默认 personal）返回置顶项文件路径，不再 glob 其它组织目录。"""
    uid = _valid_uid(uid)
    if not uid:
        return []
    ent = _safe_component(enterprise_id or "personal") or "personal"
    storage = _storage_root(config_dir)
    account = os.path.join(storage, f"user-{uid}-{ent}")
    legacy = os.path.join(storage, f"user-{uid}")
    return [
        os.path.join(account, "global", "conversations.json"),
        os.path.join(account, "conversations.json"),
        os.path.join(legacy, "conversations.json"),
    ]


def _read_pin_namespace(path: str) -> dict:
    _reject_symlink(path)
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        value = json.load(fh)
    if not isinstance(value, dict):
        raise RuntimeError(f"WorkBuddy 置顶任务文件结构无效: {path}")
    pinned = value.get("pinned")
    if pinned is not None and not isinstance(pinned, list):
        raise RuntimeError(f"WorkBuddy 置顶任务字段不是列表: {path}")
    return value


def _pin_id(item) -> str:
    if isinstance(item, dict):
        return str(item.get("id") or "")
    return ""


def _transfer_local_pins(config_dir: str, db_path: str, source_uids: list[str],
                         target_uid: str, backup: _TransferBackup,
                         source_enterprises: dict[str, str] | None = None,
                         target_enterprise_id: str = "") -> int:
    source_pins: list[dict] = []
    for src in source_uids:
        src_ent = _safe_component((source_enterprises or {}).get(src))
        if not src_ent:
            src_ent = _account_enterprise_id(config_dir, src)
        for p in _pin_paths_for_uid(config_dir, src, src_ent):
            if not os.path.isfile(p):
                continue
            ns = _read_pin_namespace(p)
            source_pins.extend([x for x in (ns.get("pinned") or []) if isinstance(x, dict)])
    if not source_pins or not os.path.isfile(db_path):
        return 0
    local_ids: set[str] = set()
    con = _sqlite_connect(db_path, readonly=True)
    try:
        if _has_table(con, "sessions"):
            cols = _table_columns(con, "sessions")
            where = "user_id = ?"
            if "deleted_at" in cols:
                where += f" AND {_ACTIVE_DELETED_SQL}"
            if "transport" in cols:
                where += " AND transport = 'local'"
            local_ids = {str(r[0]) for r in con.execute(f"SELECT id FROM sessions WHERE {where}", (target_uid,))}
    finally:
        con.close()
    source_pins = [x for x in source_pins if _pin_id(x) and _pin_id(x) in local_ids]
    if not source_pins:
        return 0

    target_ent = _safe_component(target_enterprise_id)
    if not target_ent:
        target_ent = _account_enterprise_id(config_dir, target_uid)
    target_paths = _pin_paths_for_uid(config_dir, target_uid, target_ent)
    primary = target_paths[0] if target_paths else os.path.join(
        _storage_root(config_dir), f"user-{target_uid}-{target_ent or 'personal'}", "global", "conversations.json"
    )
    namespace = _read_pin_namespace(primary)
    pins = [x for x in (namespace.get("pinned") or []) if isinstance(x, dict)]
    seen = {_pin_id(x) for x in pins if _pin_id(x)}
    for p in target_paths[1:]:
        if not os.path.isfile(p):
            continue
        try:
            ns = _read_pin_namespace(p)
        except Exception:
            continue
        for item in ns.get("pinned") or []:
            if not isinstance(item, dict):
                continue
            pid = _pin_id(item)
            if pid and pid not in seen:
                pins.append(item)
                seen.add(pid)
    target_count = len(pins)
    for item in source_pins:
        pid = _pin_id(item)
        if pid and pid not in seen:
            pins.append(item)
            seen.add(pid)
    added = len(pins) - target_count
    if added <= 0:
        return 0
    namespace["pinned"] = pins
    if os.path.isfile(primary):
        backup.backup_file(primary, "pins", "conversations.json")
    else:
        backup.track_file(primary)
    _write_json_atomic(primary, namespace)
    return added


# ---------------- 旧版快照合并 ----------------

def _merge_sidebar_snapshot(src_path: str, dst_path: str,
                            backup: _TransferBackup | None = None,
                            backup_prefix: tuple | None = None) -> bool:
    src = _read_json_file(src_path)
    if not isinstance(src, dict) or not isinstance(src.get("items"), list) or not src.get("items"):
        return False
    dst = _read_json_file(dst_path)
    dst_items = dst.get("items") if isinstance(dst, dict) and isinstance(dst.get("items"), list) else []
    merged_q: dict[str, dict] = {}
    order: list[str] = []

    def stamp(it):
        try:
            return max(int(it.get("lastActivityAt") or 0), int(it.get("updatedAt") or 0), 0)
        except Exception:
            return 0

    for it in list(dst_items) + list(src.get("items") or []):
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "")
        if not sid:
            continue
        if sid not in merged_q:
            merged_q[sid] = it
            order.append(sid)
        elif stamp(it) > stamp(merged_q[sid]):
            merged_q[sid] = it
    if not order:
        return False
    order.sort(key=lambda sid: stamp(merged_q[sid]), reverse=True)
    version = (dst or {}).get("version") if isinstance(dst, dict) and (dst or {}).get("version") else src.get("version", 3)
    items = [merged_q[sid] for sid in order]
    if isinstance(dst, dict) and dst.get("version") == version and dst.get("items") == items:
        # 内容未变化时不重写、不刷新 savedAt，也不产生备份
        return False
    out = {
        "version": version,
        "savedAt": int(time.time() * 1000),
        "items": items,
    }
    try:
        _reject_symlink(dst_path)
        prefix = backup_prefix or ("snapshots",)
        if backup is not None:
            if os.path.isfile(dst_path):
                backup.backup_file(dst_path, *prefix, "sidebar-list-snapshot.json")
            else:
                backup.track_file(dst_path)
        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
        _write_json_atomic(dst_path, out)
        return True
    except Exception:
        return False


def _merge_uid_snapshot_files(base: str, src_uid: str, dst_uid: str,
                              backup: _TransferBackup | None = None) -> bool:
    if not src_uid or not dst_uid or src_uid == dst_uid:
        return False
    src_dir = os.path.join(base, src_uid)
    dst_dir = os.path.join(base, dst_uid)
    if not os.path.isdir(src_dir):
        return False
    changed = False
    prefix = ("snapshots", src_uid, dst_uid)
    src_snap = os.path.join(src_dir, "sidebar-list-snapshot.json")
    dst_snap = os.path.join(dst_dir, "sidebar-list-snapshot.json")
    if os.path.isfile(src_snap) and _merge_sidebar_snapshot(src_snap, dst_snap, backup, prefix):
        changed = True
    src_route = os.path.join(src_dir, "startup-route.json")
    dst_route = os.path.join(dst_dir, "startup-route.json")
    if os.path.isfile(src_route) and (not os.path.isfile(dst_route) or os.path.getmtime(src_route) > os.path.getmtime(dst_route)):
        try:
            _reject_symlink(dst_route)
            if backup is not None:
                if os.path.isfile(dst_route):
                    backup.backup_file(dst_route, *prefix, "startup-route.json")
                else:
                    backup.track_file(dst_route)
            os.makedirs(dst_dir, exist_ok=True)
            shutil.copy2(src_route, dst_route)
            changed = True
        except Exception:
            pass
    return changed


# ---------------- 账号识别与元数据 ----------------


def _workbuddy_config_dir(home: str, platform: str = "workbuddy") -> str:
    return os.path.join(home, ".workbuddy-ai" if platform == "workbuddy_ai" else ".workbuddy")


def _current_workbuddy_like_uid(config_dir: str) -> str:
    """从 WorkBuddy / WorkBuddy 国际版配置目录读取当前登录 uid（只读 uid，不读取/输出凭据）。"""
    auth_file = _workbuddy_auth_path(config_dir)
    # .logged-out 表示客户端已登出/凭据失效，此时不能再用快照或目录名兜底猜当前账号
    if os.path.exists(auth_file + ".logged-out"):
        return ""
    try:
        from . import wb
        platform = ("workbuddy_ai"
                    if os.path.basename(os.path.normpath(config_dir)) == ".workbuddy-ai"
                    else "workbuddy")
        uid = _valid_uid(wb._read_shared_auth_uid(auth_file, platform=platform))
        if uid:
            return uid
    except Exception:
        pass
    snap = _read_json_file(os.path.join(config_dir, "storage", "skeleton", "account-snapshot.json"))
    if isinstance(snap, dict):
        primary = snap.get("primary") if isinstance(snap.get("primary"), dict) else {}
        uid = _valid_uid(primary.get("uid"))
        if uid:
            return uid
    try:
        cands = []
        for n in os.listdir(config_dir):
            if not _valid_uid(n):
                continue
            p = os.path.join(config_dir, n, "sidebar-list-snapshot.json")
            if os.path.isfile(p):
                cands.append((os.path.getmtime(p), n))
        if cands:
            cands.sort(reverse=True)
            return _valid_uid(cands[0][1])
    except OSError:
        pass
    return ""


def _cockpit_current_account_id(platform: str) -> str:
    """Cockpit 记录的当前账号 ID（只读 provider_current_accounts.sqlite）。"""
    db = os.path.join(_home(), ".cockpit_tools", "provider_current_accounts.sqlite")
    if not os.path.isfile(db):
        return ""
    try:
        from . import ospaths
        con = ospaths.sqlite_connect_ro(db, timeout=2)
        try:
            row = con.execute("SELECT account_id FROM current_refs WHERE platform=?", (platform,)).fetchone()
            return str(row[0] or "") if row else ""
        finally:
            con.close()
    except Exception:
        return ""


def _current_cockpit_uid(platform: str) -> str:
    aid = _cockpit_current_account_id(platform)
    if not aid:
        return ""
    try:
        from . import wb
        for a in wb.read_accounts(platform):
            if str(a.get("id") or "") == aid:
                uid = _valid_uid(a.get("uid"))
                if uid:
                    return uid
    except Exception:
        pass
    return ""


def _current_local_account_switched_uid(platform: str) -> str:
    """回退到官方客户端本地共享登录文件里最近更新的账号 uid（不读取 Cockpit）。"""
    try:
        from . import wb
        return _valid_uid(wb.local_client_uid(platform))
    except Exception:
        return ""


def _codebuddy_state_db_path(platform: str, home: str) -> str:
    support = _support_dir(home)
    app_dir = "CodeBuddy CN" if platform == "codebuddy_cn" else "CodeBuddy"
    return os.path.join(support, app_dir, "User", "globalStorage", "state.vscdb")


def _current_codebuddy_fingerprint_uid(platform: str, home: str) -> str:
    """从 WorkBuddy Code 的全局 state.vscdb 中读取设备指纹尾部的当前登录 uid（非凭据字段）。"""
    db = _codebuddy_state_db_path(platform, home)
    if not os.path.isfile(db):
        return ""
    try:
        from . import ospaths
        con = ospaths.sqlite_connect_ro(db, timeout=2)
        try:
            row = con.execute(
                "SELECT value FROM ItemTable WHERE key='genie.auth.deviceReportFingerprint'"
            ).fetchone()
        finally:
            con.close()
        if row and row[0]:
            text = str(row[0])
            # 指纹格式为 "<hash>\x1f<设备名>\x1f<uid>\x1f"，优先取明确字段，再回退最后一个 UUID
            for part in reversed(re.split(r"[\x1f\x00]+", text)):
                key = _valid_uid(part.strip())
                if key and _UUID_RE.match(key):
                    return key
            ids = re.findall(
                r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                text,
            )
            if ids:
                return _valid_uid(ids[-1])
    except Exception:
        pass
    return ""


def _codebuddy_state_mtime(platform: str, home: str) -> float:
    db = _codebuddy_state_db_path(platform, home)
    latest = 0.0
    for p in (db, db + "-wal"):
        try:
            if os.path.isfile(p):
                latest = max(latest, os.path.getmtime(p))
        except OSError:
            continue
    return latest


_RUNNING_PROC_CACHE: dict = {"at": 0.0, "out": set()}


def _codebuddy_running_platforms(home: str) -> set[str]:
    """检测 WorkBuddy Code 国内版 / 国际版客户端是否正在运行（两者共用同一会话目录）。"""
    now = time.time()
    if now - float(_RUNNING_PROC_CACHE.get("at") or 0) < 10.0:
        return set(_RUNNING_PROC_CACHE.get("out") or set())
    out: set[str] = set()
    try:
        from . import sessions as _sessions
        low = _sessions._process_command_lines()
    except Exception:
        return out
    if not low:
        return out
    if os.name == "nt":
        if ("workbuddy code cn.exe" in low or "codebuddy cn.exe" in low
                or "\\workbuddy code cn\\" in low):
            out.add("codebuddy_cn")
        if "workbuddy code.exe" in low or "codebuddy.exe" in low:
            out.add("codebuddy")
    else:
        if ("workbuddy code cn.app/" in low or "codebuddy cn.app/" in low
                or "/application support/codebuddy cn" in low):
            out.add("codebuddy_cn")
        if ("/applications/codebuddy.app/" in low or "/applications/workbuddy code.app/" in low
                or "/application support/codebuddy/" in low):
            out.add("codebuddy")
    _RUNNING_PROC_CACHE.update({"at": now, "out": set(out)})
    return out


def codebuddy_catalog_owner(home: str | None = None) -> str:
    """返回当前应拥有共享 WorkBuddy Code 会话目录（~/.codebuddy）的平台。

    国内版与国际版各自维护 state.vscdb，但共用 ~/.codebuddy/codebuddy.db 与
    CodeBuddyExtension/Data。若让两边各自按自己的“当前账号”同步，旧客户端残留的
    账号会把另一客户端刚切换过来的会话改写到错误 UID，导致会话在客户端和本工具中
    都看不到。这里按“正在运行的客户端优先 + state.vscdb 最近活跃”确定唯一归属。
    """
    h = home or _home()
    running = _codebuddy_running_platforms(h)
    if running == {"codebuddy_cn"}:
        return "codebuddy_cn"
    if running == {"codebuddy"}:
        return "codebuddy"
    mt_cn = _codebuddy_state_mtime("codebuddy_cn", h)
    mt_intl = _codebuddy_state_mtime("codebuddy", h)
    if mt_cn <= 0 and mt_intl <= 0:
        return ""
    if mt_cn >= mt_intl:
        return "codebuddy_cn"
    return "codebuddy"


def current_account_uid(platform: str) -> str:
    """读取指定平台当前登录账号 uid（供切换账号后的自动同步判断来源/目标）。"""
    home = _home()
    if platform in ("workbuddy", "workbuddy_ai"):
        uid = _current_workbuddy_like_uid(_workbuddy_config_dir(home, platform))
        if uid:
            return uid
        return _current_local_account_switched_uid(platform)
    if platform in ("codebuddy_cn", "codebuddy"):
        # 只读取 WorkBuddy Code 官方客户端本地状态：state.vscdb 指纹优先，其次共享登录文件。
        fp_uid = _current_codebuddy_fingerprint_uid(platform, home)
        if fp_uid:
            return fp_uid
        return _current_local_account_switched_uid(platform)
    return ""


def current_workbuddy_uid() -> str:
    """兼容旧调用：返回 WorkBuddy 国内版当前登录账号 uid。"""
    return current_account_uid("workbuddy")


def _sync_meta_load() -> dict:
    default = {"enabled": True, "last_uid": "", "last_sync": None, "platforms": {}}
    try:
        from . import store
        conn = store.connect()
        try:
            raw = store.meta_get(conn, SYNC_META_KEY)
        finally:
            conn.close()
        if raw:
            d = json.loads(raw)
            if isinstance(d, dict):
                default.update(d)
    except Exception:
        pass
    from . import wb as _wb
    default["enabled"] = _wb._as_bool(default.get("enabled"), True)
    plats = default.get("platforms") if isinstance(default.get("platforms"), dict) else {}
    if not isinstance(plats.get("workbuddy"), dict):
        plats["workbuddy"] = {
            "last_uid": _valid_uid(default.get("last_uid")),
            "last_sync": default.get("last_sync"),
        }
    for plat in SYNC_PLATFORMS:
        cur = plats.get(plat) if isinstance(plats.get(plat), dict) else {}
        plats[plat] = {
            "last_uid": _valid_uid(cur.get("last_uid")),
            "last_sync": cur.get("last_sync"),
        }
    default["platforms"] = plats
    default["last_uid"] = plats["workbuddy"]["last_uid"]
    default["last_sync"] = plats["workbuddy"]["last_sync"]
    return default


def _sync_meta_save(d: dict) -> None:
    try:
        plats = d.get("platforms") if isinstance(d.get("platforms"), dict) else {}
        wb_meta = plats.get("workbuddy") if isinstance(plats.get("workbuddy"), dict) else {}
        d["last_uid"] = _valid_uid(wb_meta.get("last_uid"))
        d["last_sync"] = wb_meta.get("last_sync")
        from . import store
        conn = store.connect()
        try:
            store.meta_set(conn, SYNC_META_KEY, json.dumps(d, ensure_ascii=False))
        finally:
            conn.close()
    except Exception:
        pass


def _active_foreign_uids(db: str, cur: str) -> list[str]:
    """当前账号之外、仍有未删除本地会话的 uid（新版 deleted_at=-1 也视为未删除）。"""
    if not db or not os.path.isfile(db) or not cur:
        return []
    try:
        con = _sqlite_connect(db, readonly=True)
        try:
            if not _has_table(con, "sessions"):
                return []
            cols = _table_columns(con, "sessions")
            where = "user_id IS NOT NULL AND user_id != '' AND user_id != ?"
            if "deleted_at" in cols:
                where += f" AND {_ACTIVE_DELETED_SQL}"
            if "transport" in cols:
                where += " AND transport = 'local'"
            vals = [str(r[0]) for r in con.execute(
                f"SELECT DISTINCT user_id FROM sessions WHERE {where}", (cur,)
            )]
            return sorted(u for u in vals if _valid_uid(u))
        finally:
            con.close()
    except Exception:
        return []


def _workbuddy_paths(home: str, platform: str = "workbuddy") -> tuple[str, str, str]:
    config_dir = _workbuddy_config_dir(home, platform)
    db_path = os.path.join(config_dir, "workbuddy.db")
    support = _support_dir(home)
    return config_dir, db_path, support


def _workbuddy_legacy_db_candidates(home: str, platform: str, config_dir: str) -> list[str]:
    support = _support_dir(home)
    if platform == "workbuddy_ai":
        return [
            os.path.join(support, "WorkBuddy AI", _LEGACY_VSCDB_NAME),
            os.path.join(config_dir, _LEGACY_VSCDB_NAME),
        ]
    return [
        os.path.join(support, "WorkBuddy", _LEGACY_VSCDB_NAME),
        os.path.join(config_dir, _LEGACY_VSCDB_NAME),
    ]


def _codebuddy_catalog_db_path(home: str) -> str:
    """WorkBuddy Code 5.0+ Catalog（对齐 Cockpit codebuddy_catalog_db_path）。"""
    cfg_dir = os.environ.get("CODEBUDDY_CONFIG_DIR")
    if cfg_dir:
        return os.path.join(os.path.expanduser(cfg_dir), "codebuddy.db")
    return os.path.join(home, ".codebuddy", "codebuddy.db")


def _codebuddy_user_data_dir(home: str, platform: str) -> str:
    support = _support_dir(home)
    return os.path.join(support, "CodeBuddy CN" if platform == "codebuddy_cn" else "CodeBuddy")


def _codebuddy_legacy_dbs(home: str, platform: str) -> list[str]:
    """按 Cockpit 口径返回第一个存在的旧版 vscdb（避免多份同名数据库共用同一备份名）。"""
    user_data = _codebuddy_user_data_dir(home, platform)
    candidates = [os.path.join(user_data, _LEGACY_VSCDB_NAME)]
    cfg_dir = os.environ.get("CODEBUDDY_CONFIG_DIR") or os.path.join(home, ".codebuddy")
    candidates.append(os.path.join(os.path.expanduser(cfg_dir), _LEGACY_VSCDB_NAME))
    if platform == "codebuddy_cn":
        candidates.append(os.path.join(home, ".codebuddycn", _LEGACY_VSCDB_NAME))
    seen = set()
    for p in candidates:
        if p and p not in seen and os.path.isfile(p):
            return [p]
        if p:
            seen.add(p)
    return []


def _codebuddy_extension_data_dir(home: str) -> str:
    return os.path.join(_shared_dir(home), "CodeBuddyExtension", "Data")


def _codebuddy_active_catalog_uids(db_path: str, target_uid: str) -> list[str]:
    if not db_path or not os.path.isfile(db_path) or not target_uid:
        return []
    try:
        con = _sqlite_connect(db_path, readonly=True)
        try:
            if not _has_table(con, "conversations"):
                return []
            cols = _table_columns(con, "conversations")
            if "user_id" not in cols:
                return []
            active = "(deleted_at IS NULL OR deleted_at < 0)" if "deleted_at" in cols else "1=1"
            vals = [str(r[0]) for r in con.execute(
                f"SELECT DISTINCT user_id FROM conversations WHERE user_id IS NOT NULL AND user_id != '' "
                f"AND user_id != ? AND {active}", (target_uid,)
            )]
            return sorted(u for u in vals if _valid_uid(u))
        finally:
            con.close()
    except Exception:
        return []


def _candidate_source_uids(platform: str, target: str, prev: str, home: str) -> list[str]:
    """收集应当迁移到 target 的来源 uid。
    - WorkBuddy 系列：workbuddy.db 中未删除的本地异地会话 + 旧版 vscdb + 上次记录 uid；
    - WorkBuddy Code 系列：共享 Catalog 中属于本平台账号的异地未删除会话 + 旧版 vscdb + 上次记录 uid。
      国际版与国内版通过各自账号 UID 集合排除对方会话，避免互相串号。"""
    if not target:
        return []
    src: set[str] = set()
    if platform in ("workbuddy", "workbuddy_ai"):
        if prev and prev != target:
            src.add(prev)
        config_dir, db_path, _ = _workbuddy_paths(home, platform)
        src.update(_active_foreign_uids(db_path, target))
        for vsc in _workbuddy_legacy_db_candidates(home, platform, config_dir):
            src.update(u for u in _legacy_vscdb_active_uids(vsc) if u != target)
        return sorted(src)

    cn_uids = _platform_account_uids("codebuddy_cn")
    intl_uids = _platform_account_uids("codebuddy")
    catalog = _codebuddy_catalog_db_path(home)
    legacy_uids: set[str] = set()
    for dbp in _codebuddy_legacy_dbs(home, platform):
        legacy_uids.update(_legacy_vscdb_active_uids(dbp))
    catalog_uids = set(_codebuddy_active_catalog_uids(catalog, target))

    # 国内版与国际版共用同一 Catalog，必须严格按各自账号 UID 集合划定来源；
    # 不再把“未知 UID”当成可迁移来源，避免一边的账号/会话被另一边误抢。
    if platform == "codebuddy_cn":
        intl_only = intl_uids - cn_uids
        allowed = set(cn_uids)
        if prev and prev != target and prev not in intl_only:
            allowed.add(prev)
        src.update(u for u in catalog_uids if u in allowed)
        src.update(u for u in legacy_uids if u != target and u in allowed)
    else:  # codebuddy（WorkBuddy Code 国际版）
        # 只迁移国际版独有账号；同时出现在国内版账号集合里的 UID 归属国内版，
        # 避免共享登录文件让国际版把国内版当前账号的会话再次抢走。
        # 上次记录 UID（prev）也需过滤，防止历史错误 last_uid 把国内版账号会话再次拉走。
        allowed = set(intl_uids) - set(cn_uids)
        if prev and prev != target and prev not in cn_uids:
            allowed.add(prev)
        src.update(u for u in catalog_uids if u in allowed)
        src.update(u for u in legacy_uids if u != target and u in allowed)
    src.discard(target)
    return sorted(src)


def _sync_status_from_meta(platform: str, meta: dict, cur: str = "", enabled: bool | None = None,
                           pending: bool = False, pending_count: int = 0) -> dict:
    pmeta = (meta.get("platforms") or {}).get(platform) if isinstance(meta.get("platforms"), dict) else {}
    pmeta = pmeta if isinstance(pmeta, dict) else {}
    return {
        "ok": True,
        "platform": platform,
        "enabled": bool(meta.get("enabled", True)) if enabled is None else bool(enabled),
        "current_uid": _valid_uid(cur) or "",
        "last_uid": _valid_uid(pmeta.get("last_uid")) or "",
        "last_sync": pmeta.get("last_sync"),
        "pending": bool(pending),
        "pending_sessions": int(pending_count or 0),
    }


def _empty_sync_result(platform: str, enabled: bool, target: str, meta: dict, reason: str) -> dict:
    st = _sync_status_from_meta(platform, meta, target, enabled=enabled)
    return {
        **st,
        "ok": True,
        "changed": False,
        "from": [],
        "to": target,
        "current_uid": target,
        "last_uid": target,
        "reason": reason,
        "moved": {},
        "moved_total": 0,
        "history": {"added": 0, "replaced": 0, "workspaces": 0},
        "backup": "",
    }


def _explicit_sources(target: str, prev: str, source_uids: list[str] | None) -> list[str]:
    """对齐 Cockpit：切号会话迁移只合并“上一个来源账号 → 目标账号”。"""
    raw = source_uids if source_uids is not None else ([prev] if prev else [])
    out: list[str] = []
    for uid in raw:
        valid = _valid_uid(uid)
        if valid and valid != target and valid not in out:
            out.append(valid)
    return out


def _sync_workbuddy_like_locked(platform: str, target: str, reason: str, enabled: bool,
                                meta: dict, prev: str, home: str,
                                target_enterprise_id: str = "",
                                source_enterprise_id: str = "",
                                source_uids: list[str] | None = None,
                                config_dir: str | None = None) -> dict:
    runtime_override = bool(config_dir)
    if runtime_override:
        config_dir = os.path.abspath(os.path.expanduser(str(config_dir)))
        db_path = os.path.join(config_dir, "workbuddy.db")
    else:
        config_dir, db_path, _ = _workbuddy_paths(home, platform)
    sources = _explicit_sources(target, prev, source_uids)
    if not sources:
        changed_meta = prev != target
        if changed_meta:
            meta["platforms"][platform]["last_uid"] = target
            _sync_meta_save(meta)
        return _empty_sync_result(platform, enabled, target, meta, reason)

    shared_backup = _active_backup()
    backup = shared_backup or _TransferBackup(
        reason, namespace="wb" if platform == "workbuddy" else "wba")
    history = {"added": 0, "replaced": 0, "workspaces": 0}
    try:
        # WorkBuddy 国内版：先同步正文文件，再改索引；国际版无本地 extension 正文目录
        if platform == "workbuddy":
            for src in sources:
                for label, ext_root in _select_extension_data_roots(home, src):
                    rep = _sync_history_between_accounts(ext_root, src, target, backup, label)
                    history["added"] += rep["added"]
                    history["replaced"] += rep["replaced"]
                    history["workspaces"] += rep["workspaces"]

        db_rep = _remap_workbuddy_db(db_path, sources, target, backup)

        legacy_db = ""
        if runtime_override:
            legacy_candidates = [
                os.path.join(config_dir, "app", _LEGACY_VSCDB_NAME),
                os.path.join(config_dir, _LEGACY_VSCDB_NAME),
            ]
        else:
            legacy_candidates = _workbuddy_legacy_db_candidates(home, platform, config_dir)
        for cand in legacy_candidates:
            if os.path.isfile(cand):
                legacy_db = cand
                break
        legacy_changed = _remap_legacy_db(legacy_db, sources, target, backup)

        pins_added = 0
        pin_error = ""
        try:
            source_enterprises: dict[str, str] = {}
            known_source = _valid_uid(prev)
            known_source_ent = _safe_component(source_enterprise_id)
            if known_source and known_source_ent:
                source_enterprises[known_source] = known_source_ent
            pins_added = _transfer_local_pins(
                config_dir, db_path, sources, target, backup,
                source_enterprises=source_enterprises,
                target_enterprise_id=target_enterprise_id)
        except Exception as exc:
            pin_error = str(exc)

        snap_merged = 0
        base = config_dir
        for src in sources:
            try:
                if _merge_uid_snapshot_files(base, src, target, backup):
                    snap_merged += 1
            except Exception:
                pass
    except Exception as exc:
        # 自动回滚已改写的会话文件/数据库/Catalog，保留备份供排查
        rollback_pending = shared_backup is not None
        rollback_ok = (not rollback_pending) and backup.rollback()
        err = f"会话同步失败：{exc}"
        if not rollback_ok and not rollback_pending:
            err += f"；回滚失败：{'；'.join(backup.rollback_errors[:2])}"
        return {"ok": False, "enabled": enabled, "platform": platform, "error": err,
                "target": target, "current_uid": target, "sources": sources, "from": sources,
                "reason": reason, "rolled_back": rollback_ok,
                "rollback_pending": rollback_pending,
                "backup": backup.path()}

    moved = {
        "sessions": db_rep.get("sessions", 0),
        "spaces": db_rep.get("spaces", 0),
        "legacy_sessions": legacy_changed,
        "history_added": history["added"],
        "history_replaced": history["replaced"],
        "pins_added": pins_added,
        "snapshot_merged": snap_merged,
    }
    # 数据库行与正文历史属于同一批会话，取较大值避免重复累计
    session_total = max(int(moved["sessions"] or 0),
                        int(moved["history_added"] or 0) + int(moved["history_replaced"] or 0))
    total = (session_total + int(moved["spaces"] or 0) + int(moved["legacy_sessions"] or 0)
             + int(moved["pins_added"] or 0) + int(moved["snapshot_merged"] or 0))
    backup_path = backup.path()
    last_sync = {
        "at": int(time.time()),
        "at_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "from": sources,
        "to": target,
        "reason": reason,
        "moved": moved,
        "moved_total": total,
        "orphan_space_ids": db_rep.get("orphan_space_ids", 0),
        "history": history,
        "pins_added": pins_added,
        "pin_error": pin_error,
        "legacy_sessions": legacy_changed,
        "snapshot_merged": snap_merged,
        "backup": backup_path,
    }
    pmeta = meta["platforms"].setdefault(platform, {})
    pmeta["last_uid"] = target
    pmeta["last_sync"] = last_sync
    _sync_meta_save(meta)
    if shared_backup is None:
        backup.commit()
    if backup_path and shared_backup is None:
        try:
            from .backup_retention import prune_session_backups
            prune_session_backups()
        except Exception:
            pass
    return {"ok": True, "enabled": enabled, "changed": total > 0, "platform": platform,
            "from": sources, "to": target, "current_uid": target, "last_uid": target, "reason": reason,
            "moved": moved, "moved_total": total, "snapshot_merged": snap_merged,
            "history": history, "pins_added": pins_added, "pin_error": pin_error,
            "legacy_sessions": legacy_changed, "orphan_space_ids": db_rep.get("orphan_space_ids", 0),
            "backup": backup_path, "last_sync": last_sync,
            "pending": False, "pending_sessions": 0}


def _sync_codebuddy_locked(platform: str, target: str, reason: str, enabled: bool,
                           meta: dict, prev: str, home: str,
                           source_uids: list[str] | None = None,
                           user_data_dir: str | None = None) -> dict:
    catalog = _codebuddy_catalog_db_path(home)
    sources = _explicit_sources(target, prev, source_uids)
    if not sources:
        if prev != target:
            meta["platforms"][platform]["last_uid"] = target
            _sync_meta_save(meta)
        return _empty_sync_result(platform, enabled, target, meta, reason)

    shared_backup = _active_backup()
    backup = shared_backup or _TransferBackup(
        reason, namespace="cb-cn" if platform == "codebuddy_cn" else "cb-intl")
    history = {"added": 0, "replaced": 0, "workspaces": 0}
    try:
        ext_dir = _codebuddy_extension_data_dir(home)
        selected_by_uid: dict[str, set[str]] = {}
        for src in sources:
            available: set[str] = set()
            rep = _sync_history_between_accounts(
                ext_dir, src, target, backup, "codebuddy-extension",
                allow_empty=True, available=available)
            history["added"] += rep["added"]
            history["replaced"] += rep["replaced"]
            history["workspaces"] += rep["workspaces"]
            if rep.get("skipped_empty_index_workspaces"):
                # 有工作区因零字节索引被跳过时，只迁移确认可用的会话
                selected_by_uid[src] = available

        selection = selected_by_uid or None
        catalog_rep = _remap_codebuddy_catalog(catalog, sources, target, backup,
                                               selected_by_uid=selection)
        legacy_changed = 0
        if user_data_dir:
            legacy_dbs = [os.path.join(
                os.path.abspath(os.path.expanduser(str(user_data_dir))),
                _LEGACY_VSCDB_NAME)]
            legacy_dbs = [p for p in legacy_dbs if os.path.isfile(p)]
        else:
            legacy_dbs = _codebuddy_legacy_dbs(home, platform)
        for dbp in legacy_dbs:
            legacy_changed += _remap_legacy_db(dbp, sources, target, backup,
                                               selected_by_uid=selection)
    except Exception as exc:
        # 自动回滚已改写的会话文件/数据库/Catalog，保留备份供排查
        rollback_pending = shared_backup is not None
        rollback_ok = (not rollback_pending) and backup.rollback()
        err = f"会话同步失败：{exc}"
        if not rollback_ok and not rollback_pending:
            err += f"；回滚失败：{'；'.join(backup.rollback_errors[:2])}"
        return {"ok": False, "enabled": enabled, "platform": platform, "error": err,
                "target": target, "current_uid": target, "sources": sources, "from": sources,
                "reason": reason, "rolled_back": rollback_ok,
                "rollback_pending": rollback_pending,
                "backup": backup.path()}

    moved = {
        "conversations": catalog_rep.get("conversations", 0),
        "catalog_runtime_sources": catalog_rep.get("runtime_sources", 0),
        "catalog_applied_events": catalog_rep.get("applied_events", 0),
        "legacy_sessions": legacy_changed,
        "history_added": history["added"],
        "history_replaced": history["replaced"],
        "extension_workspaces": history["workspaces"],
    }
    # moved_total 统计去重后的会话迁移数量：Catalog 行与 extension 正文同一会话不重复计算
    session_total = max(int(moved["conversations"] or 0),
                        int(moved["history_added"] or 0) + int(moved["history_replaced"] or 0))
    total = session_total + int(moved["legacy_sessions"] or 0)
    backup_path = backup.path()
    last_sync = {
        "at": int(time.time()),
        "at_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "from": sources,
        "to": target,
        "reason": reason,
        "moved": moved,
        "moved_total": total,
        "history": history,
        "conversations": catalog_rep.get("conversations", 0),
        "legacy_sessions": legacy_changed,
        "catalog_head_revision_updated": bool(catalog_rep.get("head_revision")),
        "backup": backup_path,
    }
    pmeta = meta["platforms"].setdefault(platform, {})
    pmeta["last_uid"] = target
    pmeta["last_sync"] = last_sync
    _sync_meta_save(meta)
    if shared_backup is None:
        backup.commit()
    if backup_path and shared_backup is None:
        try:
            from .backup_retention import prune_session_backups
            prune_session_backups()
        except Exception:
            pass
    return {"ok": True, "enabled": enabled, "changed": total > 0, "platform": platform,
            "from": sources, "to": target, "current_uid": target, "last_uid": target, "reason": reason,
            "moved": moved, "moved_total": total, "history": history,
            "conversations": catalog_rep.get("conversations", 0),
            "legacy_sessions": legacy_changed, "backup": backup_path, "last_sync": last_sync,
            "pending": False, "pending_sessions": 0}


def _sync_family_platform(platform: str, target_uid: str = "", reason: str = "account_switch",
                          force: bool = False, target_enterprise_id: str = "",
                          source_enterprise_id: str = "",
                          source_uids: list[str] | None = None,
                          config_dir: str | None = None,
                          user_data_dir: str | None = None) -> dict:
    if platform not in SYNC_PLATFORMS:
        return {"ok": False, "error": "不支持的同步平台"}
    with _SYNC_LOCK:
        meta = _sync_meta_load()
        enabled = bool(meta.get("enabled", True))
        cur = current_account_uid(platform)
        prev_meta = _valid_uid(meta["platforms"][platform].get("last_uid"))
        explicit = source_uids is not None
        if not force and not enabled:
            return {"ok": True, "enabled": False, "platform": platform, "skipped": "disabled",
                    "current_uid": cur, "last_uid": prev_meta}
        switched = bool(prev_meta and cur and prev_meta != cur)
        if platform in ("codebuddy_cn", "codebuddy"):
            owner = codebuddy_catalog_owner(_home())
            # 检测到该平台本身发生切号（或显式切号同步）时优先放行；否则共享目录属于另一客户端时跳过。
            if owner and owner != platform and not switched and not explicit:
                return {"ok": True, "enabled": enabled, "platform": platform,
                        "skipped": "catalog_owner_other", "catalog_owner": owner,
                        "current_uid": cur, "last_uid": prev_meta,
                        "message": f"当前共享会话目录由 {SYNC_PLATFORM_LABELS.get(owner, owner)} 客户端使用，已跳过同步"}
        target = _valid_uid(target_uid) or cur
        if not target:
            return {"ok": False, "enabled": enabled, "platform": platform, "skipped": "no_current_account",
                    "error": f"未检测到 {SYNC_PLATFORM_LABELS.get(platform, platform)} 当前登录账号"}
        prev = _valid_uid(meta["platforms"][platform].get("last_uid"))
        home = _home()
        if platform in ("workbuddy", "workbuddy_ai"):
            return _sync_workbuddy_like_locked(
                platform, target, reason, enabled, meta, prev, home,
                target_enterprise_id=target_enterprise_id,
                source_enterprise_id=source_enterprise_id,
                source_uids=source_uids,
                config_dir=config_dir)
        return _sync_codebuddy_locked(platform, target, reason, enabled, meta, prev, home,
                                      source_uids=source_uids,
                                      user_data_dir=user_data_dir)


def sync_workbuddy_sessions(target_uid: str = "", reason: str = "account_switch",
                            force: bool = False, platform: str = "workbuddy",
                            target_enterprise_id: str = "",
                            source_enterprise_id: str = "",
                            source_uids: list[str] | None = None,
                            config_dir: str | None = None,
                            user_data_dir: str | None = None) -> dict:
    """同步指定 WorkBuddy 系列平台的本地会话到当前账号 uid。
    platform 可为 workbuddy / workbuddy_ai / codebuddy_cn / codebuddy，或 all。"""
    if platform == "all":
        return sync_all_sessions(reason=reason, force=force)
    return _sync_family_platform(
        platform, target_uid=target_uid, reason=reason, force=force,
        target_enterprise_id=target_enterprise_id,
        source_enterprise_id=source_enterprise_id,
        source_uids=source_uids,
        config_dir=config_dir, user_data_dir=user_data_dir)


def sync_after_switch(platform: str, target_uid: str, source_uid: str = "", *,
                      target_enterprise_id: str = "",
                      source_enterprise_id: str = "",
                      config_dir: str | None = None,
                      user_data_dir: str | None = None) -> dict | None:
    """切号写入登录态后立即同步本地会话；未开启会话同步时返回 None。

    共享 Catalog（WorkBuddy Code 国内 / 国际版）只有在检测到“已切号”时才会迁移，
    因此在调用同步前先把该平台的 last_uid 设为来源账号；同步失败时恢复原值，由
    调用方回滚登录态。
    """
    meta = _sync_meta_load()
    if not bool(meta.get("enabled", True)):
        return None
    if _active_backup() is None:
        _recover_pending_journals()
    target = _valid_uid(target_uid)
    source = _valid_uid(source_uid)
    explicit_sources = [source] if source and source != target else []
    meta_changed = False
    prev_meta_uid = ""
    try:
        pmeta = meta["platforms"].setdefault(platform, {"last_uid": "", "last_sync": None})
        prev_meta_uid = _valid_uid(pmeta.get("last_uid"))
        if source and source != target and source != prev_meta_uid:
            pmeta["last_uid"] = source
            _sync_meta_save(meta)
            meta_changed = True
        res = sync_workbuddy_sessions(
            target_uid=target, reason="account_switch", force=True, platform=platform,
            target_enterprise_id=target_enterprise_id,
            source_enterprise_id=source_enterprise_id,
            source_uids=explicit_sources,
            config_dir=config_dir, user_data_dir=user_data_dir)
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not isinstance(res, dict) or not res.get("ok"):
        if meta_changed:
            try:
                meta2 = _sync_meta_load()
                meta2["platforms"].setdefault(platform, {})["last_uid"] = prev_meta_uid
                _sync_meta_save(meta2)
            except Exception:
                pass
    return res


def sync_all_sessions(reason: str = "manual", force: bool = True) -> dict:
    """同步全部 WorkBuddy / WorkBuddy Code 平台（仅上一个来源账号 → 当前账号）。"""
    _recover_pending_journals()
    results: dict[str, dict] = {}
    for plat in SYNC_PLATFORMS:
        try:
            results[plat] = _sync_family_platform(plat, reason=reason, force=force)
        except Exception as exc:
            results[plat] = {"ok": False, "platform": plat, "error": str(exc)}
    ok = all(r.get("ok") for r in results.values())
    errs = [r.get("error") for r in results.values() if not r.get("ok") and r.get("error")]
    return {
        "ok": ok,
        "changed": any(bool(r.get("changed")) for r in results.values()),
        "moved_total": sum(int(r.get("moved_total") or 0) for r in results.values()),
        "results": results,
        "error": "；".join(errs) if errs else "",
    }


def _maybe_sync_platform(platform: str, meta: dict | None = None) -> dict:
    meta = meta if isinstance(meta, dict) else _sync_meta_load()
    enabled = bool(meta.get("enabled", True))
    cur = current_account_uid(platform)
    pmeta = meta["platforms"].get(platform, {})
    prev = _valid_uid(pmeta.get("last_uid"))
    if not enabled:
        return _sync_status_from_meta(platform, meta, cur, enabled=False)
    if not cur:
        return _sync_status_from_meta(platform, meta, "", enabled=True)
    home = _home()
    switched = bool(prev and prev != cur)
    owner = ""
    shared_cb = platform in ("codebuddy_cn", "codebuddy")
    if shared_cb:
        owner = codebuddy_catalog_owner(home)
        if owner and owner != platform and not switched:
            return {**_sync_status_from_meta(platform, meta, cur, enabled=True),
                    "skipped": "catalog_owner_other", "catalog_owner": owner, "active": False}
    if not prev:
        # 首次观察到账号：只记录 UID，不自动迁移历史账号会话（对齐 Cockpit 仅切号时迁移）
        with _SYNC_LOCK:
            meta2 = _sync_meta_load()
            p2 = meta2["platforms"].setdefault(platform, {})
            if not _valid_uid(p2.get("last_uid")):
                p2["last_uid"] = cur
                _sync_meta_save(meta2)
        out = _sync_status_from_meta(platform, _sync_meta_load(), cur, enabled=True)
        if shared_cb:
            out["catalog_owner"] = owner
            out["active"] = True
        return out
    if switched:
        # 仅迁移上一个账号 → 当前账号，不扫描/合并其它历史账号会话
        res = _sync_family_platform(platform, target_uid=cur, reason="account_switch",
                                    force=False, source_uids=[prev])
        if shared_cb:
            res.setdefault("catalog_owner", owner)
            res["active"] = res.get("skipped") != "catalog_owner_other"
        if res.get("ok"):
            res["current_uid"] = cur
            res["last_uid"] = cur
            res["pending"] = False
            return res
        res["current_uid"] = cur
        res["pending"] = True
        return res
    out = _sync_status_from_meta(platform, meta, cur, enabled=True)
    if shared_cb:
        out["catalog_owner"] = owner
        out["active"] = True
    return out


def maybe_sync_workbuddy_sessions() -> dict:
    """检查全部 WorkBuddy / WorkBuddy Code 平台当前账号与本地会话归属，必要时自动同步。"""
    platforms: dict[str, dict] = {}
    meta = _sync_meta_load()
    for plat in SYNC_PLATFORMS:
        try:
            platforms[plat] = _maybe_sync_platform(plat, meta)
        except Exception as exc:
            platforms[plat] = {"ok": False, "platform": plat, "error": str(exc)}
    meta = _sync_meta_load()
    enabled = bool(meta.get("enabled", True))
    wb = platforms.get("workbuddy") or {}
    return {
        "enabled": enabled,
        "platforms": platforms,
        "current_uid": wb.get("current_uid", ""),
        "last_uid": wb.get("last_uid", ""),
        "last_sync": wb.get("last_sync"),
    }


def get_sync_config() -> dict:
    meta = _sync_meta_load()
    enabled = bool(meta.get("enabled", True))
    home = _home()
    by: dict[str, dict] = {}
    for plat in SYNC_PLATFORMS:
        cur = current_account_uid(plat)
        pmeta = meta["platforms"].get(plat, {})
        prev = _valid_uid(pmeta.get("last_uid"))
        switched = bool(cur and prev and prev != cur)
        sources = [prev] if switched else []
        active = True
        owner = ""
        if plat in ("codebuddy_cn", "codebuddy"):
            owner = codebuddy_catalog_owner(home)
            active = (not owner) or owner == plat or switched
            if not active or not switched:
                sources = []
        by[plat] = {
            "ok": True,
            "platform": plat,
            "enabled": enabled,
            "current_uid": cur,
            "last_uid": prev,
            "last_sync": pmeta.get("last_sync"),
            "pending": bool(sources),
            "pending_sessions": len(sources),
            "catalog_owner": owner,
            "active": active,
        }
    wb = by["workbuddy"]
    return {
        "ok": True,
        "enabled": enabled,
        "last_uid": wb["last_uid"],
        "current_uid": wb["current_uid"],
        "last_sync": wb["last_sync"],
        "pending": wb["pending"],
        "pending_sessions": wb["pending_sessions"],
        "platforms": by,
    }


def set_sync_config(enabled: bool) -> dict:
    meta = _sync_meta_load()
    meta["enabled"] = bool(enabled)
    _sync_meta_save(meta)
    if meta["enabled"]:
        try:
            maybe_sync_workbuddy_sessions()
        except Exception:
            pass
    return get_sync_config()


def start_sync_watcher() -> None:
    """后台轮询当前登录账号；切换账号后自动同步 WorkBuddy / WorkBuddy Code 会话（默认开启）。"""
    global _SYNC_WATCHER_STARTED
    if _SYNC_WATCHER_STARTED:
        return
    _SYNC_WATCHER_STARTED = True
    try:
        _recover_pending_journals()
    except Exception:
        pass

    def _loop():
        last_fp = None
        ticks = 0
        while True:
            try:
                home = _home()
                support = _support_dir(home)
                fp = []
                watch_paths = (
                    os.path.join(home, ".workbuddy", "auth", "workbuddy-desktop.info"),
                    os.path.join(home, ".workbuddy", "storage", "skeleton", "account-snapshot.json"),
                    os.path.join(home, ".workbuddy-ai", "auth", "workbuddy-desktop-ai.info"),
                    os.path.join(home, ".workbuddy-ai", "auth", "workbuddy-desktop.info"),
                    os.path.join(support, "CodeBuddy CN", "User", "globalStorage", "state.vscdb"),
                    os.path.join(support, "CodeBuddy CN", "User", "globalStorage", "state.vscdb-wal"),
                    os.path.join(support, "CodeBuddy", "User", "globalStorage", "state.vscdb"),
                    os.path.join(support, "CodeBuddy", "User", "globalStorage", "state.vscdb-wal"),
                    os.path.join(home, ".cockpit_tools", "provider_current_accounts.sqlite"),
                )
                for p in watch_paths:
                    try:
                        st = os.stat(p)
                        fp.append((p, st.st_mtime_ns, st.st_size))
                    except OSError:
                        fp.append((p, 0, 0))
                fp = tuple(fp)
                # 指纹变化即时同步；无变化时每 60 秒兜底重试一次未完成的挂起同步。
                if fp != last_fp or ticks % 15 == 0:
                    last_fp = fp
                    maybe_sync_workbuddy_sessions()
            except Exception:
                pass
            ticks += 1
            time.sleep(4)

    t = threading.Thread(target=_loop, name="wb-session-sync", daemon=True)
    t.start()

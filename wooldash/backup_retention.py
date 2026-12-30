"""会话备份保留策略：每个平台/备份类别只保留最新一份，避免长期占用磁盘。"""
from __future__ import annotations

import os
import re
import shutil
import threading

_PRUNE_LOCK = threading.Lock()
_PLATFORMS_BY_LEN = ("workbuddy_ai", "codebuddy_cn", "workbuddy", "codebuddy")
_SYNC_PREFIXES = ("wb-sync-", "wba-sync-", "cb-sync-", "cb-cn-sync-", "cb-intl-sync-")
_TS_RE = re.compile(r"(\d{8}-\d{6})(.*)$")
_TS_TAIL_RE = re.compile(r"-\d{8}-\d{6}(?:-\d+)?$")
_NUM_RE = re.compile(r"\d+")


def backup_base_dir() -> str:
    """会话备份根目录（WOOL_SESSION_BACKUP_DIR 可覆盖）。"""
    try:
        from . import store
        data_dir = store.DATA_DIR
    except Exception:
        data_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    return os.environ.get("WOOL_SESSION_BACKUP_DIR") or os.path.join(data_dir, "session_backups")


_backup_base_dir = backup_base_dir  # 兼容旧调用


def _sync_group(name: str) -> str:
    if name.startswith("wb-sync-"):
        return "workbuddy"
    if name.startswith("wba-sync-"):
        return "workbuddy_ai"
    if name.startswith("cb-cn-sync-"):
        return "codebuddy_cn"
    if name.startswith("cb-intl-sync-"):
        return "codebuddy"
    if name.startswith("cb-sync-"):
        # 旧版 CodeBuddy 备份命名（未区分国内版/国际版），按国内版分组统一收敛
        return "codebuddy_cn"
    return name.split("-sync-", 1)[0] or "other"


def _platform_of(name: str, suffix: bool = False) -> str:
    if suffix:
        # deleted/<时间>-<平台>（同一秒多次删除会带 -2 / -3 后缀）
        base = re.sub(r"(?:-\d+)+$", "", name)
        for plat in _PLATFORMS_BY_LEN:
            if base.endswith("-" + plat):
                return plat
        return ""
    for plat in _PLATFORMS_BY_LEN:
        if name.startswith(plat + "-"):
            return plat
    return ""


def _bak_group(name: str) -> str:
    """按“平台 + 被备份文件”分组，避免同一次删除生成的 db 与 vscdb 备份互相覆盖。

    Code 国内版/国际版共用同一个 codebuddy.db，但两次操作（例如批量清理空白会话）
    生成的备份对应不同时间点的恢复点，必须按平台分开保留，不能合并成一组互相删除。
    """
    stem = name[:-4] if name.endswith(".bak") else name
    base = _TS_TAIL_RE.sub("", stem)
    plat = _platform_of(base)
    return f"{plat}|{base}" if plat else ""


def _sort_newest(paths: list[str]) -> list[str]:
    # 优先按文件名内的时间戳排序：*.bak 由 copy2 生成，mtime 沿用源文件时间，不能代表备份时间；
    # 同秒冲突会带 -2 / -3 后缀，因此把时间戳后的数字也纳入排序。
    def key(p: str):
        name = os.path.basename(p)
        m = _TS_RE.search(name)
        if m:
            tail_nums = tuple(int(x) for x in _NUM_RE.findall(m.group(2)))
            try:
                mt = os.path.getmtime(p)
            except OSError:
                mt = 0.0
            return (1, m.group(1), tail_nums, mt, name)
        try:
            mt = os.path.getmtime(p)
        except OSError:
            mt = 0.0
        return (0, "", (), mt, name)
    return sorted(paths, key=key, reverse=True)


def prune_session_backups(base_dir: str | None = None, keep: int = 1) -> dict:
    """清理由本工具创建的会话备份，每个分组只保留最新 keep 份。

    覆盖两类：
    - 同步备份目录：按平台分组保留最新一份（WorkBuddy / WorkBuddy 国际版 / Code 国内版 / Code 国际版）；
    - 删除/重绑数据库备份 `*.bak`：按平台 + 被备份文件分组保留最新一份（同一次操作生成的
      db 与旧索引 vscdb 备份会同时保留，不会被相互挤掉）。
    删除归档目录 `deleted/<时间>-<平台>` 是可恢复备份，不自动清理，保留历史恢复点。
    不会删除客户端自己的数据目录，也不会触碰不匹配命名规则的其它文件。
    """
    base = base_dir or backup_base_dir()
    keep = max(1, int(keep or 1))
    result = {"removed_sync": 0, "removed_bak": 0, "removed_deleted": 0, "kept": 0}
    if not base or not os.path.isdir(base) or os.path.islink(base):
        return result

    with _PRUNE_LOCK:
        try:
            names = os.listdir(base)
        except OSError:
            return result

        sync_groups: dict[str, list[str]] = {}
        bak_groups: dict[str, list[str]] = {}
        for name in names:
            path = os.path.join(base, name)
            if os.path.islink(path):
                continue
            if os.path.isdir(path) and name.startswith(_SYNC_PREFIXES) and "-sync-" in name:
                sync_groups.setdefault(_sync_group(name), []).append(path)
            elif os.path.isfile(path) and name.endswith(".bak"):
                group = _bak_group(name)
                if group:
                    bak_groups.setdefault(group, []).append(path)

        for paths in sync_groups.values():
            ordered = _sort_newest(paths)
            result["kept"] += min(keep, len(ordered))
            for old in ordered[keep:]:
                try:
                    shutil.rmtree(old)
                    result["removed_sync"] += 1
                except OSError:
                    pass

        for paths in bak_groups.values():
            ordered = _sort_newest(paths)
            result["kept"] += min(keep, len(ordered))
            for old in ordered[keep:]:
                try:
                    os.remove(old)
                    result["removed_bak"] += 1
                except OSError:
                    pass

        deleted_root = os.path.join(base, "deleted")
        if os.path.isdir(deleted_root) and not os.path.islink(deleted_root):
            try:
                del_names = os.listdir(deleted_root)
            except OSError:
                del_names = []
            for name in del_names:
                path = os.path.join(deleted_root, name)
                if os.path.islink(path) or not os.path.isdir(path):
                    continue
                plat = _platform_of(name, suffix=True)
                if plat:
                    result["kept"] += 1

    return result
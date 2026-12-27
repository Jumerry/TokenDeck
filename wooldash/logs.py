"""日志查询：签到操作记录（checkin_logs）与后台运行日志（app-backend.log）。"""
from __future__ import annotations

import os
from datetime import date

from . import store

STATUS_LABELS = {
    "success": "成功",
    "already_checked": "已签到",
    "failed": "失败",
    "error": "错误",
    "invalid": "登录失效",
    "inactive": "不可签到",
}


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def list_checkin_logs(conn, *, limit: int = 200, offset: int = 0, platform: str = "",
                      status: str = "", action: str = "", q: str = "") -> dict:
    """按条件分页查询签到日志，并返回筛选前的状态统计与今日条数。"""
    try:
        limit = max(1, min(500, int(limit)))
    except (TypeError, ValueError):
        limit = 200
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0

    base_where: list[str] = []
    base_args: list = []
    if platform:
        base_where.append("platform = ?")
        base_args.append(platform)
    if action:
        base_where.append("action = ?")
        base_args.append(action)
    q = str(q or "").strip()[:120]
    if q:
        pat = _like(q)
        base_where.append(
            "(account_name LIKE ? ESCAPE '\\' OR account_id LIKE ? ESCAPE '\\' OR message LIKE ? ESCAPE '\\'"
            " OR platform LIKE ? ESCAPE '\\' OR date LIKE ? ESCAPE '\\')"
        )
        base_args.extend([pat] * 5)

    where = list(base_where)
    args = list(base_args)
    if status:
        where.append("status = ?")
        args.append(status)
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    bsql = (" WHERE " + " AND ".join(base_where)) if base_where else ""

    total_row = conn.execute(f"SELECT count(*) AS c FROM checkin_logs{wsql}", args).fetchone()
    total = int(total_row["c"] if total_row else 0)

    stats: dict[str, int] = {"total": 0, "success": 0, "already_checked": 0, "failed": 0, "invalid": 0, "inactive": 0}
    for r in conn.execute(f"SELECT status, count(*) AS c FROM checkin_logs{bsql} GROUP BY status", base_args):
        key = str(r["status"] or "unknown")
        c = int(r["c"] or 0)
        stats[key] = stats.get(key, 0) + c
        stats["total"] += c

    today = date.today().isoformat()
    today_sql = "SELECT count(*) AS c FROM checkin_logs WHERE date = ?"
    if base_where:
        today_sql += " AND " + " AND ".join(base_where)
    today_row = conn.execute(today_sql, [today, *base_args]).fetchone()
    today_total = int(today_row["c"] if today_row else 0)

    rows = conn.execute(
        "SELECT id, ts, date, platform, account_id, account_name, action, status, message, credit "
        f"FROM checkin_logs{wsql} ORDER BY id DESC LIMIT ? OFFSET ?",
        [*args, limit, offset],
    ).fetchall()
    items = [dict(r) for r in rows]
    return {
        "ok": True,
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(items) < total,
        "stats": stats,
        "today_total": today_total,
        "labels": STATUS_LABELS,
    }


def read_runtime_log(lines: int = 400) -> dict:
    """读取后台运行日志文件末尾内容（默认 400 行）。"""
    try:
        lines = max(1, min(2000, int(lines)))
    except (TypeError, ValueError):
        lines = 400
    path = os.path.join(store.DATA_DIR, "app-backend.log")
    display_path = "data/app-backend.log"
    try:
        st = os.stat(path)
    except OSError:
        return {"ok": True, "path": display_path, "exists": False, "size": 0, "mtime": 0,
                "lines": [], "shown": 0, "truncated": False}
    size = int(st.st_size)
    mtime = int(st.st_mtime)
    max_bytes = 512 * 1024
    try:
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read()
        raw = data.decode("utf-8", errors="replace").splitlines()
        if size > max_bytes and raw:
            raw = raw[1:]
        truncated = len(raw) > lines
        out = raw[-lines:]
        return {"ok": True, "path": display_path, "exists": True, "size": size, "mtime": mtime,
                "lines": out, "shown": len(out), "truncated": truncated}
    except OSError as exc:
        return {"ok": False, "error": f"读取运行日志失败：{exc}", "path": display_path,
                "exists": False, "lines": [], "shown": 0, "truncated": False}

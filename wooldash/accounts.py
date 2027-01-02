"""本工具自有账号库：多账号托管、定时计划、签到日志。"""
from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import threading
from datetime import date, datetime

from . import store

SENSITIVE = ("access_token", "refresh_token", "device_key")
REMOVED_TRAE_PLATFORMS = ("trae_solo_cn", "trae", "trae_solo")


def make_id(platform: str, uid: str) -> str:
    return f"{platform}_{hashlib.sha1(uid.encode()).hexdigest()[:16]}"


DEFAULT_WINDOW = (510, 630)  # 08:30 – 10:30
DEFAULT_TRAE_WINDOW = (360, 720)  # 06:00 – 12:00（对齐 Cockpit TRAE 自动签到默认窗口）
CHECKIN_CONFIG_KEY = "checkin_config"
CHECKIN_CONFIGS_KEY = "checkin_configs"
RO_SCHEDULE_KEY = "ro_checkin_schedules"
_RO_SCHED_LOCK = threading.RLock()
DEFAULT_CHECKIN_CONFIG = {"enabled": True, "window_start": DEFAULT_WINDOW[0], "window_end": DEFAULT_WINDOW[1],
                          "max_retries": 0, "retry_interval": 5,
                          "xhx_claim_auto_open": True}
DEFAULT_TRAE_CHECKIN_CONFIG = {"enabled": False, "window_start": DEFAULT_TRAE_WINDOW[0],
                               "window_end": DEFAULT_TRAE_WINDOW[1],
                               "max_retries": 0, "retry_interval": 5,
                               "xhx_claim_auto_open": True}
DEFAULT_MINIMAX_CHECKIN_CONFIG = {"enabled": False, "window_start": 360,
                                  "window_end": 720, "max_retries": 0,
                                  "retry_interval": 5, "xhx_claim_auto_open": True}
DEFAULT_DOUBAO_CHECKIN_CONFIG = {"enabled": False, "window_start": 360,
                                 "window_end": 720, "max_retries": 0,
                                 "retry_interval": 5, "xhx_claim_auto_open": True}
_CHECKIN_FAMILY_PLATFORMS = {
    "workbuddy": ("workbuddy", "codebuddy_cn", "codebuddy"),
    "trae_cn": ("trae_cn",),
}


def _parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1", "true", "yes", "on", "enabled"):
            return True
        if s in ("0", "false", "no", "off", "disabled", ""):
            return False
    raise ValueError("invalid bool")


def _checkin_family(platform: str | None) -> str:
    plat = str(platform or "").strip()
    if not plat:
        return ""
    if plat in ("workbuddy", "codebuddy_cn", "codebuddy"):
        return "workbuddy"
    if plat == "trae_cn":
        return "trae_cn"
    return plat


def _checkin_family_platforms(family: str) -> tuple[str, ...]:
    return _CHECKIN_FAMILY_PLATFORMS.get(family, (family,))


def _default_checkin_config_for(family: str) -> dict:
    if family == "trae_cn":
        return dict(DEFAULT_TRAE_CHECKIN_CONFIG)
    if family == "minimaxcode":
        return dict(DEFAULT_MINIMAX_CHECKIN_CONFIG)
    if family == "doubao":
        return dict(DEFAULT_DOUBAO_CHECKIN_CONFIG)
    return dict(DEFAULT_CHECKIN_CONFIG)


def _normalize_checkin_config(raw, family: str = "") -> dict:
    cfg = _default_checkin_config_for(family)
    if isinstance(raw, dict):
        cfg.update({k: raw[k] for k in cfg if k in raw})
    try:
        cfg["window_start"] = max(0, min(1439, int(cfg["window_start"])))
        cfg["window_end"] = max(1, min(1440, int(cfg["window_end"])))
        cfg["max_retries"] = max(0, min(10, int(cfg["max_retries"])))
        cfg["retry_interval"] = max(1, min(60, int(cfg["retry_interval"])))
    except (TypeError, ValueError):
        cfg = _default_checkin_config_for(family)
    try:
        cfg["enabled"] = _parse_bool(cfg.get("enabled", True))
    except (TypeError, ValueError):
        cfg["enabled"] = True
    try:
        cfg["xhx_claim_auto_open"] = _parse_bool(cfg.get("xhx_claim_auto_open", True))
    except (TypeError, ValueError):
        cfg["xhx_claim_auto_open"] = True
    return cfg


def _checkin_configs(conn: sqlite3.Connection) -> dict:
    raw = store.meta_get(conn, CHECKIN_CONFIGS_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def get_checkin_config(conn: sqlite3.Connection, platform: str | None = None) -> dict:
    """签到配置；指定 platform 时优先返回该平台家族的独立配置。"""
    family = _checkin_family(platform)
    raw = store.meta_get(conn, CHECKIN_CONFIG_KEY)
    try:
        saved = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        saved = {}
    if family in ("trae_cn", "minimaxcode", "doubao"):
        cfg = _normalize_checkin_config({}, family)
        override = _checkin_configs(conn).get(family)
        if isinstance(override, dict):
            cfg.update({k: override[k] for k in cfg if k in override})
            return _normalize_checkin_config(cfg, family)
        return cfg
    cfg = _normalize_checkin_config(saved, family)
    if not family:
        return cfg
    override = _checkin_configs(conn).get(family)
    if not isinstance(override, dict):
        return cfg
    merged = dict(cfg)
    merged.update({k: override[k] for k in merged if k in override})
    return _normalize_checkin_config(merged, family)


def set_checkin_config(conn: sqlite3.Connection, patch: dict,
                       platform: str | None = None) -> tuple[dict | None, str | None]:
    family = _checkin_family(platform)
    scope_platforms = _checkin_family_platforms(family) if family else None
    cfg = get_checkin_config(conn, platform) if family else get_checkin_config(conn)
    if "enabled" in patch and patch["enabled"] is not None:
        try:
            cfg["enabled"] = _parse_bool(patch["enabled"])
        except (TypeError, ValueError):
            return None, "参数格式无效：enabled 需为布尔值"
    if "xhx_claim_auto_open" in patch and patch["xhx_claim_auto_open"] is not None:
        try:
            cfg["xhx_claim_auto_open"] = _parse_bool(patch["xhx_claim_auto_open"])
        except (TypeError, ValueError):
            return None, "参数格式无效：xhx_claim_auto_open 需为布尔值"
    try:
        for key in ("window_start", "window_end", "max_retries", "retry_interval"):
            if key in patch and patch[key] is not None:
                if isinstance(patch[key], bool):
                    raise ValueError(key)
                cfg[key] = int(patch[key])
    except (TypeError, ValueError):
        return None, "参数格式无效：window_start/window_end/max_retries/retry_interval 需为整数"
    if not (0 <= cfg["window_start"] < cfg["window_end"] <= 1440):
        return None, "结束时间必须晚于开始时间"
    cfg["max_retries"] = max(0, min(10, cfg["max_retries"]))
    cfg["retry_interval"] = max(1, min(60, cfg["retry_interval"]))
    if family:
        configs = _checkin_configs(conn)
        configs[family] = cfg
        store.meta_set(conn, CHECKIN_CONFIGS_KEY, json.dumps(configs, ensure_ascii=False))
    else:
        store.meta_set(conn, CHECKIN_CONFIG_KEY, json.dumps(cfg, ensure_ascii=False))
    conn.commit()
    # 配置变更只重排不在新时间窗内的当日计划，仍在窗口内的执行分钟保持不变。
    today = date.today().isoformat()
    if scope_platforms:
        placeholders = ",".join("?" for _ in scope_platforms)
        rows = conn.execute(
            "SELECT id, schedule_minute, schedule_date FROM my_accounts"
            f" WHERE platform IN ({placeholders})", scope_platforms
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, schedule_minute, schedule_date FROM my_accounts").fetchall()
    for row in rows:
        try:
            current = int(row["schedule_minute"])
        except (TypeError, ValueError):
            current = None
        if (row["schedule_date"] == today and current is not None
                and int(cfg["window_start"]) <= current <= int(cfg["window_end"])):
            continue
        minute = pick_minute(cfg["window_start"], cfg["window_end"])
        conn.execute("UPDATE my_accounts SET schedule_minute = ?, schedule_date = ? WHERE id = ?",
                     (minute, today, row["id"]))
    conn.commit()
    # 非托管账号同样保留仍在窗口内的当日计划，范围外或窗口外的才清空重排。
    with _RO_SCHED_LOCK:
        kept = {}
        for key, value in ro_schedule_map(conn).items():
            platform = str(key).partition("::")[0]
            if scope_platforms and platform not in scope_platforms:
                kept[key] = value
                continue
            if not isinstance(value, dict) or value.get("date") != today:
                continue
            try:
                minute = int(value.get("minute"))
            except (TypeError, ValueError):
                continue
            if int(cfg["window_start"]) <= minute <= int(cfg["window_end"]):
                kept[key] = value
        store.meta_set(conn, RO_SCHEDULE_KEY, json.dumps(kept, ensure_ascii=False))
    return cfg, None


def pick_minute(start: int, end: int) -> int:
    """在 [start, end] 里随机挑一个分钟（含端点，对齐 Cockpit）；非法范围退化为 start。"""
    start, end = max(0, min(1439, int(start))), max(0, min(1440, int(end)))
    if end <= start:
        return start
    upper = end if end >= 1440 else end + 1
    return random.randrange(start, upper)


def ensure_schedule(conn: sqlite3.Connection, d: dict, cfg: dict | None = None) -> bool:
    """新的一天在全局时间段内随机一个计划分钟（cockpit 式分散调度）。"""
    today = date.today().isoformat()
    if d.get("schedule_date") == today and d.get("schedule_minute") is not None:
        return False
    cfg = cfg or get_checkin_config(conn)
    minute = pick_minute(cfg["window_start"], cfg["window_end"])
    d["schedule_minute"] = minute
    d["schedule_date"] = today
    conn.execute("UPDATE my_accounts SET schedule_minute = ?, schedule_date = ? WHERE id = ?",
                 (minute, today, d["id"]))
    return True


def ro_schedule_map(conn: sqlite3.Connection) -> dict:
    raw = store.meta_get(conn, RO_SCHEDULE_KEY)
    if not raw:
        return {}
    try:
        d = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def ensure_ro_schedule(conn: sqlite3.Connection, platform: str, account_id: str,
                       cfg: dict | None = None) -> int:
    """非托管账号（WorkBuddy 四端 / MiniMax Code）每天在全局时间段内随机一个计划分钟。"""
    today = date.today().isoformat()
    key = f"{platform}::{account_id}"
    with _RO_SCHED_LOCK:
        m = ro_schedule_map(conn)
        cur = m.get(key) if isinstance(m.get(key), dict) else {}
        if cur.get("date") == today and cur.get("minute") is not None:
            return int(cur["minute"])
        cfg = cfg or get_checkin_config(conn)
        minute = pick_minute(cfg["window_start"], cfg["window_end"])
        fresh = {k: v for k, v in m.items()
                 if isinstance(v, dict) and v.get("date") == today and k != key}
        fresh[key] = {"minute": minute, "date": today}
        store.meta_set(conn, RO_SCHEDULE_KEY, json.dumps(fresh, ensure_ascii=False))
        return minute


def list_accounts(conn: sqlite3.Connection, platform: str | None = None) -> list[dict]:
    sql = "SELECT * FROM my_accounts"
    args: list = []
    if platform:
        sql += " WHERE platform = ?"
        args.append(platform)
    sql += " ORDER BY created_at"
    rows = conn.execute(sql, args).fetchall()
    out = []
    dirty = False
    for r in rows:
        d = store.decrypt_managed_row(dict(r))
        if d.get("platform") in REMOVED_TRAE_PLATFORMS:
            continue
        cfg = get_checkin_config(conn, d.get("platform"))
        dirty = ensure_schedule(conn, d, cfg) or dirty
        # 窗口 / 重试策略统一取全局配置（不再按账号单独设置）
        d.update({k: cfg[k] for k in ("window_start", "window_end", "max_retries", "retry_interval")})
        # 凭据不回传前端，只给是否持有
        d["has_token"] = bool(d.pop("access_token", None))
        d.pop("refresh_token", None)
        d.pop("device_key", None)
        out.append(_public(d))
    if dirty:
        conn.commit()
    return out


def set_credit_detail(conn: sqlite3.Connection, account_id: str, detail: dict):
    """保存积分明细 JSON，同时把总积分写入 credits 数值列。"""
    detail = dict(detail or {})
    total = detail.get("total")
    now = detail.get("updated_at") or datetime.now().isoformat(timespec="seconds")
    conn.execute("UPDATE my_accounts SET credits_json = ?, credits = ?, credits_updated_at = ?, updated_at = ? WHERE id = ?",
                 (json.dumps(detail, ensure_ascii=False), int(total) if total is not None else None, now, now, account_id))
    conn.commit()


def _public(d: dict) -> dict:
    raw = d.pop("credits_json", None)
    try:
        detail = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        detail = None
    d["credit_detail"] = detail
    if detail and detail.get("total") is not None:
        d["credits"] = detail["total"]
    d["passed"] = bool(d.get("last_checkin_date") == date.today().isoformat()
                       and d.get("last_checkin_status") in ("success", "already_checked"))
    if d.get("window_start") is None:
        d["window_start"] = DEFAULT_WINDOW[0]
    if d.get("window_end") is None:
        d["window_end"] = DEFAULT_WINDOW[1]
    if d.get("max_retries") is None:
        d["max_retries"] = 0
    if d.get("retry_interval") is None:
        d["retry_interval"] = 5
    d.pop("extra", None)
    return d


def get_account(conn: sqlite3.Connection, account_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM my_accounts WHERE id = ?", (account_id,)).fetchone()
    return store.decrypt_managed_row(dict(r)) if r else None


def get_by_uid(conn: sqlite3.Connection, platform: str, uid: str) -> dict | None:
    r = conn.execute("SELECT * FROM my_accounts WHERE platform = ? AND uid = ?", (platform, uid)).fetchone()
    return store.decrypt_managed_row(dict(r)) if r else None


def upsert_account(conn: sqlite3.Connection, data: dict) -> dict:
    now = datetime.now().isoformat(timespec="seconds")
    extra_obj = data.get("extra") if isinstance(data.get("extra"), dict) else {}
    token_type = data.get("token_type") or extra_obj.get("token_type") or "Bearer"
    expires_at = int(data.get("expires_at") or extra_obj.get("expires_at") or 0)
    refresh_expires_at = int(data.get("refresh_expires_at")
                             or extra_obj.get("refresh_expires_at") or 0)
    plan_type = str(data.get("plan_type") or extra_obj.get("plan_type") or "")
    plan_reset_at = int(data.get("plan_reset_at") or extra_obj.get("plan_reset_at") or 0)
    status_reason = str(data.get("status_reason") or extra_obj.get("status_reason") or "")
    usage_updated_at = int(data.get("usage_updated_at")
                           or extra_obj.get("usage_updated_at") or 0)
    last_used = int(data.get("last_used") or 0)
    account_status = str(data.get("status") or "ok")
    if account_status not in ("ok", "invalid"):
        account_status = "ok"
    enc = store.encrypt_managed_fields({
        "access_token": data.get("access_token"),
        "refresh_token": data.get("refresh_token"),
        "device_key": data.get("device_key"),
        "extra": data.get("extra") or {},
    })
    existing = get_by_uid(conn, data["platform"], data["uid"])
    if existing:
        account_id = existing["id"]
        conn.execute(
            """UPDATE my_accounts SET name=?, email=?, access_token=?, refresh_token=?, device_id=?,
                machine_id=?, device_key=?, extra=?, token_type=?, expires_at=?, refresh_expires_at=?,
                plan_type=?, plan_reset_at=?, status_reason=?, usage_updated_at=?,
                last_used=MAX(COALESCE(last_used, 0), ?),
                status=?, last_error=NULL, updated_at=?
               WHERE id=?""",
            (data.get("name"), data.get("email"), enc.get("access_token"),
             enc.get("refresh_token"), data.get("device_id"), data.get("machine_id"),
             enc.get("device_key"),
             enc.get("extra") or "{}", token_type,
             expires_at, refresh_expires_at, plan_type, plan_reset_at, status_reason,
             usage_updated_at, last_used, account_status, now, account_id),
        )
    else:
        account_id = make_id(data["platform"], data["uid"])
        # 每天在 08:30–10:30 里随机一个分钟，避免所有账号同一时刻扎堆
        cfg = get_checkin_config(conn)
        minute = data.get("schedule_minute") or pick_minute(cfg["window_start"], cfg["window_end"])
        conn.execute(
            """INSERT INTO my_accounts (id, platform, name, uid, email, access_token, refresh_token,
                token_type, expires_at, refresh_expires_at, device_id, machine_id, device_key, extra,
                status, enabled, schedule_minute, schedule_date, plan_type, plan_reset_at,
                status_reason, usage_updated_at, last_used, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?)""",
            (account_id, data["platform"], data.get("name") or data.get("email") or data["uid"],
             data["uid"], data.get("email"), enc.get("access_token"), enc.get("refresh_token"),
             token_type, expires_at, refresh_expires_at,
             data.get("device_id"), data.get("machine_id"), enc.get("device_key"),
             enc.get("extra") or "{}", account_status,
             minute, date.today().isoformat(),
             plan_type, plan_reset_at, status_reason, usage_updated_at, last_used, now, now),
        )
    conn.commit()
    return get_account(conn, account_id)


def delete_account(conn: sqlite3.Connection, account_id: str) -> bool:
    cur = conn.execute("DELETE FROM my_accounts WHERE id = ?", (account_id,))
    conn.commit()
    return cur.rowcount > 0


def update_schedule(conn: sqlite3.Connection, account_id: str, *, enabled=None,
                    window_start=None, window_end=None, max_retries=None,
                    retry_interval=None, reschedule: bool = False) -> dict | None:
    """更新账号的签到计划配置。时间用「距零点分钟数」表示。"""
    acc = get_account(conn, account_id)
    if not acc:
        return None
    fields: dict = {}
    if enabled is not None:
        fields["enabled"] = 1 if enabled else 0
    ws = acc.get("window_start") if acc.get("window_start") is not None else DEFAULT_WINDOW[0]
    we = acc.get("window_end") if acc.get("window_end") is not None else DEFAULT_WINDOW[1]
    if window_start is not None:
        ws = max(0, min(1439, int(window_start)))
        fields["window_start"] = ws
    if window_end is not None:
        we = max(1, min(1440, int(window_end)))
        fields["window_end"] = we
    if max_retries is not None:
        fields["max_retries"] = max(0, min(10, int(max_retries)))
    if retry_interval is not None:
        fields["retry_interval"] = max(1, min(240, int(retry_interval)))
    # 窗口改了或显式要求重新排期：今天重新随机一个计划分钟
    if reschedule or (ws != acc.get("window_start")) or (we != acc.get("window_end")):
        fields["schedule_minute"] = pick_minute(ws, we)
        fields["schedule_date"] = date.today().isoformat()
    update_account(conn, account_id, **fields)
    return get_account(conn, account_id)


def update_account(conn: sqlite3.Connection, account_id: str, **fields):
    if not fields:
        return
    fields["updated_at"] = datetime.now().isoformat(timespec="seconds")
    fields = store.encrypt_managed_fields(fields)
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE my_accounts SET {cols} WHERE id = ?", (*fields.values(), account_id))
    conn.commit()


def mark_checked_in(conn: sqlite3.Connection, account_id: str, day: str | None = None,
                    message: str = "今日已签到"):
    """把当天尚未签到成功的账号标为 already_checked；已有的 success 不被降级覆盖。"""
    day = day or date.today().isoformat()
    acc = get_account(conn, account_id)
    if not acc:
        return False
    if acc.get("last_checkin_date") == day and acc.get("last_checkin_status") == "success":
        # 保留当天 success，但其间可能被其他刷新标成 invalid/error，需同步恢复账号可用状态。
        fields = {}
        if acc.get("status") != "ok":
            fields["status"] = "ok"
        if acc.get("last_error"):
            fields["last_error"] = None
        if fields:
            update_account(conn, account_id, **fields)
        return False
    update_account(conn, account_id, last_checkin_date=day, last_checkin_status="already_checked",
                   last_checkin_message=message[:300], status="ok", last_error=None)
    return True


def record_checkin(conn: sqlite3.Connection, acc: dict, status: str, message: str,
                   credit: int | None = None, action: str = "checkin",
                   duration_ms: int = 0):
    """写签到日志并更新账号最近一次结果。status: success/already_checked/failed/error"""
    now = datetime.now()
    today = now.date().isoformat()
    duplicate = False
    if status in ("success", "already_checked"):
        row = conn.execute(
            "SELECT 1 FROM checkin_logs WHERE account_id=? AND date=? AND status IN ('success','already_checked') LIMIT 1",
            (acc["id"], today)).fetchone()
        duplicate = row is not None
    if not duplicate:
        conn.execute(
            "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name, action,"
            " status, message, credit, duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now.isoformat(timespec="seconds"), today, acc["platform"], acc["id"],
             acc.get("name") or acc.get("uid"), action, status, message, credit,
             max(0, int(duration_ms or 0))),
        )
    fields = {"last_checkin_date": now.date().isoformat(),
              "last_checkin_status": status, "last_checkin_message": message[:300]}
    if status == "success" or status == "already_checked":
        fields["last_error"] = None
        fields["status"] = "ok"
    elif status == "invalid":
        fields["status"] = "invalid"
        fields["last_error"] = message[:300]
    elif status == "error":
        fields["last_error"] = message[:300]
    update_account(conn, acc["id"], **fields)
    conn.commit()


def recent_logs(conn: sqlite3.Connection, limit: int = 30) -> list[dict]:
    marks = ",".join("?" for _ in REMOVED_TRAE_PLATFORMS)
    rows = conn.execute(
        f"SELECT * FROM checkin_logs WHERE platform NOT IN ({marks}) ORDER BY id DESC LIMIT ?",
        (*REMOVED_TRAE_PLATFORMS, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def today_stats(conn: sqlite3.Connection) -> dict:
    """本工具托管账号的今日签到统计（与「本地账号」分母一致，按账号去重）。"""
    today = date.today().isoformat()
    marks = ",".join("?" for _ in REMOVED_TRAE_PLATFORMS)
    rows = conn.execute(
        "SELECT last_checkin_status AS status, count(*) c FROM my_accounts "
        f"WHERE enabled = 1 AND last_checkin_date = ? AND platform NOT IN ({marks}) "
        "GROUP BY last_checkin_status",
        (today, *REMOVED_TRAE_PLATFORMS),
    ).fetchall()
    by_status = {r["status"]: r["c"] for r in rows}
    total = conn.execute(
        f"SELECT count(*) FROM my_accounts WHERE enabled = 1 AND platform NOT IN ({marks})",
        REMOVED_TRAE_PLATFORMS,
    ).fetchone()[0]
    ok = sum(by_status.get(s, 0) for s in ("success", "already_checked"))
    failed = sum(by_status.get(s, 0) for s in ("failed", "error", "invalid"))
    return {"total": total, "ok": ok, "failed": failed}

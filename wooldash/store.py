"""SQLite 存储层：账号缓存、导入凭据、签到记录与配置（保留历史卡片表以兼容旧库）。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()


def _default_data_dir() -> str:
    env = os.environ.get("WOOL_DATA_DIR")
    if env:
        return os.path.expanduser(env)
    if getattr(sys, "frozen", False):
        if os.name == "nt":
            base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.path.expanduser("~")
        elif sys.platform == "darwin":
            base = os.path.expanduser("~/Library/Application Support")
        else:
            base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        return os.path.join(base, "TokenDeck", "data")
    return os.path.join(ROOT, "data")


DATA_DIR = _default_data_dir()
DB_PATH = os.path.join(DATA_DIR, "wool.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  id TEXT PRIMARY KEY,
  provider TEXT, title TEXT, category TEXT, subcategory TEXT,
  cny REAL, value_text TEXT, how TEXT, usable TEXT,
  threshold TEXT, validity TEXT, verified TEXT, link TEXT,
  first_seen TEXT, last_seen TEXT, active INTEGER DEFAULT 1, raw TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
  ts TEXT PRIMARY KEY, updated TEXT, sha TEXT, size INTEGER
);
CREATE TABLE IF NOT EXISTS claims (
  card_id TEXT, period TEXT, claimed_at TEXT, source TEXT,
  PRIMARY KEY (card_id, period)
);
CREATE TABLE IF NOT EXISTS accounts (
  platform TEXT, account_id TEXT, name TEXT, plan TEXT,
  quota TEXT, updated_at TEXT,
  PRIMARY KEY (platform, account_id)
);
CREATE TABLE IF NOT EXISTS runs (
  ts TEXT PRIMARY KEY, kind TEXT, ok INTEGER, detail TEXT
);
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY, v TEXT
);
-- 本工具自己托管的账号（目前仅 TRAE 国内版）
CREATE TABLE IF NOT EXISTS my_accounts (
  id TEXT PRIMARY KEY,
  platform TEXT NOT NULL,
  name TEXT,
  uid TEXT,
  email TEXT,
  access_token TEXT,
  refresh_token TEXT,
  device_id TEXT,
  machine_id TEXT,
  device_key TEXT,
  extra TEXT,
  status TEXT DEFAULT 'ok',
  enabled INTEGER DEFAULT 1,
  schedule_minute INTEGER,
  schedule_date TEXT,
  credits_json TEXT,
  credits_updated_at TEXT,
  window_start INTEGER DEFAULT 510,
  window_end INTEGER DEFAULT 630,
  max_retries INTEGER DEFAULT 3,
  retry_interval INTEGER DEFAULT 15,
  credits INTEGER,
  last_checkin_date TEXT,
  last_checkin_status TEXT,
  last_checkin_message TEXT,
  last_error TEXT,
  created_at TEXT,
  updated_at TEXT
);
-- 从 JSON 导入保存的非托管平台账号凭据（WorkBuddy / WorkBuddy Code / MiniMax Code 等）
CREATE TABLE IF NOT EXISTS imported_accounts (
  platform TEXT NOT NULL,
  dedupe_key TEXT NOT NULL,
  account_id TEXT,
  uid TEXT,
  name TEXT,
  email TEXT,
  access_token TEXT,
  refresh_token TEXT,
  token_type TEXT DEFAULT 'Bearer',
  extra TEXT,
  expires_at INTEGER DEFAULT 0,
  refresh_expires_at INTEGER DEFAULT 0,
  created_at TEXT,
  updated_at TEXT,
  PRIMARY KEY (platform, dedupe_key)
);
CREATE TABLE IF NOT EXISTS checkin_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  date TEXT,
  platform TEXT,
  account_id TEXT,
  account_name TEXT,
  action TEXT,
  status TEXT,
  message TEXT,
  credit INTEGER
);
"""


# 老库补列（轻量迁移）
MIGRATIONS = {
    "my_accounts": [
        ("schedule_date", "TEXT"),
        ("credits_json", "TEXT"),
        ("credits_updated_at", "TEXT"),
        ("window_start", "INTEGER DEFAULT 510"),
        ("window_end", "INTEGER DEFAULT 630"),
        ("max_retries", "INTEGER DEFAULT 3"),
        ("retry_interval", "INTEGER DEFAULT 15"),
    ],
    "imported_accounts": [
        ("refresh_token", "TEXT"),
        ("refresh_expires_at", "INTEGER DEFAULT 0"),
        ("token_type", "TEXT DEFAULT 'Bearer'"),
    ],
}


_HUAWEI_PARTIAL_MESSAGE = "项领取失败："


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    # 0.4.4 旧版曾将华为云码道的部分领取记录为全天成功。
    conn.execute("UPDATE checkin_logs SET status='failed' WHERE platform='huaweiyundao' "
                 "AND status='success' AND instr(message, ?) > 0", (_HUAWEI_PARTIAL_MESSAGE,))
    conn.commit()


def _ensure_initialized(db_path: str) -> None:
    """首次连接时建表/迁移/设权限；之后每次连接只设 busy_timeout，避免重跑 schema 引发写锁竞争。"""
    if db_path != ":memory:" and db_path in _INITIALIZED and os.path.exists(db_path):
        return
    with _INIT_LOCK:
        if db_path != ":memory:" and db_path in _INITIALIZED and os.path.exists(db_path):
            return
        parent = os.path.dirname(db_path)
        if parent and db_path != ":memory:":
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            if db_path != ":memory:":
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.Error:
                    pass  # 旧库被其它进程占用时保持原 journal 模式，不阻断连接
            conn.executescript(SCHEMA)
            _migrate(conn)
        finally:
            conn.close()
        if db_path != ":memory:":
            try:
                os.chmod(db_path, 0o600)  # 库里含登录凭据，仅本人可读
            except OSError:
                pass
            _INITIALIZED.add(db_path)


def connect() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
    db_path = DB_PATH
    _ensure_initialized(db_path)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 8000")
    except sqlite3.Error:
        pass
    return conn


# ---------- 周期键 ----------

def period_key(category: str, today: date | None = None) -> str:
    today = today or date.today()
    if category == "daily":
        return today.isoformat()
    if category == "weekly":
        y, w, _ = today.isocalendar()
        return f"{y}-W{w:02d}"
    if category == "monthly":
        return today.strftime("%Y-%m")
    return "all"


def next_refresh(category: str, today: date | None = None) -> str:
    """下一次可领的时间（人类可读）。"""
    today = today or date.today()
    if category == "daily":
        return "明天 00:00"
    if category == "weekly":
        days = 7 - today.weekday()
        return (today + timedelta(days=days)).isoformat() + " 00:00"
    if category == "monthly":
        nxt = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        return nxt.isoformat() + " 00:00"
    return "—"


# ---------- 卡片 ----------

def upsert_cards(conn: sqlite3.Connection, cards: list[dict]) -> dict:
    """写入卡片，返回变更统计。消失的卡片置为 inactive。"""
    now = datetime.now().isoformat(timespec="seconds")
    old = {r["id"]: r["active"] for r in conn.execute("SELECT id, active FROM cards")}
    seen = set()
    added, updated = 0, 0
    for c in cards:
        seen.add(c["id"])
        cur = conn.execute("SELECT * FROM cards WHERE id = ?", (c["id"],)).fetchone()
        if cur is None:
            conn.execute(
                """INSERT INTO cards (id, provider, title, category, subcategory, cny, value_text,
                    how, usable, threshold, validity, verified, link, first_seen, last_seen, active, raw)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                (c["id"], c["provider"], c["title"], c["category"], c["subcategory"], c["cny"],
                 c["value_text"], c["how"], c["usable"], c["threshold"], c["validity"],
                 c["verified"], c["link"], now, now, json.dumps(c, ensure_ascii=False)),
            )
            added += 1
        else:
            changed = any(
                (cur[k] or "") != (c.get(k) or "")
                for k in ("title", "cny", "value_text", "threshold", "validity", "verified", "link")
            )
            if changed or not cur["active"]:
                updated += 1
            conn.execute(
                """UPDATE cards SET provider=?, title=?, category=?, subcategory=?, cny=?, value_text=?,
                    how=?, usable=?, threshold=?, validity=?, verified=?, link=?, last_seen=?, active=1, raw=?
                   WHERE id=?""",
                (c["provider"], c["title"], c["category"], c["subcategory"], c["cny"],
                 c["value_text"], c["how"], c["usable"], c["threshold"], c["validity"],
                 c["verified"], c["link"], now, json.dumps(c, ensure_ascii=False), c["id"]),
            )
    retired = [cid for cid, act in old.items() if act and cid not in seen]
    for cid in retired:
        conn.execute("UPDATE cards SET active = 0 WHERE id = ?", (cid,))
    conn.commit()
    return {"added": added, "updated": updated, "retired": len(retired)}


def active_cards(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM cards WHERE active = 1").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("raw", None)
        out.append(d)
    return out


def record_snapshot(conn: sqlite3.Connection, updated: str, sha: str, size: int) -> bool:
    """返回是否为新的快照（用于变更检测）。"""
    last = conn.execute("SELECT sha FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    conn.execute(
        "INSERT OR REPLACE INTO snapshots (ts, updated, sha, size) VALUES (?,?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), updated, sha, size),
    )
    conn.commit()
    return last is None or last["sha"] != sha


def meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    r = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
    return r["v"] if r else default


def meta_set(conn: sqlite3.Connection, key: str, value: str):
    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (key, value))
    conn.commit()


def last_snapshot(conn: sqlite3.Connection) -> dict | None:
    r = conn.execute("SELECT * FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    return dict(r) if r else None


# ---------- 领取记录 ----------

def set_claim(conn: sqlite3.Connection, card_id: str, period: str, claimed: bool, source: str = "manual"):
    if claimed:
        conn.execute(
            "INSERT OR REPLACE INTO claims (card_id, period, claimed_at, source) VALUES (?,?,?,?)",
            (card_id, period, datetime.now().isoformat(timespec="seconds"), source),
        )
    else:
        conn.execute("DELETE FROM claims WHERE card_id = ? AND period = ?", (card_id, period))
    conn.commit()


def claims_for(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    rows = conn.execute("SELECT card_id, period, source FROM claims").fetchall()
    return {(r["card_id"], r["period"]): r["source"] for r in rows}


# ---------- 账号缓存 ----------

def save_accounts(conn: sqlite3.Connection, platform: str, items: list[dict], quota_map: dict[str, dict]):
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute("DELETE FROM accounts WHERE platform = ?", (platform,))
    for it in items:
        q = quota_map.get(it.get("id") or it.get("accountId") or "", {})
        conn.execute(
            "INSERT OR REPLACE INTO accounts (platform, account_id, name, plan, quota, updated_at) VALUES (?,?,?,?,?,?)",
            (platform, it.get("id"), it.get("name") or it.get("email"), it.get("plan"),
             json.dumps(q, ensure_ascii=False), now),
        )
    conn.commit()


def load_accounts(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in conn.execute("SELECT * FROM accounts ORDER BY platform, name"):
        d = dict(r)
        d["quota"] = json.loads(d["quota"] or "{}")
        out.setdefault(d["platform"], []).append(d)
    return out


def update_account_quota(conn: sqlite3.Connection, platform: str, account_id: str, quota: dict):
    """只更新某个只读账号的额度摘要，不重写整个平台；账号行尚未同步时先补一条占位记录。"""
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO accounts (platform, account_id, name, plan, quota, updated_at) VALUES (?,?,?,'',?,?)"
        " ON CONFLICT(platform, account_id) DO UPDATE SET quota=excluded.quota, updated_at=excluded.updated_at",
        (platform, account_id, account_id, json.dumps(quota, ensure_ascii=False), now),
    )
    conn.commit()


def imported_accounts(conn: sqlite3.Connection, platform: str) -> list[dict]:
    """读取通过 JSON 导入保存的账号凭据。"""
    rows = conn.execute("SELECT * FROM imported_accounts WHERE platform = ?", (platform,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["extra"] = json.loads(d.get("extra") or "{}")
        except (TypeError, ValueError):
            d["extra"] = {}
        out.append(d)
    return out


def save_imported_account(conn: sqlite3.Connection, platform: str, item: dict):
    """按平台 + dedupe_key 保存/覆盖一条导入账号（含 refresh_token 等长期登录凭据）。"""
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO imported_accounts (platform, dedupe_key, account_id, uid, name, email, access_token, refresh_token, token_type, extra, expires_at, refresh_expires_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(platform, dedupe_key) DO UPDATE SET"
        " account_id=excluded.account_id, uid=excluded.uid, name=excluded.name, email=excluded.email,"
        " access_token=excluded.access_token,"
        " refresh_token=CASE WHEN excluded.refresh_token IS NOT NULL AND excluded.refresh_token <> ''"
        " THEN excluded.refresh_token ELSE imported_accounts.refresh_token END,"
        " token_type=excluded.token_type,"
        " extra=excluded.extra, expires_at=excluded.expires_at,"
        " refresh_expires_at=CASE WHEN excluded.refresh_token IS NOT NULL AND excluded.refresh_token <> ''"
        " THEN excluded.refresh_expires_at ELSE imported_accounts.refresh_expires_at END,"
        " updated_at=excluded.updated_at",
        (platform, item["dedupe_key"], item.get("account_id"), item.get("uid"), item.get("name"),
         item.get("email") or "", item.get("access_token") or "",
         item.get("refresh_token") or "",
         item.get("token_type") or "Bearer",
         json.dumps(item.get("extra") or {}, ensure_ascii=False),
         int(item.get("expires_at") or 0), int(item.get("refresh_expires_at") or 0), now, now),
    )
    conn.commit()


def update_imported_token(conn: sqlite3.Connection, platform: str, token: dict,
                          dedupe_key: str | None = None, account_id: str | None = None) -> bool:
    """只更新已导入账号的登录凭据（自动刷新 / 互转同步来源后回写），保留显示名等其它字段。"""
    key = dedupe_key or account_id
    if not key:
        return False
    row = conn.execute("SELECT * FROM imported_accounts WHERE platform = ? AND dedupe_key = ?", (platform, key)).fetchone()
    if row is None and account_id:
        row = conn.execute("SELECT * FROM imported_accounts WHERE platform = ? AND account_id = ?", (platform, account_id)).fetchone()
    if row is None:
        return False
    try:
        extra = json.loads(row["extra"] or "{}")
        if not isinstance(extra, dict):
            extra = {}
    except (TypeError, ValueError):
        extra = {}
    if token.get("domain"):
        extra["domain"] = str(token.get("domain") or "")
    if token.get("extra") and isinstance(token.get("extra"), dict):
        extra.update(token["extra"])
    if token.get("refreshed_at"):
        extra["token_refreshed_at"] = token["refreshed_at"]
    def _text(v) -> str:
        return v.strip() if isinstance(v, str) else ""
    in_access = _text(token.get("access_token"))
    in_refresh = _text(token.get("refresh_token"))
    # 与 save_imported_account 保持同一保护策略：空 access/refresh 不覆盖已有凭据与到期时间。
    if in_access:
        new_access = in_access
        new_exp = int(token.get("expires_at") if token.get("expires_at") is not None else (row["expires_at"] or 0))
    else:
        new_access = row["access_token"] or ""
        new_exp = int(row["expires_at"] or 0)
    if in_refresh:
        new_refresh = in_refresh
        new_rexp = int(token.get("refresh_expires_at")
                       if token.get("refresh_expires_at") is not None else (row["refresh_expires_at"] or 0))
    else:
        new_refresh = row["refresh_token"] or ""
        new_rexp = int(row["refresh_expires_at"] or 0)
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "UPDATE imported_accounts SET access_token = ?, refresh_token = ?, token_type = ?, extra = ?,"
        " expires_at = ?, refresh_expires_at = ?, updated_at = ? WHERE platform = ? AND dedupe_key = ?",
        (new_access, new_refresh, token.get("token_type") or row["token_type"] or "Bearer",
         json.dumps(extra, ensure_ascii=False), new_exp, new_rexp,
         now, platform, row["dedupe_key"]),
    )
    conn.commit()
    return True


def hidden_ro_accounts(conn: sqlite3.Connection) -> set[str]:
    """本工具里手动隐藏的 cockpit 只读账号（key: platform::account_id）。"""
    raw = meta_get(conn, "hidden_ro_accounts")
    try:
        arr = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        arr = []
    return set(x for x in arr if isinstance(x, str)) if isinstance(arr, list) else set()


def set_ro_hidden(conn: sqlite3.Connection, platform: str, account_id: str, hidden: bool = True):
    cur = hidden_ro_accounts(conn)
    key = f"{platform}::{account_id}"
    if hidden:
        cur.add(key)
    else:
        cur.discard(key)
    meta_set(conn, "hidden_ro_accounts", json.dumps(sorted(cur), ensure_ascii=False))


_RO_STATE_LOCK = threading.RLock()


def ro_checkin_state(conn: sqlite3.Connection) -> dict:
    """本工具给 cockpit 只读账号签到后留下的记录（key: platform::account_id）。"""
    raw = meta_get(conn, "ro_checkin_state")
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    if not isinstance(d, dict):
        return {}
    for key, state in d.items():
        if (key.startswith("huaweiyundao::") and isinstance(state, dict) and state.get("status") == "success"
                and _HUAWEI_PARTIAL_MESSAGE in str(state.get("message") or "")):
            state["status"] = "failed"
    return d


def set_ro_checkin_state(conn: sqlite3.Connection, platform: str, account_id: str,
                         date_str: str, status: str, credit=None, message: str | None = None):
    with _RO_STATE_LOCK:
        d = ro_checkin_state(conn)
        d[f"{platform}::{account_id}"] = {
            "date": date_str, "status": status, "credit": credit, "message": message,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        # 只保留最近两天的记录
        try:
            y = (datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)).date().isoformat()
        except Exception:
            y = date_str
        d = {k: v for k, v in d.items() if isinstance(v, dict) and (v.get("date") or "") >= y}
        meta_set(conn, "ro_checkin_state", json.dumps(d, ensure_ascii=False))


def clear_ro_checkin_state(conn: sqlite3.Connection, platform: str, account_id: str) -> bool:
    with _RO_STATE_LOCK:
        d = ro_checkin_state(conn)
        if d.pop(f"{platform}::{account_id}", None) is None:
            return False
        meta_set(conn, "ro_checkin_state", json.dumps(d, ensure_ascii=False))
        return True


def log_checkin(conn: sqlite3.Connection, platform: str, account_id: str, account_name: str,
                status: str, message: str = "", credit=None, action: str = "manual"):
    """为只读账号（Cockpit 托管）记录一次签到结果，供签到历史使用；同一天成功记录去重。"""
    now = datetime.now()
    today = now.date().isoformat()
    vals = (now.isoformat(timespec="seconds"), today, platform, account_id,
            account_name or account_id, action, status, (message or "")[:300], credit)
    if status in ("success", "already_checked"):
        # 单条 INSERT ... WHERE NOT EXISTS 在写锁内原子判重，避免并发请求重复写成功记录。
        conn.execute(
            "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name, action, status, message, credit)"
            " SELECT ?,?,?,?,?,?,?,?,?"
            " WHERE NOT EXISTS (SELECT 1 FROM checkin_logs WHERE account_id=? AND date=?"
            " AND status IN ('success','already_checked') LIMIT 1)",
            (*vals, account_id, today),
        )
    else:
        conn.execute(
            "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name, action, status, message, credit)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            vals,
        )
    conn.commit()


def account_checkin_logs(conn: sqlite3.Connection, account_id: str, limit: int = 40) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM checkin_logs WHERE account_id=? ORDER BY id DESC LIMIT ?", (account_id, limit)).fetchall()
    return [dict(r) for r in rows]


def account_meta(conn: sqlite3.Connection) -> dict:
    """账号展示用元数据（显示名称 alias / 标签 tag），key: platform::account_id。"""
    raw = meta_get(conn, "account_meta")
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


def set_account_meta(conn: sqlite3.Connection, platform: str, account_id: str,
                     alias: str | None = None, tag: str | None = None) -> dict:
    key = f"{platform}::{account_id}"
    d = account_meta(conn)
    item: dict = {}
    alias = str(alias or "").strip()[:40]
    tag = str(tag or "").strip()[:16]
    if alias:
        item["alias"] = alias
    if tag:
        item["tag"] = tag
    if item:
        d[key] = item
    else:
        d.pop(key, None)
    meta_set(conn, "account_meta", json.dumps(d, ensure_ascii=False))
    return item


def log_run(conn: sqlite3.Connection, kind: str, ok: bool, detail: str = ""):
    conn.execute(
        "INSERT OR REPLACE INTO runs (ts, kind, ok, detail) VALUES (?,?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), kind, int(ok), detail[:2000]),
    )
    conn.commit()

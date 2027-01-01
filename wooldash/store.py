"""SQLite 存储层：账号缓存、导入凭据、签到记录与配置（保留历史卡片表以兼容旧库）。"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, timedelta

from . import token_vault

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()
_RECENCY_LOCK = threading.RLock()
ACCOUNT_RECENCY_KEY = "account_recency"
CURRENT_ACCOUNT_KEY = "current_account_last_used"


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
  token_type TEXT,
  expires_at INTEGER DEFAULT 0,
  refresh_expires_at INTEGER DEFAULT 0,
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
  last_used INTEGER DEFAULT 0,
  last_switched_at INTEGER DEFAULT 0,
  plan_type TEXT,
  plan_reset_at INTEGER DEFAULT 0,
  status_reason TEXT,
  quota_query_last_error TEXT,
  quota_query_last_error_at INTEGER DEFAULT 0,
  usage_updated_at INTEGER DEFAULT 0,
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
  credit INTEGER,
  duration_ms INTEGER DEFAULT 0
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
        ("last_used", "INTEGER DEFAULT 0"),
        ("last_switched_at", "INTEGER DEFAULT 0"),
        ("plan_type", "TEXT"),
        ("plan_reset_at", "INTEGER DEFAULT 0"),
        ("status_reason", "TEXT"),
        ("quota_query_last_error", "TEXT"),
        ("quota_query_last_error_at", "INTEGER DEFAULT 0"),
        ("usage_updated_at", "INTEGER DEFAULT 0"),
        ("token_type", "TEXT"),
        ("expires_at", "INTEGER DEFAULT 0"),
        ("refresh_expires_at", "INTEGER DEFAULT 0"),
    ],
    "imported_accounts": [
        ("refresh_token", "TEXT"),
        ("refresh_expires_at", "INTEGER DEFAULT 0"),
        ("token_type", "TEXT DEFAULT 'Bearer'"),
    ],
    "checkin_logs": [
        ("duration_ms", "INTEGER DEFAULT 0"),
    ],
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    conn.commit()


_IMPORTED_SECRET_COLS = ("access_token", "refresh_token")
_IMPORTED_EXTRA_SECRETS = (
    "auth_raw", "profile_raw",
    "trae_auth_raw", "trae_profile_raw", "trae_entitlement_raw",
    "trae_usage_raw", "trae_server_raw",
)
_MANAGED_SECRET_COLS = ("access_token", "refresh_token", "device_key")


def _encrypt_secret(value) -> str:
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    if not text:
        return ""
    return token_vault.encrypt_text(text)


def _decrypt_secret(value) -> str:
    if not isinstance(value, str) or not value:
        return value or ""
    try:
        return token_vault.decrypt_text(value)
    except Exception as exc:
        try:
            print(f"[token-vault] 凭据解密失败，已按空值处理：{exc}", file=sys.stderr, flush=True)
        except Exception:
            pass
        return ""


def _encrypt_extra(extra) -> dict:
    if not isinstance(extra, dict):
        return {}
    out = dict(extra)
    for key in _IMPORTED_EXTRA_SECRETS:
        val = out.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, (dict, list)):
            out[key] = token_vault.encrypt_text(
                json.dumps(val, ensure_ascii=False, separators=(",", ":")))
        elif isinstance(val, str) and not token_vault.is_encrypted(val):
            out[key] = token_vault.encrypt_text(val)
    return out


def _decrypt_extra(extra) -> dict:
    if isinstance(extra, dict):
        out = dict(extra)
    else:
        out = {}
    for key in _IMPORTED_EXTRA_SECRETS:
        val = out.get(key)
        if isinstance(val, str) and token_vault.is_encrypted(val):
            plain = _decrypt_secret(val)
            try:
                out[key] = json.loads(plain)
            except Exception:
                out[key] = plain
    return out


def _refresh_raw_tokens(raw, access: str, refresh: str, expires_at: int,
                        refresh_expires_at: int, token_type: str, domain: str):
    """账号库 token 更新时同步原始会话快照里的令牌/有效期字段。"""
    if not isinstance(raw, dict):
        return raw
    out = copy.deepcopy(raw)
    now_ms = int(time.time() * 1000)
    exp_ms = int(expires_at or 0)
    if 0 < exp_ms < 10 ** 11:
        exp_ms *= 1000
    rexp_ms = int(refresh_expires_at or 0)
    if 0 < rexp_ms < 10 ** 11:
        rexp_ms *= 1000

    def apply(obj: dict, is_auth: bool, is_root: bool) -> None:
        if not isinstance(obj, dict):
            return
        prev_refresh = ""
        if isinstance(obj.get("refreshToken"), str):
            prev_refresh = obj["refreshToken"].strip()
        elif isinstance(obj.get("refresh_token"), str):
            prev_refresh = obj["refresh_token"].strip()
        rotated = bool(refresh and prev_refresh and refresh != prev_refresh)
        if access:
            if is_auth or "accessToken" in obj:
                prev = obj.get("accessToken")
                if is_root and isinstance(prev, str) and "+" in prev:
                    obj["accessToken"] = f"{prev.split('+', 1)[0]}+{access}"
                else:
                    obj["accessToken"] = access
            for key in ("access_token", "token"):
                if key in obj:
                    obj[key] = access
        if refresh:
            if is_auth or "refreshToken" in obj:
                obj["refreshToken"] = refresh
            if "refresh_token" in obj:
                obj["refresh_token"] = refresh
        if token_type:
            if is_auth or "tokenType" in obj:
                obj["tokenType"] = token_type
            if "token_type" in obj:
                obj["token_type"] = token_type
        if domain and (is_auth or "domain" in obj):
            obj["domain"] = domain
        if exp_ms:
            if is_auth or "expiresAt" in obj:
                obj["expiresAt"] = exp_ms
                obj["expiresIn"] = max(0, (exp_ms - now_ms) // 1000)
            if "expires_at" in obj:
                obj["expires_at"] = exp_ms
                if "expires_in" in obj:
                    obj["expires_in"] = max(0, (exp_ms - now_ms) // 1000)
        if rexp_ms > 0:
            if is_auth or "refreshExpiresAt" in obj:
                obj["refreshExpiresAt"] = rexp_ms
                obj["refreshExpiresIn"] = max(0, (rexp_ms - now_ms) // 1000)
            if "refresh_expires_at" in obj:
                obj["refresh_expires_at"] = rexp_ms
            if "refresh_expires_in" in obj:
                obj["refresh_expires_in"] = max(0, (rexp_ms - now_ms) // 1000)
        elif rotated:
            # refresh_token 已轮换但响应未给出新的刷新有效期：旧有效期不再适用。
            for key in ("refreshExpiresAt", "refreshExpiresIn",
                        "refresh_expires_at", "refresh_expires_in"):
                obj.pop(key, None)
        if is_auth or "lastRefreshTime" in obj:
            obj["lastRefreshTime"] = now_ms

    auth = out.get("auth")
    if isinstance(auth, dict):
        apply(auth, True, False)
        if any(k in out for k in ("accessToken", "access_token", "token",
                                  "refreshToken", "refresh_token", "expiresAt",
                                  "refreshExpiresAt", "tokenType", "domain")):
            apply(out, False, True)
    else:
        apply(out, False, True)
    return out


def encrypt_managed_fields(fields: dict) -> dict:
    """加密托管账号表（my_accounts）里的凭据列。"""
    if not isinstance(fields, dict):
        return {}
    out = dict(fields)
    for col in _MANAGED_SECRET_COLS:
        if col in out and out[col] is not None:
            out[col] = _encrypt_secret(out[col]) if out[col] else ""
    if "extra" in out and out["extra"] not in (None, ""):
        extra = out["extra"]
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except (TypeError, ValueError):
                extra = None
        if isinstance(extra, dict):
            out["extra"] = json.dumps(_encrypt_extra(extra), ensure_ascii=False)
    return out


def decrypt_managed_row(row) -> dict:
    """解密 my_accounts 行（透明还原为明文凭据）。"""
    d = dict(row) if row is not None else {}
    for col in _MANAGED_SECRET_COLS:
        if col in d and d[col]:
            d[col] = _decrypt_secret(d[col])
    if d.get("extra"):
        try:
            extra = json.loads(d["extra"]) if isinstance(d["extra"], str) else d["extra"]
            if isinstance(extra, dict):
                d["extra"] = json.dumps(_decrypt_extra(extra), ensure_ascii=False)
        except (TypeError, ValueError):
            pass
    return d


def _migrate_plaintext_secrets(conn: sqlite3.Connection) -> None:
    """旧库中明文凭据/原始会话快照在首次连接时迁移为加密存储。"""
    changed = False
    try:
        for row in conn.execute(
                "SELECT platform, dedupe_key, access_token, refresh_token, extra FROM imported_accounts").fetchall():
            acc_raw = row["access_token"] or ""
            ref_raw = row["refresh_token"] or ""
            try:
                extra_raw = json.loads(row["extra"] or "{}")
            except (TypeError, ValueError):
                extra_raw = {}
            if not isinstance(extra_raw, dict):
                extra_raw = {}
            extra_needs = False
            for key in _IMPORTED_EXTRA_SECRETS:
                val = extra_raw.get(key)
                if isinstance(val, (dict, list)):
                    extra_needs = True
                elif isinstance(val, str) and val and not token_vault.is_encrypted(val):
                    extra_needs = True
            acc_needs = bool(acc_raw) and not token_vault.is_encrypted(acc_raw)
            ref_needs = bool(ref_raw) and not token_vault.is_encrypted(ref_raw)
            if not (acc_needs or ref_needs or extra_needs):
                continue
            conn.execute(
                "UPDATE imported_accounts SET access_token = ?, refresh_token = ?, extra = ? "
                "WHERE platform = ? AND dedupe_key = ?",
                (acc_raw if not acc_needs else _encrypt_secret(acc_raw),
                 ref_raw if not ref_needs else _encrypt_secret(ref_raw),
                 json.dumps(_encrypt_extra(_decrypt_extra(extra_raw)), ensure_ascii=False),
                 row["platform"], row["dedupe_key"]),
            )
            changed = True
    except sqlite3.Error:
        pass
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(my_accounts)").fetchall()}
        secret_cols = [c for c in _MANAGED_SECRET_COLS if c in cols]
        if secret_cols:
            select_cols = ", ".join(["id"] + secret_cols)
            select_cols += ", extra"
            for row in conn.execute(f"SELECT {select_cols} FROM my_accounts").fetchall():
                updates = {}
                for col in secret_cols:
                    val = row[col] or ""
                    if val and not token_vault.is_encrypted(val):
                        updates[col] = _encrypt_secret(val)
                if not updates:
                    try:
                        extra = json.loads(row["extra"] or "{}")
                    except (TypeError, ValueError):
                        extra = {}
                    if isinstance(extra, dict) and _encrypt_extra(_decrypt_extra(extra)) != extra:
                        updates["extra"] = json.dumps(_encrypt_extra(extra), ensure_ascii=False)
                if not updates:
                    continue
                sets = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE my_accounts SET {sets} WHERE id = ?",
                    (*updates.values(), row["id"]),
                )
                changed = True
    except sqlite3.Error:
        pass
    if changed:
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
            _migrate_plaintext_secrets(conn)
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


def update_account_quota(conn: sqlite3.Connection, platform: str, account_id: str, quota: dict,
                         plan: str | None = None):
    """只更新某个只读账号的额度摘要，不重写整个平台；账号行尚未同步时先补一条占位记录。"""
    now = datetime.now().isoformat(timespec="seconds")
    if plan is None:
        conn.execute(
            "INSERT INTO accounts (platform, account_id, name, plan, quota, updated_at) VALUES (?,?,?,'',?,?)"
            " ON CONFLICT(platform, account_id) DO UPDATE SET quota=excluded.quota, updated_at=excluded.updated_at",
            (platform, account_id, account_id, json.dumps(quota, ensure_ascii=False), now),
        )
    else:
        conn.execute(
            "INSERT INTO accounts (platform, account_id, name, plan, quota, updated_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(platform, account_id) DO UPDATE SET plan=CASE WHEN excluded.plan <> ''"
            " THEN excluded.plan ELSE accounts.plan END, quota=excluded.quota, updated_at=excluded.updated_at",
            (platform, account_id, account_id, str(plan or ""), json.dumps(quota, ensure_ascii=False), now),
        )
    conn.commit()


def imported_accounts(conn: sqlite3.Connection, platform: str) -> list[dict]:
    """读取通过 JSON 导入保存的账号凭据（token / 原始会话在库中加密，读取时解密）。"""
    rows = conn.execute("SELECT * FROM imported_accounts WHERE platform = ?", (platform,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for col in _IMPORTED_SECRET_COLS:
            if d.get(col):
                d[col] = _decrypt_secret(d[col])
        try:
            parsed_extra = json.loads(d.get("extra") or "{}")
        except (TypeError, ValueError):
            parsed_extra = {}
        d["extra"] = _decrypt_extra(parsed_extra)
        out.append(d)
    return out


def save_imported_account(conn: sqlite3.Connection, platform: str, item: dict):
    """按平台 + dedupe_key 保存/覆盖一条导入账号（含 refresh_token 等长期登录凭据）。"""
    now = datetime.now().isoformat(timespec="seconds")
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    extra = dict(extra)
    raw_session = extra.get("auth_raw")
    if isinstance(raw_session, dict):
        item_access = str(item.get("access_token") or "")
        item_refresh = str(item.get("refresh_token") or "")
        if item_access or item_refresh:
            raw_auth = raw_session.get("auth") if isinstance(raw_session.get("auth"), dict) else raw_session
            def _raw_text(obj, *keys):
                for key in keys:
                    val = obj.get(key) if isinstance(obj, dict) else None
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                return ""
            raw_access = _raw_text(raw_auth, "accessToken", "access_token") or _raw_text(
                raw_session, "accessToken", "access_token", "token")
            raw_refresh = _raw_text(raw_auth, "refreshToken", "refresh_token") or _raw_text(
                raw_session, "refreshToken", "refresh_token")
            same_tokens = ((not item_access or raw_access == item_access)
                           and (not item_refresh or raw_refresh == item_refresh))
            if not same_tokens:
                extra["auth_raw"] = _refresh_raw_tokens(
                    raw_session, item_access, item_refresh,
                    int(item.get("expires_at") or 0), int(item.get("refresh_expires_at") or 0),
                    str(item.get("token_type") or "Bearer"), str(extra.get("domain") or ""))
    access = _encrypt_secret(item.get("access_token") or "")
    refresh = _encrypt_secret(item.get("refresh_token") or "")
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
         item.get("email") or "", access, refresh,
         item.get("token_type") or "Bearer",
         json.dumps(_encrypt_extra(extra), ensure_ascii=False),
         int(item.get("expires_at") or 0), int(item.get("refresh_expires_at") or 0), now, now),
    )
    conn.commit()


def update_imported_extra(conn: sqlite3.Connection, platform: str, extra_patch: dict,
                          dedupe_key: str | None = None, account_id: str | None = None) -> bool:
    """仅更新已导入账号的 extra（原始会话快照 / 元数据），保留凭据列不动。"""
    if not isinstance(extra_patch, dict) or not extra_patch:
        return False
    key = dedupe_key or account_id
    if not key:
        return False
    row = conn.execute(
        "SELECT * FROM imported_accounts WHERE platform = ? AND dedupe_key = ?",
        (platform, key),
    ).fetchone()
    if row is None and account_id:
        row = conn.execute(
            "SELECT * FROM imported_accounts WHERE platform = ? AND account_id = ?",
            (platform, account_id),
        ).fetchone()
    if row is None and dedupe_key == account_id:
        return False
    if row is None:
        # 兼容调用方只拿到 uid 的情形
        hits = conn.execute(
            "SELECT * FROM imported_accounts WHERE platform = ? AND uid = ?",
            (platform, key),
        ).fetchall()
        # 同 UID 可能对应多个企业租户：仅在唯一命中时才按 UID 回退，绝不猜测租户。
        row = hits[0] if len(hits) == 1 else None
    if row is None:
        return False
    try:
        extra = _decrypt_extra(json.loads(row["extra"] or "{}"))
    except (TypeError, ValueError):
        extra = {}
    extra.update(extra_patch)
    conn.execute(
        "UPDATE imported_accounts SET extra = ?, updated_at = ? WHERE platform = ? AND dedupe_key = ?",
        (json.dumps(_encrypt_extra(extra), ensure_ascii=False),
         datetime.now().isoformat(timespec="seconds"), platform, row["dedupe_key"]),
    )
    conn.commit()
    return True


def update_imported_profile(conn: sqlite3.Connection, platform: str, profile: dict,
                            dedupe_key: str | None = None, account_id: str | None = None) -> bool:
    """更新已导入账号的身份展示字段；空值不覆盖已有资料。"""
    if not isinstance(profile, dict) or not profile:
        return False
    key = dedupe_key or account_id
    if not key:
        return False
    row = conn.execute(
        "SELECT * FROM imported_accounts WHERE platform = ? AND dedupe_key = ?",
        (platform, key),
    ).fetchone()
    if row is None and account_id:
        row = conn.execute(
            "SELECT * FROM imported_accounts WHERE platform = ? AND account_id = ?",
            (platform, account_id),
        ).fetchone()
    if row is None and dedupe_key == account_id:
        return False
    if row is None:
        hits = conn.execute(
            "SELECT * FROM imported_accounts WHERE platform = ? AND uid = ?",
            (platform, key),
        ).fetchall()
        row = hits[0] if len(hits) == 1 else None
    if row is None:
        return False
    fields: dict[str, str] = {}
    for column in ("uid", "name", "email"):
        value = profile.get(column)
        if isinstance(value, str) and value.strip():
            fields[column] = value.strip()
    if not fields:
        return False
    assignments = ", ".join(f"{column} = ?" for column in fields)
    conn.execute(
        f"UPDATE imported_accounts SET {assignments}, updated_at = ?"
        " WHERE platform = ? AND dedupe_key = ?",
        (*fields.values(), datetime.now().isoformat(timespec="seconds"),
         platform, row["dedupe_key"]),
    )
    conn.commit()
    return True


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
        extra = _decrypt_extra(json.loads(row["extra"] or "{}"))
    except (TypeError, ValueError):
        extra = {}
    token_extra = token.get("extra") if isinstance(token.get("extra"), dict) else {}
    if token.get("domain"):
        extra["domain"] = str(token.get("domain") or "")
    if token_extra:
        extra.update(token_extra)
    if token.get("refreshed_at"):
        extra["token_refreshed_at"] = token["refreshed_at"]
    def _text(v) -> str:
        return v.strip() if isinstance(v, str) else ""
    in_access = _text(token.get("access_token"))
    in_refresh = _text(token.get("refresh_token"))
    # 与 save_imported_account 保持同一保护策略：空 access/refresh 不覆盖已有凭据与到期时间。
    old_access = _decrypt_secret(row["access_token"] or "")
    old_refresh = _decrypt_secret(row["refresh_token"] or "")
    if in_access:
        new_access = in_access
        new_exp = int(token.get("expires_at") if token.get("expires_at") is not None else (row["expires_at"] or 0))
    else:
        new_access = old_access
        new_exp = int(row["expires_at"] or 0)
    if in_refresh:
        new_refresh = in_refresh
        new_rexp = int(token.get("refresh_expires_at")
                       if token.get("refresh_expires_at") is not None else (row["refresh_expires_at"] or 0))
    else:
        new_refresh = old_refresh
        new_rexp = int(row["refresh_expires_at"] or 0)
    token_type = token.get("token_type") or row["token_type"] or "Bearer"
    domain = str(extra.get("domain") or "")
    if isinstance(extra.get("auth_raw"), dict):
        extra["auth_raw"] = _refresh_raw_tokens(
            extra["auth_raw"], new_access, new_refresh, new_exp, new_rexp, token_type, domain)
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "UPDATE imported_accounts SET access_token = ?, refresh_token = ?, token_type = ?, extra = ?,"
        " expires_at = ?, refresh_expires_at = ?, updated_at = ? WHERE platform = ? AND dedupe_key = ?",
        (_encrypt_secret(new_access), _encrypt_secret(new_refresh), token_type,
         json.dumps(_encrypt_extra(extra), ensure_ascii=False), new_exp, new_rexp,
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
    return d


def set_ro_checkin_state(conn: sqlite3.Connection, platform: str, account_id: str,
                         date_str: str, status: str, credit=None, message: str | None = None,
                         extra: dict | None = None):
    with _RO_STATE_LOCK:
        d = ro_checkin_state(conn)
        key = f"{platform}::{account_id}"
        previous = d.get(key) if isinstance(d.get(key), dict) else {}
        record = dict(previous)
        record.update({
            "date": date_str, "status": status, "credit": credit, "message": message,
            "at": datetime.now().isoformat(timespec="seconds"),
        })
        if isinstance(extra, dict):
            record.update({k: copy.deepcopy(v) for k, v in extra.items() if v is not None})
        d[key] = record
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


_WB_CONTEXT_LOCK = threading.RLock()
WB_ACCOUNT_CONTEXT_KEY = "wb_account_context"


def _wb_context_key(uid: str, enterprise_id: str = "") -> str:
    return f"{str(uid or '').strip()}\x1f{str(enterprise_id or '').strip()}"


def wb_account_context(conn: sqlite3.Connection) -> dict:
    """WorkBuddy 系列的补充资料缓存（资料 / dosage / payment / usage），不保存令牌。"""
    raw = meta_get(conn, WB_ACCOUNT_CONTEXT_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def set_wb_account_context(conn: sqlite3.Connection, platform: str,
                           uid: str, enterprise_id: str, patch: dict) -> None:
    if not platform or not uid or not isinstance(patch, dict):
        return
    with _WB_CONTEXT_LOCK:
        data = wb_account_context(conn)
        by_platform = data.get(platform) if isinstance(data.get(platform), dict) else {}
        key = _wb_context_key(uid, enterprise_id)
        cur = by_platform.get(key) if isinstance(by_platform.get(key), dict) else {}
        cur = dict(cur)
        for name, value in patch.items():
            if name in ("last_checkin_time", "checkin_streak", "checkin_rewards",
                        "checkin_dates", "streak_bonus_days", "streak_bonus_credit"):
                if value is not None:
                    cur[name] = copy.deepcopy(value)
            elif value not in (None, "", {}, []):
                cur[name] = copy.deepcopy(value)
        by_platform[key] = cur
        data[platform] = by_platform
        meta_set(conn, WB_ACCOUNT_CONTEXT_KEY, json.dumps(data, ensure_ascii=False))


def log_checkin(conn: sqlite3.Connection, platform: str, account_id: str, account_name: str,
                status: str, message: str = "", credit=None, action: str = "manual",
                duration_ms: int = 0):
    """为只读账号（Cockpit 托管）记录一次签到结果，供签到历史使用；同一天成功记录去重。"""
    now = datetime.now()
    today = now.date().isoformat()
    try:
        duration = max(0, int(duration_ms or 0))
    except (TypeError, ValueError):
        duration = 0
    vals = (now.isoformat(timespec="seconds"), today, platform, account_id,
            account_name or account_id, action, status, (message or "")[:300], credit, duration)
    if status in ("success", "already_checked"):
        # 单条 INSERT ... WHERE NOT EXISTS 在写锁内原子判重，避免并发请求重复写成功记录。
        conn.execute(
            "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name, action, status, message, credit, duration_ms)"
            " SELECT ?,?,?,?,?,?,?,?,?,?"
            " WHERE NOT EXISTS (SELECT 1 FROM checkin_logs WHERE platform=? AND account_id=? AND date=?"
            " AND status IN ('success','already_checked') LIMIT 1)",
            (*vals, platform, account_id, today),
        )
    else:
        conn.execute(
            "INSERT INTO checkin_logs (ts, date, platform, account_id, account_name, action, status, message, credit, duration_ms)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            vals,
        )
    conn.commit()


def account_checkin_logs(conn: sqlite3.Connection, account_id: str, limit: int = 40,
                         platform: str = "") -> list[dict]:
    plat = str(platform or "").strip()
    if plat:
        rows = conn.execute(
            "SELECT * FROM checkin_logs WHERE account_id=? AND platform=? ORDER BY id DESC LIMIT ?",
            (account_id, plat, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM checkin_logs WHERE account_id=? ORDER BY id DESC LIMIT ?", (account_id, limit)).fetchall()
    return [dict(r) for r in rows]


def clear_checkin_logs(conn: sqlite3.Connection) -> int:
    """清空签到日志（对齐 Cockpit clear_workbuddy_auto_checkin_logs）。"""
    cur = conn.execute("DELETE FROM checkin_logs")
    conn.commit()
    return int(cur.rowcount or 0)


def delete_imported_accounts(conn: sqlite3.Connection, platform: str,
                             account_ids: list[str]) -> dict:
    """按账号 ID 删除本工具账号库里保存的导入凭据（对齐 Cockpit remove_account(s)）。"""
    wanted = [str(a).strip() for a in (account_ids or []) if str(a).strip()]
    if not wanted:
        return {"deleted": [], "missing": []}
    deleted, missing = [], []
    for acc_id in dict.fromkeys(wanted):
        cur = conn.execute(
            "DELETE FROM imported_accounts WHERE platform = ? AND (account_id = ? OR dedupe_key = ?)",
            (platform, acc_id, acc_id),
        )
        if cur.rowcount:
            deleted.append(acc_id)
        else:
            missing.append(acc_id)
    conn.commit()
    return {"deleted": deleted, "missing": missing}


def account_meta(conn: sqlite3.Connection) -> dict:
    """账号展示用元数据（显示名称 alias / 标签 tags），key: platform::account_id。"""
    raw = meta_get(conn, "account_meta")
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    if not isinstance(d, dict):
        return {}
    for item in d.values():
        if isinstance(item, dict):
            tags = item.get("tags")
            if not isinstance(tags, list) or not tags:
                legacy = str(item.get("tag") or "").strip()
                item["tags"] = [legacy] if legacy else []
    return d


def set_account_meta(conn: sqlite3.Connection, platform: str, account_id: str,
                     alias: str | None = None, tag: str | None = None,
                     tags: list | str | None = None) -> dict:
    key = f"{platform}::{account_id}"
    d = account_meta(conn)
    item: dict = {}
    alias = str(alias or "").strip()[:40]
    raw_tags: list[str] = []
    for src in (tags, tag):
        if isinstance(src, str):
            raw_tags.extend(part.strip() for part in src.replace("，", ",").split(","))
        elif isinstance(src, (list, tuple)):
            raw_tags.extend(str(part).strip() for part in src)
    cleaned: list[str] = []
    for value in raw_tags:
        value = value[:16]
        if value and value not in cleaned:
            cleaned.append(value)
    cleaned = cleaned[:8]
    if alias:
        item["alias"] = alias
    if cleaned:
        item["tags"] = cleaned
        item["tag"] = cleaned[0]
    if item:
        d[key] = item
    else:
        d.pop(key, None)
    meta_set(conn, "account_meta", json.dumps(d, ensure_ascii=False))
    touch_account_recency(conn, platform, account_id)
    return item


def account_recency(conn: sqlite3.Connection) -> dict[str, dict]:
    """账号最近使用时间（对齐 Cockpit last_used / last_switched_at），key: platform::account_id。"""
    raw = meta_get(conn, ACCOUNT_RECENCY_KEY)
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    if not isinstance(d, dict):
        return {}
    out: dict[str, dict] = {}
    for key, value in d.items():
        if isinstance(value, dict):
            item = {}
            for field in ("last_used", "last_switched_at"):
                try:
                    item[field] = int(value.get(field) or 0)
                except (TypeError, ValueError):
                    item[field] = 0
            if item["last_used"] or item["last_switched_at"]:
                out[str(key)] = item
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            ts = int(value)
            if ts > 0:
                out[str(key)] = {"last_used": ts, "last_switched_at": 0}
    return out


def touch_account_recency(conn: sqlite3.Connection, platform: str, account_id: str,
                          *, used: bool = True, switched: bool = False,
                          ts: int | None = None) -> dict:
    """记录账号最近使用 / 最近切号时间；用于账号列表按 last_used 降序排列。"""
    aid = str(account_id or "").strip()
    if not platform or not aid:
        return {}
    now = int(ts if ts is not None else time.time())
    key = f"{platform}::{aid}"
    with _RECENCY_LOCK:
        d = account_recency(conn)
        item = dict(d.get(key) or {"last_used": 0, "last_switched_at": 0})
        if used:
            item["last_used"] = max(int(item.get("last_used") or 0), now)
        if switched:
            item["last_switched_at"] = max(int(item.get("last_switched_at") or 0), now)
            item["last_used"] = max(int(item.get("last_used") or 0), now)
        d[key] = item
        meta_set(conn, ACCOUNT_RECENCY_KEY, json.dumps(d, ensure_ascii=False))
    try:
        sets: list[str] = []
        args: list = []
        if used:
            sets.append("last_used = MAX(COALESCE(last_used, 0), ?)")
            args.append(now)
        if switched:
            sets.append("last_switched_at = MAX(COALESCE(last_switched_at, 0), ?)")
            args.append(now)
        if sets:
            args.extend((platform, aid))
            conn.execute(
                f"UPDATE my_accounts SET {', '.join(sets)} WHERE platform = ? AND id = ?",
                args,
            )
            conn.commit()
    except sqlite3.Error:
        pass
    return item


def rename_account_recency(conn: sqlite3.Connection, platform: str, old_id: str,
                           new_id: str) -> None:
    old = str(old_id or "").strip()
    new = str(new_id or "").strip()
    if not old or not new or old == new:
        return
    with _RECENCY_LOCK:
        d = account_recency(conn)
        old_key, new_key = f"{platform}::{old}", f"{platform}::{new}"
        old_val = d.pop(old_key, None)
        if not isinstance(old_val, dict):
            return
        cur = d.get(new_key) if isinstance(d.get(new_key), dict) else {}
        d[new_key] = {
            "last_used": max(int(old_val.get("last_used") or 0), int(cur.get("last_used") or 0)),
            "last_switched_at": max(int(old_val.get("last_switched_at") or 0),
                                    int(cur.get("last_switched_at") or 0)),
        }
        meta_set(conn, ACCOUNT_RECENCY_KEY, json.dumps(d, ensure_ascii=False))


def migrate_account_identity(conn: sqlite3.Connection, platform: str, old_id: str,
                             new_id: str) -> None:
    """账号卡片 ID 变化时迁移备注 / 标签 / 额度缓存 / 签到状态 / 最近使用时间。"""
    old = str(old_id or "").strip()
    new = str(new_id or "").strip()
    if not old or not new or old == new:
        return
    old_key = f"{platform}::{old}"
    new_key = f"{platform}::{new}"
    meta = account_meta(conn)
    old_meta = meta.get(old_key)
    if isinstance(old_meta, dict) and old_meta and new_key not in meta:
        meta[new_key] = old_meta
        meta_set(conn, "account_meta", json.dumps(meta, ensure_ascii=False))
    ro_state = ro_checkin_state(conn)
    old_ro = ro_state.get(old_key)
    if isinstance(old_ro, dict) and old_ro and new_key not in ro_state:
        ro_state[new_key] = old_ro
        meta_set(conn, "ro_checkin_state", json.dumps(ro_state, ensure_ascii=False))
    conn.execute(
        "UPDATE checkin_logs SET account_id = ? WHERE platform = ? AND account_id = ?",
        (new, platform, old),
    )
    has_new = conn.execute(
        "SELECT 1 FROM accounts WHERE platform = ? AND account_id = ?", (platform, new)
    ).fetchone()
    if not has_new:
        conn.execute(
            "UPDATE accounts SET account_id = ? WHERE platform = ? AND account_id = ?",
            (new, platform, old),
        )
    conn.commit()
    rename_account_recency(conn, platform, old, new)


def log_run(conn: sqlite3.Connection, kind: str, ok: bool, detail: str = ""):
    conn.execute(
        "INSERT OR REPLACE INTO runs (ts, kind, ok, detail) VALUES (?,?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), kind, int(ok), detail[:2000]),
    )
    conn.commit()

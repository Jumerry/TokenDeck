"""TokenDeck 测试公共设施：隔离数据目录、临时客户端路径与缓存清理。

所有测试均只操作临时目录中的合成数据，不读取/不修改真实的 `data/wool.db`
或本机客户端登录态（各平台路径环境变量默认指向不存在的临时文件）。
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from wooldash import (  # noqa: E402
    apps, cockpit, codebuddy_ext, doubao, mm, mm_oauth, oauth_login, report,
    scheduler, sessions, store, trae, transfer, wb,
    wb_session_sync, xiaohuanxiong,
)

_ENV_KEYS = (
    "WOOL_DATA_DIR",
    "WOOL_SESSION_BACKUP_DIR",
    "WOOL_ALLOW_REBIND_WHILE_RUNNING",
    "TRAE_STATE_JSON",
    "CODEBUDDY_CONFIG_DIR",
    "MINIMAX_AUTH_JSON",
    "MINIMAX_IDENTITY_JSON",
    "MINIMAX_DATA_DIR",
    "MAVIS_DATA_DIR",
    "DATA_DIR",
    "MINIMAX_CLIENT_RUNNING",
    "XIAOHUANXIONG_AUTH_JSON",
    "DOUBAO_USER_DATA_DIR",
    "DOUBAO_PROFILE",
    "DOUBAO_CLIENT_VERSION",
    "DOUBAO_PC_VERSION",
    "APPDATA",
    "LOCALAPPDATA",
)


def clear_caches() -> None:
    """清空各模块的内存缓存，避免测试间互相污染。"""
    for fn in (wb.clear_cache, mm.clear_cache, xiaohuanxiong.clear_cache, doubao.clear_cache):
        try:
            fn()
        except Exception:
            pass
    for d in (
        wb._CACHE, getattr(wb, "_FILE_CACHE", {}), mm._LOCAL_CACHE, trae._LOCAL_CACHE,
        xiaohuanxiong._LOCAL_CACHE, transfer._CACHE, apps._CACHE,
        apps._WIN_INDEX, scheduler._RO_ACC_CACHE, sessions._ACCT_CACHE,
        wb._LAST_FORCE_REFRESH, oauth_login._PENDING, mm_oauth._SESSIONS,
        trae._sessions,
        xiaohuanxiong._CLAIM_SESSIONS, xiaohuanxiong._LOGIN_SESSIONS,
        cockpit._EVIDENCE_CACHE, doubao._LOCAL_CACHE, doubao._PROFILE_CACHE,
        doubao._KEY_PW, doubao._KEY_RETRY, doubao._CHECKIN_LOCKS,
    ):
        try:
            d.clear()
        except Exception:
            pass
    scheduler.reset_state()
    try:
        xiaohuanxiong.reset_auto_open_state()
    except Exception:
        pass
    try:
        from wooldash import wb_desktop_crypto
        wb_desktop_crypto.clear_cache()
    except Exception:
        pass
    try:
        from wooldash import token_vault
        token_vault.clear_cache()
    except Exception:
        pass
    report.clear_current_accounts_cache()
    try:
        wb_session_sync._RUNNING_PROC_CACHE["out"] = set()
        wb_session_sync._RUNNING_PROC_CACHE["at"] = 0.0
        wb_session_sync._ACTIVE_JOURNALS.clear()
    except Exception:
        pass


def fake_jwt(claims: dict) -> str:
    """构造仅含 payload 的假 JWT（不用于签名校验，仅本地解析测试）。"""
    def _b64(obj) -> str:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}.sig"


def write_json(path: str, obj) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False)


def read_json(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def make_sqlite(path: str, script: str, params: tuple = ()) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        if params:
            conn.execute(script, params)
        else:
            conn.executescript(script)
        conn.commit()
    finally:
        conn.close()


class IsolatedCase(unittest.TestCase):
    """为每个用例准备独立的临时数据目录与平台本机路径。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="tokendeck-test-")
        self.root = self._tmp.name
        self.home = os.path.join(self.root, "home")
        self.data = os.path.join(self.root, "data")
        self.backups = os.path.join(self.root, "backups")
        os.makedirs(self.home, exist_ok=True)
        os.makedirs(self.data, exist_ok=True)

        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        os.environ.update({
            "WOOL_DATA_DIR": self.data,
            "WOOL_SESSION_BACKUP_DIR": self.backups,
            "WOOL_ALLOW_REBIND_WHILE_RUNNING": "1",
            "TRAE_STATE_JSON": os.path.join(self.root, "missing-trae.json"),
            "CODEBUDDY_CONFIG_DIR": os.path.join(self.root, "codebuddy"),
            "MINIMAX_AUTH_JSON": os.path.join(self.root, "missing-mm.json"),
            "MINIMAX_IDENTITY_JSON": os.path.join(self.root, "missing-mm-id.json"),
            "MINIMAX_DATA_DIR": os.path.join(self.root, "mm-data"),
            "MAVIS_DATA_DIR": "",
            "DATA_DIR": "",
            "MINIMAX_CLIENT_RUNNING": "0",
            "XIAOHUANXIONG_AUTH_JSON": os.path.join(self.root, "missing-xhx.json"),
            "DOUBAO_USER_DATA_DIR": os.path.join(self.root, "missing-doubao"),
            "DOUBAO_PROFILE": "",
            "DOUBAO_CLIENT_VERSION": "",
            "DOUBAO_PC_VERSION": "",
            # Windows 下 ospaths 优先读取这两个变量；指向临时目录才能保证用例真正隔离
            "APPDATA": os.path.join(self.root, "appdata-roaming"),
            "LOCALAPPDATA": os.path.join(self.root, "appdata-local"),
        })

        self._saved_store = (store.DATA_DIR, store.DB_PATH, set(store._INITIALIZED))
        store.DATA_DIR = self.data
        store.DB_PATH = os.path.join(self.data, "wool.db")

        self._saved_transfer = (
            transfer.COCKPIT_DIR, transfer.TRAE_DIR, transfer.KEY_FILE, transfer.EXPORT_DIR
        )
        transfer.COCKPIT_DIR = os.path.join(self.root, "cockpit")
        transfer.TRAE_DIR = os.path.join(transfer.COCKPIT_DIR, "trae_accounts")
        transfer.KEY_FILE = os.path.join(transfer.COCKPIT_DIR, "secure-account-storage.key")
        transfer.EXPORT_DIR = os.path.join(self.root, "exports")

        self._saved_wb = (wb.SHARED_AUTH_DIR, dict(wb.LOCAL_AUTH_PATHS), wb.STATE_DB_OVERRIDE)
        wb.SHARED_AUTH_DIR = os.path.join(self.root, "shared-auth")
        wb.LOCAL_AUTH_PATHS = {
            p: (os.path.join(self.root, f"local-{p}-auth.info"),) for p in wb.SUPPORTED
        }
        wb.STATE_DB_OVERRIDE = {}

        self._saved_ext = (
            codebuddy_ext.VSCODE_DATA_ROOTS_OVERRIDE,
            codebuddy_ext.JETBRAINS_CONFIG_ROOT_OVERRIDE,
            codebuddy_ext.JETBRAINS_PLUGIN_ROOT_OVERRIDE,
        )
        codebuddy_ext.VSCODE_DATA_ROOTS_OVERRIDE = ()
        codebuddy_ext.JETBRAINS_CONFIG_ROOT_OVERRIDE = os.path.join(self.root, "no-jetbrains")
        codebuddy_ext.JETBRAINS_PLUGIN_ROOT_OVERRIDE = os.path.join(
            self.root, "no-jetbrains-plugins")

        clear_caches()

    def tearDown(self) -> None:
        clear_caches()
        store.DATA_DIR = self._saved_store[0]
        store.DB_PATH = self._saved_store[1]
        store._INITIALIZED.clear()
        store._INITIALIZED.update(self._saved_store[2])
        transfer.COCKPIT_DIR, transfer.TRAE_DIR, transfer.KEY_FILE, transfer.EXPORT_DIR = self._saved_transfer
        wb.SHARED_AUTH_DIR = self._saved_wb[0]
        wb.LOCAL_AUTH_PATHS = self._saved_wb[1]
        wb.STATE_DB_OVERRIDE = self._saved_wb[2]
        (codebuddy_ext.VSCODE_DATA_ROOTS_OVERRIDE,
         codebuddy_ext.JETBRAINS_CONFIG_ROOT_OVERRIDE,
         codebuddy_ext.JETBRAINS_PLUGIN_ROOT_OVERRIDE) = self._saved_ext
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            self._tmp.cleanup()
        except Exception:
            pass

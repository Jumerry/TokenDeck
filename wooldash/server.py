"""本地服务：只监听 127.0.0.1。"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
from datetime import date, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler

from . import (account_switch, accounts, apps, checkin_migration, cockpit, convert, doubao, instances,
               logs as logs_mod, mm, mm_oauth, model_probe, oauth_login, platform_refresh, report,
               scheduler, sessions, store, token_keeper, trae, transfer, updater, wb, xiaohuanxiong)
from .local_http import LoopbackHTTPServer

def _resolve_web_dir() -> str:
    """定位 web 资源：兼容源码运行、PyInstaller onedir / onefile 打包。"""
    candidates: list[str] = []
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", "")
        if base:
            candidates.append(os.path.join(base, "web"))
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "web"))
        candidates.append(os.path.join(exe_dir, "_internal", "web"))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(root, "web"))
    # 打包后的应用只保留内置后端时，源码 python 兜底也可复用 backend/*/_internal/web
    for arch in ("macos-arm64", "macos-x86_64"):
        candidates.append(os.path.join(root, "backend", arch, "_internal", "web"))
    for cand in candidates:
        if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "index.html")):
            return cand
    return candidates[-1]


WEB_DIR = _resolve_web_dir()
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
        ".png": "image/png", ".webp": "image/webp", ".ico": "image/x-icon"}
_sync_lock = threading.Lock()

# 进程级会话令牌：前端页面加载时写入 HttpOnly + SameSite=Strict Cookie，
# 其它本地进程直接调用 /api/* 需携带 X-Token 或该 Cookie（/api/ping 豁免）。
_TOKEN_LOCK = threading.Lock()
_SESSION_TOKEN = ""


def session_token() -> str:
    global _SESSION_TOKEN
    if not _SESSION_TOKEN:
        with _TOKEN_LOCK:
            if not _SESSION_TOKEN:
                _SESSION_TOKEN = secrets.token_urlsafe(32)
    return _SESSION_TOKEN


def rotate_session_token() -> str:
    """重新生成会话令牌（新进程启动或测试时调用）。"""
    global _SESSION_TOKEN
    with _TOKEN_LOCK:
        _SESSION_TOKEN = secrets.token_urlsafe(32)
    return _SESSION_TOKEN


def _rt_log(msg: str) -> None:
    """写入运行日志（由 App 壳重定向到 data/app-backend.log）。"""
    try:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)
    except Exception:
        pass


def _app_overrides(conn) -> dict:
    raw = store.meta_get(conn, "app_paths")
    try:
        d = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


def _store_app_override(conn, platform: str, path: str) -> dict:
    d = _app_overrides(conn)
    if path:
        d[platform] = path
    else:
        d.pop(platform, None)
    store.meta_set(conn, "app_paths", json.dumps(d, ensure_ascii=False))
    return d


class Handler(BaseHTTPRequestHandler):
    server_version = "wooldash"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str, set_cookie: bool = False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if set_cookie:
            self.send_header("Set-Cookie",
                             f"td_token={session_token()}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200):
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _forbidden_reason(self, *, post: bool = False) -> str:
        """校验请求来源，防止恶意网页通过 CSRF / DNS rebinding 访问本机服务。"""
        host_hdr = (self.headers.get("Host") or "").strip()
        srv_port = 0
        try:
            if self.server and getattr(self.server, "server_address", None):
                srv_port = int(self.server.server_address[1])
        except (TypeError, ValueError):
            srv_port = 0
        if not host_hdr:
            return "缺少 Host 头"
        host, port = host_hdr, ""
        if host.startswith("["):
            end = host.find("]")
            if end < 0:
                return "Host 无效"
            host, rest = host[:end + 1], host[end + 1:]
            port = rest[1:] if rest.startswith(":") else ""
        elif ":" in host:
            host, _, port = host.rpartition(":")
        if host.lower() not in ("127.0.0.1", "localhost", "[::1]"):
            return "Host 非本机回环地址"
        if srv_port and srv_port != 80:
            if not port or not port.isdigit() or int(port) != srv_port:
                return "Host 端口不匹配"
        elif port and (not port.isdigit() or (srv_port and int(port) != srv_port)):
            return "Host 端口不匹配"

        def _same_origin(value: str) -> bool:
            try:
                u = urllib.parse.urlsplit(value)
            except ValueError:
                return False
            if u.scheme not in ("http", "https"):
                return False
            if (u.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
                return False
            try:
                eff_port = u.port or (443 if u.scheme == "https" else 80)
            except ValueError:
                return False
            if srv_port and eff_port != srv_port:
                return False
            return True

        origin = (self.headers.get("Origin") or "").strip()
        if origin and not _same_origin(origin):
            return "Origin 非同源"
        referer = (self.headers.get("Referer") or "").strip()
        if referer and not _same_origin(referer):
            return "Referer 非同源"
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return "Sec-Fetch-Site 非同源"
        if post:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return "POST 仅接受 application/json"
        return ""

    def _drain_request_body(self) -> None:
        """读掉尚未消费的请求体。

        响应后 BaseHTTPRequestHandler 会关闭连接，此时内核缓冲区里还有未读的 POST body
        时 Windows 会发 TCP RST，客户端可能在读到 403 前就报 ConnectionAbortedError。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        remaining = min(max(length, 0), 1 << 20)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 64 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
        except Exception:
            pass

    def _guard_request(self, *, post: bool = False) -> bool:
        reason = self._forbidden_reason(post=post)
        if reason:
            self._drain_request_body()
            self._json({"ok": False, "error": f"forbidden: {reason}"}, 403)
            return False
        return True

    def _has_session_token(self) -> bool:
        expected = session_token()
        hdr = (self.headers.get("X-Token") or "").strip()
        if hdr and hmac.compare_digest(hdr, expected):
            return True
        raw = self.headers.get("Cookie") or ""
        if raw:
            try:
                jar = SimpleCookie()
                jar.load(raw)
                morsel = jar.get("td_token")
                if morsel is not None and hmac.compare_digest(str(morsel.value or ""), expected):
                    return True
            except Exception:
                pass
        return False

    def _guard_api_token(self) -> bool:
        if self._has_session_token():
            return True
        self._drain_request_body()
        self._json({"ok": False, "code": "session_required",
                    "error": "forbidden: missing or invalid session token"}, 403)
        return False

    # ---------- GET ----------

    def do_GET(self):
        if not self._guard_request():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # /api/ping 供桌面壳探活，不要求会话令牌；其余 /api/* 需通过令牌校验
        if path.startswith("/api/") and path != "/api/ping":
            if not self._guard_api_token():
                return

        if path == "/api/ping":
            self._json({"ok": True})
            return

        if path == "/api/overview":
            conn = store.connect()
            try:
                self._json(report.build_overview(conn))
            finally:
                conn.close()
            return

        if path == "/api/digest":
            conn = store.connect()
            try:
                self._json({"text": report.digest(conn)})
            finally:
                conn.close()
            return

        if path == "/api/accounts":
            conn = store.connect()
            try:
                ameta = store.account_meta(conn)
                recency = store.account_recency(conn)
                current_uids = report.current_account_uids()
                current_idents = report.current_account_identities()
                managed = []
                for a in accounts.list_accounts(conn):
                    m = ameta.get(f"{a['platform']}::{a['id']}") or {}
                    rec = recency.get(f"{a['platform']}::{a['id']}") or {}
                    item = {**a, "alias": m.get("alias") or "",
                            "tag": m.get("tag") or "",
                            "tags": list(m.get("tags") or ([m["tag"]] if m.get("tag") else [])),
                            "last_used": max(int(a.get("last_used") or 0),
                                             int(rec.get("last_used") or 0)),
                            "last_switched_at": max(int(a.get("last_switched_at") or 0),
                                                    int(rec.get("last_switched_at") or 0))}
                    cd = item.get("credit_detail") if isinstance(item.get("credit_detail"), dict) else {}
                    monthly = cd.get("monthly") if isinstance(cd.get("monthly"), dict) else {}
                    item["reset_at"] = cd.get("reset_at") or monthly.get("reset_at") or monthly.get("expire_at") or None
                    item["current"] = report.account_is_current(
                        item.get("platform"), item.get("id"), item.get("uid"), current_uids,
                        enterprise_id=item.get("enterprise_id"),
                        current_identities=current_idents)
                    managed.append(item)
                managed.sort(key=lambda x: -int(x.get("last_used") or 0))
                hidden = store.hidden_ro_accounts(conn)
                cockpit_view = []
                for plat, rows in store.load_accounts(conn).items():
                    if plat in report.EXCLUDED_PLATFORMS:
                        continue
                    if hidden:
                        rows = [r for r in rows if f"{plat}::{r['account_id']}" not in hidden]
                    rows = sorted(rows, key=lambda r: -int(
                        (recency.get(f"{plat}::{r.get('account_id')}") or {}).get("last_used") or 0))
                    cockpit_view.append({"platform": plat, "label": report.label(plat), "count": len(rows),
                                         "names": [r["name"] for r in rows]})
                cockpit_view.sort(key=lambda x: -x["count"])
            finally:
                conn.close()
            self._json({"managed": managed, "cockpit": cockpit_view})
            return

        if path == "/api/apps":
            conn = store.connect()
            try:
                app_paths = _app_overrides(conn)
            finally:
                conn.close()
            self._json({"apps": apps.all_apps(app_paths)})
            return

        if path == "/api/app-info":
            plat = (qs.get("platform") or [""])[0]
            force = (qs.get("refresh") or [""])[0] in ("1", "true", "yes")
            conn = store.connect()
            try:
                app_paths = _app_overrides(conn)
            finally:
                conn.close()
            info = apps.app_info(plat, app_paths.get(plat), force=force)
            self._json({"ok": True, "info": info})
            return

        if path == "/api/open-url":
            res = apps.open_url((qs.get("url") or [""])[0])
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/import/cockpit":
            plat = (qs.get("platform") or ["trae_cn"])[0]
            source = (qs.get("source") or ["local"])[0]
            conn = store.connect()
            try:
                self._json(transfer.list_importable(conn, plat, source=source))
            finally:
                conn.close()
            return

        if path == "/api/export/accounts":
            plat = (qs.get("platform") or [""])[0]
            ids_raw = (qs.get("ids") or [""])[0]
            conn = store.connect()
            try:
                res = transfer.export_accounts(conn, plat, ids=ids_raw or None)
            finally:
                conn.close()
            self._json(res)
            return

        if path == "/api/accounts/usage/recent":
            plat = (qs.get("platform") or [""])[0]
            acc_id = (qs.get("account_id") or [""])[0]
            self._usage_recent(plat, acc_id)
            return

        if path == "/api/accounts/usage/enterprise":
            plat = (qs.get("platform") or [""])[0]
            acc_id = (qs.get("account_id") or [""])[0]
            self._usage_enterprise(plat, acc_id)
            return

        if path == "/api/accounts/usage/credit-packages":
            plat = (qs.get("platform") or [""])[0]
            acc_id = (qs.get("account_id") or [""])[0]
            codes_raw = (qs.get("package_codes") or [""])[0]
            codes = [c for c in codes_raw.split(",") if c.strip()]
            expired = (qs.get("expired") or ["0"])[0] in ("1", "true", "yes")
            try:
                page = int((qs.get("page") or ["1"])[0] or 1)
            except (TypeError, ValueError):
                page = 1
            locale = (qs.get("locale") or ["zh"])[0]
            self._usage_credit_packages(plat, acc_id, codes, expired, page, locale)
            return

        if path == "/api/quota-alert/config":
            plat = (qs.get("platform") or [""])[0]
            conn = store.connect()
            try:
                if plat == mm.PLATFORM:
                    cfg = wb.minimax_quota_alert_config(conn)
                elif plat in wb.SUPPORTED:
                    cfg = wb.quota_alert_config(conn, plat)
                else:
                    cfg = wb.quota_alert_config(conn)
                self._json({"ok": True, "config": cfg})
            finally:
                conn.close()
            return

        if path == "/api/quota-alert/list":
            conn = store.connect()
            try:
                self._json({"ok": True, "alerts": wb.quota_alerts(conn),
                            "config": wb.quota_alert_config(conn),
                            "platforms": {plat: wb.quota_alert_config(conn, plat)
                                          for plat in wb.SUPPORTED},
                            "minimax": {"config": wb.minimax_quota_alert_config(conn)}})
            finally:
                conn.close()
            return

        if path == "/api/token-keeper/config":
            conn = store.connect()
            try:
                self._json({"ok": True, "config": token_keeper.get_config(conn)})
            finally:
                conn.close()
            return

        if path == "/api/token-keeper/status":
            conn = store.connect()
            try:
                self._json(token_keeper.status(conn))
            finally:
                conn.close()
            return

        if path == "/api/workbuddy/instances":
            try:
                plat = (qs.get("platform") or ["workbuddy"])[0]
                self._json(instances.list_instances(plat))
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/checkin/migrate-status":
            conn = store.connect()
            try:
                raw = store.meta_get(conn, checkin_migration.MIGRATED_KEY)
            finally:
                conn.close()
            try:
                status = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                status = {}
            self._json({"ok": True, "migrated": bool(status), "status": status})
            return

        if path == "/api/accounts/trae/login/poll":
            self._json(trae.poll_login((qs.get("id") or [""])[0]))
            return

        if path == "/api/accounts/trae/login/callback":
            self._json(trae.submit_callback_url(
                (qs.get("id") or [""])[0], (qs.get("url") or [""])[0],
                (qs.get("platform") or [""])[0]))
            return

        if path == "/api/accounts/oauth/poll":
            self._json(oauth_login.poll_login((qs.get("id") or [""])[0]))
            return

        if path == "/api/accounts/minimax/login/peek":
            reauth_id = (qs.get("reauth_account_id") or [""])[0]
            mode = (qs.get("mode") or [""])[0]
            pending = mm_oauth.peek_pending_login(reauth_id or None, mode or None)
            self._json({"ok": True, "pending": bool(pending), **(pending or {})})
            return

        if path == "/api/accounts/minimax/login/poll":
            login_id = (qs.get("id") or [""])[0]
            res = mm_oauth.poll_login(login_id)
            if res.get("status") == "done" and mm_oauth.claim_sync(login_id):
                conn = store.connect()
                synced_ok = False
                try:
                    synced = report.sync_platform(conn, mm.PLATFORM, with_quota=True, refresh_status=True) or {}
                    res["account_count"] = synced.get("accounts", 0)
                    synced_ok = synced.get("ok") is not False
                    if not synced_ok:
                        warn_msg = (synced.get("error")
                                    or next((str(w) for w in (synced.get("warnings") or []) if w), "")
                                    or "未知错误")
                        res["warning"] = f"授权成功，但刷新额度失败：{warn_msg}"
                except Exception as exc:
                    res["warning"] = f"授权成功，但刷新额度失败：{exc}"
                finally:
                    conn.close()
                    if not synced_ok:
                        # 本次同步失败，释放 claim，下一次 done 轮询会重试全量同步。
                        mm_oauth.release_sync(login_id)
            self._json(res)
            return

        if path == "/api/accounts/xiaohuanxiong/login/poll":
            self._json(xiaohuanxiong.poll_login((qs.get("id") or [""])[0]))
            return

        if path == "/api/accounts/oauth/reauth-target":
            plat = (qs.get("platform") or [""])[0]
            aid = (qs.get("account_id") or [""])[0]
            acc = wb.find_account(plat, aid) if plat and aid else None
            self._json({"ok": bool(acc), "platform": plat, "account_id": aid,
                        "uid": (acc or {}).get("uid") or "", "name": (acc or {}).get("name") or ""})
            return

        if path == "/api/ro/hidden":
            plat = (qs.get("platform") or [""])[0]
            conn = store.connect()
            try:
                hidden = store.hidden_ro_accounts(conn)
                rows = (store.load_accounts(conn).get(plat) or []) if plat else []
                items = [{"account_id": r["account_id"], "name": r.get("name") or r["account_id"]}
                         for r in rows if f"{plat}::{r['account_id']}" in hidden]
                known = {it["account_id"] for it in items}
                prefix = f"{plat}::" if plat else ""
                for key in sorted(hidden):
                    if plat and not key.startswith(prefix):
                        continue
                    p, _, aid = key.partition("::")
                    if p and aid and aid not in known and (not plat or p == plat):
                        items.append({"account_id": aid, "name": aid})
            finally:
                conn.close()
            self._json({"ok": True, "items": items})
            return

        if path == "/api/tasks":
            conn = store.connect()
            try:
                cfg = accounts.get_checkin_config(conn)
                today = date.today().isoformat()
                schedules = {}
                for plat in scheduler.RO_PLATFORMS:
                    plat_cfg = accounts.get_checkin_config(conn, plat)
                    for acc in scheduler._ro_accounts(plat, force=False):
                        aid = str(acc.get("id") or "")
                        if not aid:
                            continue
                        minute = accounts.ensure_ro_schedule(conn, plat, aid, plat_cfg)
                        schedules[f"{plat}::{aid}"] = {"minute": minute, "date": today}
                configs = {}
                for _plat in report.RUNTIME_PLATFORMS:
                    try:
                        configs[_plat] = accounts.get_checkin_config(conn, _plat)
                    except Exception:
                        pass
                self._json({"stats": report.checkin_stats(conn),
                            "config": cfg,
                            "configs": configs,
                            "accounts": [a for a in accounts.list_accounts(conn) if a.get("platform") in trae.PLATFORMS],
                            "schedules": schedules,
                            "logs": accounts.recent_logs(conn, 40)})
            finally:
                conn.close()
            return

        if path == "/api/update/check":
            force = (qs.get("force") or [""])[0] in ("1", "true", "yes")
            self._json(updater.check(force=force))
            return

        if path == "/api/update/status":
            self._json(updater.download_status())
            return

        if path == "/api/logs":
            try:
                limit = int((qs.get("limit") or ["200"])[0])
            except (TypeError, ValueError):
                limit = 200
            try:
                offset = int((qs.get("offset") or ["0"])[0])
            except (TypeError, ValueError):
                offset = 0
            conn = store.connect()
            try:
                res = logs_mod.list_checkin_logs(
                    conn, limit=limit, offset=offset,
                    platform=(qs.get("platform") or [""])[0].strip(),
                    status=(qs.get("status") or [""])[0].strip(),
                    action=(qs.get("action") or [""])[0].strip(),
                    q=(qs.get("q") or [""])[0],
                )
            finally:
                conn.close()
            self._json(res)
            return

        if path == "/api/logs/runtime":
            try:
                lines = int((qs.get("lines") or ["400"])[0])
            except (TypeError, ValueError):
                lines = 400
            self._json(logs_mod.read_runtime_log(lines=lines))
            return

        if path == "/api/checkin/config":
            plat = (qs.get("platform") or [""])[0].strip()
            conn = store.connect()
            try:
                self._json(accounts.get_checkin_config(conn, plat or None))
            finally:
                conn.close()
            return

        if path == "/api/trae/auto-checkin/config":
            conn = store.connect()
            try:
                self._json({"ok": True, "config": accounts.get_checkin_config(conn, "trae_cn")})
            finally:
                conn.close()
            return

        if path == "/api/trae/auto-checkin/logs":
            try:
                limit = int((qs.get("limit") or ["30"])[0])
            except (TypeError, ValueError):
                limit = 30
            conn = store.connect()
            try:
                self._json(scheduler.trae_cn_checkin_logs(conn, max(1, min(100, limit))))
            finally:
                conn.close()
            return

        if path == "/api/minimax/auto-checkin/config":
            conn = store.connect()
            try:
                self._json({"ok": True,
                            "config": accounts.get_checkin_config(conn, mm.PLATFORM)})
            finally:
                conn.close()
            return

        if path == "/api/minimax/auto-checkin/logs":
            try:
                limit = int((qs.get("limit") or ["30"])[0])
            except (TypeError, ValueError):
                limit = 30
            conn = store.connect()
            try:
                self._json(scheduler.minimax_checkin_logs(conn, limit))
            finally:
                conn.close()
            return

        if path == "/api/checkin/history":
            plat = (qs.get("platform") or [""])[0]
            acc_id = (qs.get("account_id") or [""])[0]
            recs = {}

            def _better(cur, new):
                if cur is None:
                    return True
                cur_ok = cur.get("status") in ("success", "already_checked")
                new_ok = new.get("status") in ("success", "already_checked")
                return (not cur_ok and new_ok) or (cur_ok == new_ok and (new.get("at") or "") > (cur.get("at") or ""))

            conn = store.connect()
            try:
                for l in store.account_checkin_logs(conn, acc_id, 60, platform=plat):
                    d = l.get("date") or str(l.get("ts") or "")[:10]
                    rec = {"date": d, "status": l.get("status") or "", "credit": l.get("credit"),
                           "message": l.get("message") or "", "at": str(l.get("ts") or "")[11:19],
                           "source": "local"}
                    if _better(recs.get(d), rec):
                        recs[d] = rec
                st = store.ro_checkin_state(conn).get(f"{plat}::{acc_id}")
                if st and st.get("date"):
                    d = st["date"]
                    rec = {"date": d, "status": st.get("status") or "", "credit": st.get("credit"),
                           "message": st.get("message") or "", "at": (st.get("at") or "")[11:19],
                           "source": "local"}
                    if _better(recs.get(d), rec):
                        recs[d] = rec
            finally:
                conn.close()
            match_names: list[str] = []
            extra_ids: list[str] = []
            conn2 = store.connect()
            try:
                if plat in trae.PLATFORMS:
                    m = accounts.get_account(conn2, acc_id)
                    if m:
                        if m.get("name"):
                            match_names.append(str(m["name"]))
                        try:
                            extra = json.loads(m.get("extra") or "{}")
                        except (TypeError, ValueError):
                            extra = {}
                        if isinstance(extra, dict) and extra.get("cockpit_id"):
                            extra_ids.append(str(extra["cockpit_id"]))
                else:
                    for r in (store.load_accounts(conn2).get(plat) or []):
                        if r.get("account_id") == acc_id and r.get("name"):
                            match_names.append(str(r["name"]))
                            break
            finally:
                conn2.close()
            for c in cockpit.account_checkin_history(plat, acc_id, 60,
                                                     match_names=match_names, extra_ids=extra_ids):
                d = c.get("date")
                if d and _better(recs.get(d), c):
                    recs[d] = c
            cutoff = (date.today() - timedelta(days=13)).isoformat()
            hist = sorted(recs.values(), key=lambda x: (x["date"], x.get("at") or ""), reverse=True)
            hist = [h for h in hist if (h.get("date") or "") >= cutoff][:14]
            if plat == doubao.PLATFORM:
                for h in hist:
                    if not isinstance(h, dict):
                        continue
                    view = doubao.stored_checkin_view(h)
                    h["message"] = view.get("message") or h.get("message") or ""
                    h["manual_required"] = bool(view.get("manual_required"))
            self._json({"ok": True, "platform": plat, "account_id": acc_id, "history": hist, "days": 14})
            return

        if path == "/api/account-sync/preview":
            src = (qs.get("source") or [""])[0]
            self._json(convert.preview(src))
            return

        if path == "/api/sessions":
            try:
                self._json(sessions.list_sessions())
            except Exception as exc:
                self._json({"ok": False, "error": f"读取本机会话失败：{exc}"}, 500)
            return

        if path == "/api/sessions/sync-config":
            try:
                self._json(sessions.get_sync_config())
            except Exception as exc:
                self._json({"ok": False, "error": f"读取会话同步配置失败：{exc}"}, 500)
            return

        if path == "/api/sessions/pick-folder":
            prompt = (qs.get("prompt") or ["选择新的工作区目录"])[0]
            default = (qs.get("default") or [""])[0]
            res = sessions.pick_folder(prompt=prompt, default_dir=default)
            self._json(res, 200 if res.get("ok") or res.get("cancelled") else 400)
            return

        if path == "/api/platform-refresh/config":
            conn = store.connect()
            try:
                self._json(platform_refresh.get_public(conn))
            except Exception as exc:
                self._json({"ok": False, "error": f"读取刷新配置失败：{exc}"}, 500)
            finally:
                conn.close()
            return

        if path == "/api/xhx/claim/config":
            key = (qs.get("key") or [""])[0]
            res = xiaohuanxiong.get_claim_config(key)
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/xhx/claim/status":
            key = (qs.get("key") or [""])[0]
            res = xiaohuanxiong.claim_status(key)
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/xhx-claim":
            key = (qs.get("key") or [""])[0]
            if not xiaohuanxiong.claim_session_valid(key):
                self._send(404, ("<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
                                 "<title>领取会话无效</title><body style=\"font-family:-apple-system,sans-serif;padding:40px;color:#374151\">"
                                 "<h2>领取会话无效或已过期</h2><p>请回到 TokenDeck 重新点击「领取每日积分」。</p>"
                                 "</body></html>").encode("utf-8"), "text/html; charset=utf-8")
                return
            full = os.path.join(WEB_DIR, "xhx_claim.html")
            try:
                with open(full, "rb") as fh:
                    self._send(200, fh.read(), "text/html; charset=utf-8", set_cookie=True)
            except OSError:
                self._send(500, b"claim page missing", "text/plain; charset=utf-8")
            return

        name = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.normpath(os.path.join(WEB_DIR, name))
        web_root = os.path.normpath(WEB_DIR) + os.sep
        if not (full + os.sep).startswith(web_root) or not os.path.isfile(full):
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        ext = os.path.splitext(full)[1]
        with open(full, "rb") as fh:
            self._send(200, fh.read(), MIME.get(ext, "application/octet-stream"),
                       set_cookie=(ext == ".html"))

    # ---------- POST ----------

    def do_POST(self):
        if not self._guard_request(post=True):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not self._guard_api_token():
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"ok": False, "error": "请求体不是有效的 JSON"}, 400)
            return
        if not isinstance(payload, dict):
            self._json({"ok": False, "error": "请求体必须是 JSON 对象"}, 400)
            return

        if path == "/api/xhx/claim/request":
            # 领取页经本机后端转发官方领取接口：浏览器无法携带 Cookie / 自定义 UA。
            body = payload.get("body")
            res = xiaohuanxiong.claim_api_request(
                str(payload.get("key") or ""),
                str(payload.get("path") or ""),
                body if isinstance(body, dict) else None,
            )
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/xhx/claim/complete":
            res = xiaohuanxiong.complete_claim(
                str(payload.get("key") or ""),
                granted_points=payload.get("granted_points"),
                available_points=payload.get("available_points"),
                already=wb._as_bool(payload.get("already"), False),
            )
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/accounts/xiaohuanxiong/claim/start":
            res = xiaohuanxiong.create_claim_session(str(payload.get("account_id") or ""))
            port = getattr(self.server, "server_port", 8765)
            xiaohuanxiong.set_runtime_port(port)
            if res.get("ok"):
                res["url"] = xiaohuanxiong.claim_page_url(str(res.get("key") or ""))
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/open-url":
            res = apps.open_url(payload.get("url"))
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/accounts/oauth/start":
            try:
                res = oauth_login.start_login(str(payload.get("platform") or ""),
                                              str(payload.get("reauth_account_id") or "") or None)
            except oauth_login.OAuthError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"发起授权失败：{exc}"}, 400)
                return
            self._json(res)
            return

        if path == "/api/accounts/oauth/cancel":
            self._json(oauth_login.cancel_login(str(payload.get("login_id") or "")))
            return

        if path == "/api/accounts/minimax/login/start":
            try:
                res = mm_oauth.start_login(str(payload.get("reauth_account_id") or "") or None,
                                           str(payload.get("region") or "") or None)
            except mm_oauth.MMPollError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"发起 MiniMax 授权失败：{exc}"}, 400)
                return
            self._json(res)
            return

        if path == "/api/accounts/minimax/login/cancel":
            self._json(mm_oauth.cancel_login(str(payload.get("login_id") or "")))
            return

        if path == "/api/accounts/xiaohuanxiong/login/start":
            try:
                self._json(xiaohuanxiong.start_login(str(payload.get("reauth_account_id") or "") or None))
            except Exception as exc:
                self._json({"ok": False, "error": f"发起商汤小浣熊授权失败：{exc}"}, 400)
            return

        if path == "/api/accounts/xiaohuanxiong/login/cancel":
            self._json(xiaohuanxiong.cancel_login(str(payload.get("login_id") or "")))
            return

        if path == "/api/sync":
            if not _sync_lock.acquire(blocking=False):
                self._json({"error": "正在同步中"}, 429)
                return
            try:
                conn = store.connect()
                try:
                    try:
                        quota_flag = (wb._as_bool(payload.get("quota"), False)
                                      or wb._as_bool(payload.get("refresh"), False))
                        info = report.sync(conn, with_quota=quota_flag,
                                           refresh_quota=wb._as_bool(payload.get("refresh"), False))
                    except Exception as exc:
                        info = {"ok": False, "warnings": [f"同步失败：{exc}"], "error": str(exc)}
                finally:
                    conn.close()
                self._json(info)
            finally:
                _sync_lock.release()
            return

        if path == "/api/accounts/trae/login/start":
            plat = str(payload.get("platform") or trae.PLATFORM).strip()
            if plat not in trae.PLATFORMS:
                self._json({"ok": False, "error": "TRAE 仅支持国内版（trae_cn）"}, 400)
                return
            try:
                self._json(trae.start_login(plat))
            except Exception as exc:
                self._json({"error": f"发起登录失败：{exc}"}, 500)
            return

        if path == "/api/accounts/trae/login/callback":
            plat = str(payload.get("platform") or "").strip()
            if plat and plat not in trae.PLATFORMS:
                self._json({"ok": False, "error": "TRAE 仅支持国内版（trae_cn）"}, 400)
                return
            res = trae.submit_callback_url(str(payload.get("login_id") or payload.get("id") or ""),
                                           str(payload.get("callback_url") or payload.get("url") or ""),
                                           plat)
            self._json(res, 200 if res.get("ok") else 400)
            return

        # ---- 平台账号：单账号刷新 / 签到 / 隐藏 ----
        if path == "/api/ro/refresh":
            plat = str(payload.get("platform") or "")
            acc_id = str(payload.get("account_id") or "")
            if not plat or not acc_id:
                self._json({"ok": False, "error": "缺少参数"}, 400)
                return
            if plat not in ({*trae.PLATFORMS, mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM, *wb.SUPPORTED}):
                self._json({"ok": False, "error": "该平台暂不支持刷新额度"}, 400)
                return
            if plat in trae.PLATFORMS:
                conn = store.connect()
                try:
                    acc = accounts.get_account(conn, acc_id)
                    if not acc:
                        self._json({"ok": False, "error": "未找到该账号的登录凭据"}, 400)
                        return
                    try:
                        detail = trae.refresh_account_credits(conn, acc_id, acc)
                    except Exception as exc:
                        try:
                            report.sync_platform(conn, plat)
                        except Exception:
                            pass
                        self._json({"ok": False, "error": str(exc) or "额度查询失败"}, 400)
                        return
                    if detail.get("checked_in"):
                        accounts.mark_checked_in(conn, acc_id)
                    report.sync_platform(conn, plat)
                finally:
                    conn.close()
                self._json({"ok": True, "remaining": detail.get("total"), "total": detail.get("total_amount"),
                            "next_expiry": trae.earliest_expiry(detail)})
                return
            if plat in (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM):
                mod = doubao if plat == doubao.PLATFORM else (mm if plat == mm.PLATFORM else xiaohuanxiong)
                dacc = mod.find_account(acc_id, force=True)
                if not dacc:
                    if plat == mm.PLATFORM:
                        msg_missing = "未找到该账号的登录凭据，请点击重新授权"
                    elif plat == doubao.PLATFORM:
                        msg_missing = "未找到该账号的登录凭据，请打开豆包电脑版重新登录并导入"
                    else:
                        msg_missing = "未找到该账号的登录凭据，请打开商汤小浣熊客户端重新登录"
                    self._json({"ok": False, "error": msg_missing}, 400)
                    return
                raw = mod.quota(dacc)
                sq = cockpit.summarize_quota(plat, raw)
                if raw.get("error") or sq.get("error") or sq.get("status") in ("error", "failed", "invalid"):
                    msg = raw.get("error") or sq.get("error") or "额度查询失败，请检查该账号登录状态"
                    if raw.get("auth") or sq.get("status") == "invalid" or cockpit.is_auth_error(msg):
                        if plat == mm.PLATFORM:
                            msg = "登录已过期，请点击重新授权"
                        elif plat == doubao.PLATFORM:
                            msg = "豆包登录已过期，请打开豆包电脑版重新登录并导入"
                        else:
                            msg = "小浣熊登录已过期，请打开商汤小浣熊客户端重新登录"
                    conn = store.connect()
                    try:
                        existing = {a["account_id"]: a for a in (store.load_accounts(conn).get(plat) or [])}
                        oldq = (existing.get(acc_id) or {}).get("quota") or {}
                        merged = dict(oldq)
                        invalid = sq.get("status") == "invalid" or cockpit.is_auth_error(msg)
                        merged["status"] = "invalid" if invalid else "error"
                        merged["error"] = msg
                        merged["checked_at"] = int(time.time())
                        store.update_account_quota(conn, plat, acc_id, merged)
                    finally:
                        conn.close()
                    self._json({"ok": False, "error": msg}, 400)
                    return
                conn = store.connect()
                try:
                    store.update_account_quota(conn, plat, acc_id, sq)
                    try:
                        st = mod.status_for(dacc)
                        mod.persist_status(conn, {acc_id: st}, date.today().isoformat())
                    except Exception:
                        pass
                finally:
                    conn.close()
                self._json({"ok": True, "remaining": sq.get("remaining"), "total": sq.get("total"),
                            "next_expiry": sq.get("next_expiry")})
                return
            if plat in cockpit.WB_RESOURCE_PLATFORMS:
                wacc = wb.find_account(plat, acc_id, force=True)
                if not wacc:
                    self._json({"ok": False, "error": "未找到该账号的本地登录数据，请确认已在客户端登录或重新导入"}, 400)
                    return
                sq = cockpit.wb_resource_quota(plat, acc_id, acc=wacc)
                raw = sq
            else:
                self._json({"ok": False, "error": "该平台暂不支持刷新额度"}, 400)
                return
            if raw.get("error") or sq.get("status") in ("error", "failed", "invalid"):
                # 刷新失败也要把失效/异常状态写回账号库，避免继续保留旧的“正常”快照
                if plat in cockpit.WB_RESOURCE_PLATFORMS:
                    conn = store.connect()
                    try:
                        existing = {a["account_id"]: a for a in (store.load_accounts(conn).get(plat) or [])}
                        oldq = (existing.get(acc_id) or {}).get("quota") or {}
                        merged = dict(oldq)
                        msg = raw.get("error") or "额度查询失败"
                        invalid = sq.get("status") == "invalid" or cockpit.is_auth_error(msg)
                        merged["status"] = "invalid" if invalid else "error"
                        merged["error"] = msg
                        merged["checked_at"] = sq.get("checked_at") or int(time.time())
                        store.update_account_quota(conn, plat, acc_id, merged)
                    finally:
                        conn.close()
                self._json({"ok": False, "error": raw.get("error") or "额度查询失败，请检查该账号登录状态后重试"}, 400)
                return
            conn = store.connect()
            try:
                store.update_account_quota(conn, plat, acc_id, sq)
                if plat in wb.SUPPORTED:
                    try:
                        st = wb.status_for(plat, wacc) if wacc else {}
                        wb.persist_status(conn, plat, {acc_id: st}, date.today().isoformat())
                    except Exception:
                        pass
            finally:
                conn.close()
            self._json({"ok": True, "remaining": sq.get("remaining"), "total": sq.get("total"),
                        "next_expiry": sq.get("next_expiry")})
            return

        if path == "/api/ro/checkin":
            plat = str(payload.get("platform") or "")
            acc_id = str(payload.get("account_id") or "")
            if plat in wb.SUPPORTED or plat in (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM):
                conn = store.connect()
                try:
                    res = scheduler.run_ro_checkin(conn, plat, acc_id, action="manual")
                finally:
                    conn.close()
                if res.get("ok"):
                    self._json(res)
                else:
                    self._json({"ok": False, "error": res.get("message") or res.get("error") or "签到失败",
                                "auth": bool(res.get("auth") or res.get("status") == "invalid")}, 400)
                return
            if plat not in trae.PLATFORMS:
                self._json({"ok": False, "error": "该平台暂不支持直接签到"}, 400)
                return
            conn = store.connect()
            try:
                managed = accounts.get_account(conn, acc_id)
            finally:
                conn.close()
            if managed and managed.get("platform") in trae.PLATFORMS:
                conn = store.connect()
                try:
                    res = scheduler.run_checkin(conn, acc_id, action="manual")
                    report.sync_platform(conn, managed.get("platform") or plat)
                finally:
                    conn.close()
                if res.get("ok"):
                    self._json(res)
                else:
                    self._json({"ok": False, **res,
                                "error": res.get("error") or res.get("message") or "签到失败",
                                "auth": bool(res.get("auth") or res.get("status") == "invalid")}, 400)
                return
            cands = transfer.read_cockpit_trae_accounts(force=True)
            cand = next((c for c in cands if c["cockpit_id"] == acc_id or c["uid"] == acc_id), None)
            if not cand:
                # 兼容 cockpit 账号 id 与本地文件 id 不一致的情况：用 overview 里的名字兜底匹配
                conn0 = store.connect()
                try:
                    rows = store.load_accounts(conn0).get(plat) or []
                    row = next((r for r in rows if r["account_id"] == acc_id), None)
                finally:
                    conn0.close()
                if row:
                    cand = next((c for c in cands if c["name"] == row["name"]), None)
            if not cand:
                self._json({"ok": False, "error": "未找到该账号的登录数据，无法完成签到"}, 400)
                return
            conn = store.connect()
            try:
                imp = transfer.import_from_cockpit(conn, plat, [cand["cockpit_id"]], source="cockpit")
                if not imp.get("ok") or not imp.get("results"):
                    self._json({"ok": False, "error": imp.get("error") or "导入失败"}, 400)
                    return
                managed_id = imp["results"][0]["id"]
                res = scheduler.run_checkin(conn, managed_id, action="manual")
                report.sync_platform(conn, plat)
                res["managed_id"] = managed_id
                res["import_action"] = imp["results"][0]["action"]
                res["refresh"] = imp["results"][0].get("refresh")
            finally:
                conn.close()
            if res.get("ok"):
                self._json(res)
            else:
                self._json({"ok": False, **res,
                            "error": res.get("error") or res.get("message") or "签到失败",
                            "auth": bool(res.get("auth") or res.get("status") == "invalid")}, 400)
            return

        if path in ("/api/wb/switch", "/api/accounts/switch"):
            plat = str(payload.get("platform") or "").strip()
            acc_id = str(payload.get("account_id") or "").strip()
            if not plat or not acc_id:
                self._json({"ok": False, "error": "缺少平台或账号参数"}, 400)
                return
            conn = store.connect()
            try:
                app_paths = _app_overrides(conn)
            finally:
                conn.close()
            res = account_switch.switch_account(
                plat, acc_id,
                app_override=app_paths.get(plat),
                launch=payload.get("launch", True) is not False,
            )
            if res.get("ok"):
                if (res.get("already_current") and plat in trae.PLATFORMS):
                    try:
                        paths = trae.local_storage_paths(plat)
                        trae.schedule_metadata_refresh(acc_id, paths[0] if paths else "")
                    except Exception:
                        pass
                msg = res.get("message") or "切换完成"
                if res.get("warning"):
                    msg += f"（{res.get('warning')}）"
                _rt_log(f"[账号切换] {plat}/{acc_id}：{msg}")
            else:
                _rt_log(f"[账号切换] {plat}/{acc_id} 失败：{res.get('error') or '未知错误'}")
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/wb/checkin-all":
            plat = str(payload.get("platform") or "")
            if plat not in wb.SUPPORTED:
                self._json({"ok": False, "error": "该平台暂不支持本工具直接签到"}, 400)
                return
            conn = store.connect()
            try:
                items = scheduler.run_ro_all(conn, plat, action="manual")
            finally:
                conn.close()
            res = {
                "ok": True, "total": len(items),
                "success": sum(1 for r in items if r.get("ok") and not r.get("skipped") and r.get("status") == "success"),
                "already": sum(1 for r in items if r.get("status") == "already_checked"),
                "inactive": sum(1 for r in items if r.get("status") == "inactive"),
                "failed": sum(1 for r in items if not r.get("ok") and r.get("status") != "inactive"),
                "items": items,
            }
            self._json(res)
            return

        if path == "/api/wb/refresh-status":
            plat = str(payload.get("platform") or "")
            if plat not in wb.SUPPORTED:
                self._json({"ok": False, "error": "该平台暂不支持签到状态刷新"}, 400)
                return
            res = wb.refresh_status(plat)
            conn = store.connect()
            try:
                wb.persist_status(conn, plat, res.get("items") or {}, date.today().isoformat())
            finally:
                conn.close()
            self._json(res)
            return

        if path == "/api/mm/checkin-all":
            plat = mm.PLATFORM
            conn = store.connect()
            try:
                items = scheduler.run_ro_all(conn, plat, action="manual")
            finally:
                conn.close()
            res = {
                "ok": True, "total": len(items),
                "success": sum(1 for r in items if r.get("ok") and not r.get("skipped") and r.get("status") == "success"),
                "already": sum(1 for r in items if r.get("status") == "already_checked"),
                "inactive": sum(1 for r in items if r.get("status") == "inactive"),
                "failed": sum(1 for r in items if not r.get("ok") and r.get("status") != "inactive"),
                "items": items,
            }
            self._json(res)
            return

        if path == "/api/mm/refresh-status":
            plat = mm.PLATFORM
            res = mm.refresh_status(plat)
            conn = store.connect()
            try:
                mm.persist_status(conn, res.get("items") or {}, date.today().isoformat())
            finally:
                conn.close()
            self._json(res)
            return

        if path == "/api/open-cockpit":
            res = apps.open_cockpit()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/account-meta":
            plat = str(payload.get("platform") or "").strip()
            acc_id = str(payload.get("account_id") or "").strip()
            if not plat or not acc_id:
                self._json({"ok": False, "error": "缺少参数"}, 400)
                return
            conn = store.connect()
            try:
                item = store.set_account_meta(conn, plat, acc_id,
                                              payload.get("alias"), payload.get("tag"),
                                              payload.get("tags"))
            finally:
                conn.close()
            self._json({"ok": True, "meta": item})
            return

        if path == "/api/ro/hide":
            plat = str(payload.get("platform") or "")
            acc_id = str(payload.get("account_id") or "")
            if not plat or not acc_id:
                self._json({"ok": False, "error": "缺少参数"}, 400)
                return
            hidden = payload.get("hidden", True) is not False
            conn = store.connect()
            try:
                store.set_ro_hidden(conn, plat, acc_id, hidden)
            finally:
                conn.close()
            self._json({"ok": True})
            return

        if path == "/api/platform-sync":
            plat = str(payload.get("platform") or "").strip()
            if not (plat in wb.SUPPORTED or plat in (mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM)):
                self._json({"ok": False, "error": "该平台暂不支持自动检测账号"}, 400)
                return
            conn = store.connect()
            try:
                # 添加账号轮询只检测新增账号，福利/签到状态刷新交给后台 platform_refresh，避免反复请求。
                res = report.sync_platform(conn, plat, with_quota=False, refresh_status=False)
            finally:
                conn.close()
            self._json({"ok": True, "platform": plat, "accounts": res.get("accounts", 0),
                        "ids": res.get("ids") or []})
            return

        if path == "/api/import/cockpit":
            plat = str(payload.get("platform") or trae.PLATFORM)
            source = str(payload.get("source") or "local")
            conn = store.connect()
            try:
                res = transfer.import_from_cockpit(conn, plat, payload.get("ids"), source=source)
            finally:
                conn.close()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/import/json":
            plat = str(payload.get("platform") or trae.PLATFORM)
            raw_text = str(payload.get("text") or "").strip()
            try:
                obj = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                if plat == doubao.PLATFORM and doubao.looks_like_cookie_text(raw_text):
                    obj = raw_text
                else:
                    self._json({"ok": False, "error": f"JSON 解析失败：{exc}"}, 400)
                    return
            conn = store.connect()
            try:
                res = transfer.import_payload(conn, plat, obj)
            finally:
                conn.close()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/export/save":
            plat = str(payload.get("platform") or trae.PLATFORM)
            masked = wb._as_bool(payload.get("masked"), False)
            ids = payload.get("ids")
            conn = store.connect()
            try:
                res = transfer.save_export(conn, plat, masked=masked, ids=ids)
            finally:
                conn.close()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/open-app":
            plat = str(payload.get("platform") or "").strip()
            conn = store.connect()
            try:
                app_paths = _app_overrides(conn)
            finally:
                conn.close()
            res = apps.open_platform(plat, app_paths.get(plat))
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/app-path":
            plat = str(payload.get("platform") or "").strip()
            raw = str(payload.get("path") or "").strip()
            if not plat or plat not in apps.PLATFORM_APPS:
                self._json({"ok": False, "error": "未知平台"}, 400)
                return
            if raw:
                p = os.path.expanduser(raw)
                if os.name == "nt":
                    valid = p.lower().endswith((".exe", ".lnk", ".bat", ".cmd")) and os.path.isfile(p)
                    err_msg = "请填写有效的应用路径（例如 C:\\Users\\...\\Trae CN.exe 或 .lnk 快捷方式）"
                else:
                    valid = p.endswith(".app") and os.path.isdir(p)
                    err_msg = "请填写有效的 .app 应用路径（例如 /Applications/Trae CN.app）"
                if not valid:
                    self._json({"ok": False, "error": err_msg}, 400)
                    return
                raw = p
            conn = store.connect()
            try:
                app_paths = _store_app_override(conn, plat, raw)
                info = apps.app_info(plat, app_paths.get(plat), force=True)
            finally:
                conn.close()
            self._json({"ok": True, "info": info})
            return

        if path == "/api/app-path/pick":
            plat = str(payload.get("platform") or "").strip()
            if not plat or plat not in apps.PLATFORM_APPS:
                self._json({"ok": False, "error": "未知平台"}, 400)
                return
            label = report.label(plat) if plat in apps.PLATFORM_APPS else plat
            picked = apps.pick_app(f"为「{label}」选择本机应用")
            if not picked.get("ok"):
                self._json(picked, 400 if not picked.get("cancelled") else 200)
                return
            conn = store.connect()
            try:
                app_paths = _store_app_override(conn, plat, picked["path"])
                info = apps.app_info(plat, app_paths.get(plat), force=True)
            finally:
                conn.close()
            self._json({"ok": True, "info": info, "picked": picked["path"]})
            return

        if path == "/api/checkin/config":
            plat = str((payload or {}).get("platform") or "").strip()
            conn = store.connect()
            try:
                cfg, err = accounts.set_checkin_config(
                    conn, payload or {}, platform=plat or None)
            finally:
                conn.close()
            if err:
                self._json({"error": err}, 400)
                return
            scheduler.reset_state()
            self._json({"ok": True, "config": cfg})
            return

        if path == "/api/checkin/run-all":
            plat = payload.get("platform") or None
            if plat is not None and plat not in ({*trae.PLATFORMS, *wb.SUPPORTED, mm.PLATFORM, xiaohuanxiong.PLATFORM, doubao.PLATFORM}):
                self._json({"ok": False, "error": "不支持的签到平台"}, 400)
                return
            conn = store.connect()
            try:
                res = scheduler.run_all(conn, only_due=False, platform=plat)
                sync_plats = [plat] if plat in trae.PLATFORMS else ([] if plat else list(trae.PLATFORMS))
                for _sp in sync_plats:
                    try:
                        report.sync_platform(conn, _sp)
                    except Exception:
                        pass
            finally:
                conn.close()
            done = sum(1 for x in res if x.get("ok") and not x.get("skipped") and x.get("status") != "inactive")
            skipped = sum(1 for x in res if x.get("skipped") and x.get("status") != "inactive")
            inactive = sum(1 for x in res if x.get("status") == "inactive")
            failed = sum(1 for x in res if not x.get("ok") and x.get("status") != "inactive")
            _rt_log(f"[签到] {plat or '全部平台'}：成功 {done} · 跳过 {skipped} · 不可签到 {inactive} · 失败 {failed}")
            self._json({"results": res})
            return

        if path == "/api/checkin/refresh-status":
            conn = store.connect()
            results = {}
            today = date.today().isoformat()
            try:
                for acc in accounts.list_accounts(conn):
                    if acc.get("platform") not in trae.CHECKIN_PLATFORMS or not acc.get("has_token"):
                        continue
                    full = accounts.get_account(conn, acc["id"])
                    try:
                        detail = trae.refresh_account_credits(conn, acc["id"], full)
                        checked = bool(detail.get("checked_in"))
                        fields = {"status": "ok", "last_error": None}
                        if checked:
                            accounts.update_account(conn, acc["id"], **fields)
                            accounts.mark_checked_in(conn, acc["id"], today)
                        elif acc.get("last_checkin_date") != today:
                            fields.update({"last_checkin_date": today,
                                           "last_checkin_status": "pending",
                                           "last_checkin_message": "尚未签到"})
                            accounts.update_account(conn, acc["id"], **fields)
                        else:
                            accounts.update_account(conn, acc["id"], **fields)
                        results[acc["id"]] = {"ok": True, "checked_in": checked, "total": detail.get("total")}
                    except trae.TraeAuthError as exc:
                        accounts.update_account(conn, acc["id"], status="invalid", last_error=str(exc)[:300])
                        results[acc["id"]] = {"ok": False, "auth": True, "error": str(exc)}
                    except Exception as exc:
                        results[acc["id"]] = {"ok": False, "error": str(exc)}
                for _sp in trae.CHECKIN_PLATFORMS:
                    try:
                        report.sync_platform(conn, _sp)
                    except Exception:
                        pass
            finally:
                conn.close()
            self._json({"ok": True, "results": results})
            return

        if path == "/api/accounts/credits/refresh":
            only_pf = payload.get("platform") or None
            if only_pf and only_pf not in trae.PLATFORMS:
                self._json({"ok": False, "error": "该平台暂无积分查询"}, 400)
                return
            conn = store.connect()
            results = {}
            touched: set[str] = set()
            try:
                for acc in accounts.list_accounts(conn):
                    plat_acc = acc.get("platform")
                    if plat_acc not in trae.PLATFORMS or not acc.get("has_token"):
                        continue
                    if only_pf and plat_acc != only_pf:
                        continue
                    full = accounts.get_account(conn, acc["id"])
                    try:
                        detail = trae.refresh_account_credits(conn, acc["id"], full)
                        if detail.get("checked_in"):
                            accounts.mark_checked_in(conn, acc["id"])
                        results[acc["id"]] = {"ok": True, "total": detail.get("total")}
                        touched.add(plat_acc)
                    except trae.TraeAuthError as exc:
                        accounts.update_account(conn, acc["id"], status="invalid", last_error=str(exc)[:300])
                        results[acc["id"]] = {"ok": False, "auth": True, "error": str(exc)}
                    except Exception as exc:
                        results[acc["id"]] = {"ok": False, "error": str(exc)}
                for _sp in (touched or trae.PLATFORMS):
                    try:
                        report.sync_platform(conn, _sp)
                    except Exception:
                        pass
            finally:
                conn.close()
            self._json({"ok": True, "results": results})
            return

        if path == "/api/account-sync":
            src = str(payload.get("source") or "").strip()
            conn = store.connect()
            try:
                res = convert.sync_accounts(
                    conn, src, with_quota=wb._as_bool(payload.get("with_quota"), True))
            finally:
                conn.close()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/sessions/open":
            plat = str(payload.get("platform") or "").strip()
            sid = str(payload.get("id") or "").strip()
            what = str(payload.get("what") or "dir").strip()
            res = sessions.open_session_target(plat, sid, what)
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/sessions/rebind":
            plat = str(payload.get("platform") or "").strip()
            old_dir = str(payload.get("old_dir") or "").strip()
            new_dir = str(payload.get("new_dir") or "").strip()
            res = sessions.rebind_workspace(plat, old_dir, new_dir)
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/sessions/delete":
            plat = str(payload.get("platform") or "").strip()
            sid = str(payload.get("id") or "").strip()
            res = sessions.delete_session(plat, sid)
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/sessions/delete-workspace":
            plat = str(payload.get("platform") or "").strip()
            cwd = str(payload.get("cwd") or "")
            res = sessions.delete_workspace_sessions(plat, cwd)
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/sessions/delete-blank":
            res = sessions.delete_blank_sessions()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/platform-refresh/config":
            plat = str(payload.get("platform") or "").strip()
            qm = payload.get("quota_minutes", None)
            am = payload.get("account_minutes", None)
            conn = store.connect()
            try:
                res = platform_refresh.set_config(conn, plat, qm, am)
            finally:
                conn.close()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/update/download":
            res = updater.start_download(str(payload.get("asset") or "").strip() or None,
                                         force=payload.get("force") is True)
            if res.get("ok"):
                _rt_log(f"[更新] 开始下载：{(res.get('asset') or {}).get('name') or '安装包'}")
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/update/install":
            res = updater.start_install()
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/update/config":
            enabled = payload.get("enabled")
            if not isinstance(enabled, bool):
                self._json({"ok": False, "error": "enabled 必须为布尔值"}, 400)
                return
            res = updater.set_auto_enabled(enabled)
            self._json(res, 200 if res.get("ok") else 400)
            if res.get("ok") and enabled:
                threading.Thread(target=updater.check_automatic, daemon=True).start()
            return

        if path == "/api/platform-refresh/run":
            plat = str(payload.get("platform") or "").strip()
            kind = str(payload.get("kind") or "").strip()
            conn = store.connect()
            try:
                res = platform_refresh.run_refresh(conn, plat, kind, reason="manual")
            finally:
                conn.close()
            if res.get("ok"):
                _rt_log(f"[自动刷新] {plat} {kind}：{res.get('message') or '完成'}")
            else:
                _rt_log(f"[自动刷新] {plat} {kind} 失败：{res.get('error') or '未知错误'}")
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/sessions/sync-config":
            if "enabled" not in payload:
                self._json({"ok": False, "error": "缺少 enabled 参数"}, 400)
                return
            res = sessions.set_sync_config(wb._as_bool(payload.get("enabled"), False))
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/sessions/sync-now":
            plat = str(payload.get("platform") or "workbuddy").strip()
            if plat == "all":
                res = sessions.sync_all_sessions(reason="manual", force=True)
                if res.get("ok"):
                    _rt_log(f"[会话同步] 全部平台：处理 {int(res.get('moved_total') or 0)} 个会话")
                else:
                    _rt_log(f"[会话同步] 全部平台失败：{res.get('error') or '未知错误'}")
            elif plat in sessions.SYNC_PLATFORMS:
                res = sessions.sync_workbuddy_sessions(reason="manual", force=True, platform=plat)
                if res.get("ok"):
                    _rt_log(f"[会话同步] {plat}：{res.get('message') or ('处理 %s 个会话' % int(res.get('moved_total') or 0))}")
                else:
                    _rt_log(f"[会话同步] {plat} 失败：{res.get('error') or '未知错误'}")
            else:
                self._json({"ok": False, "error": "不支持的同步平台"}, 400)
                return
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/accounts/token":
            plat = str(payload.get("platform") or "").strip()
            token = str(payload.get("access_token") or payload.get("token") or "")
            conn = store.connect()
            try:
                if plat in trae.PLATFORMS:
                    res = trae.add_with_token(conn, plat, token)
                elif plat == mm.PLATFORM:
                    res = mm.add_with_token(token, str(payload.get("region") or "cn"))
                else:
                    res = oauth_login.add_with_token(conn, plat, token)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
                return
            finally:
                conn.close()
            ok = res.get("status") == "done"
            self._json({"ok": ok, **res}, 200 if ok else 400)
            return

        if path == "/api/trae/auto-checkin/config":
            conn = store.connect()
            try:
                cfg, err = accounts.set_checkin_config(conn, payload, "trae_cn")
            finally:
                conn.close()
            self._json({"ok": err is None, "config": cfg, "error": err},
                       200 if err is None else 400)
            return

        if path == "/api/minimax/auto-checkin/config":
            conn = store.connect()
            try:
                cfg, err = accounts.set_checkin_config(conn, payload, mm.PLATFORM)
            finally:
                conn.close()
            self._json({"ok": err is None, "config": cfg, "error": err},
                       200 if err is None else 400)
            return

        if path == "/api/minimax/auto-checkin/run-now":
            conn = store.connect()
            try:
                results = scheduler.run_ro_all(conn, mm.PLATFORM, action="auto", force=True)
            finally:
                conn.close()
            ok_count = sum(1 for item in results if item.get("ok"))
            self._json({"ok": True, "status": "completed", "total": len(results),
                        "success": ok_count, "results": results})
            return

        if path == "/api/minimax/auto-checkin/logs/clear":
            conn = store.connect()
            try:
                self._json(scheduler.clear_minimax_checkin_logs(conn))
            finally:
                conn.close()
            return

        if path == "/api/trae/auto-checkin/run-now":
            force = wb._as_bool(payload.get("force"), True)
            conn = store.connect()
            try:
                self._json(scheduler.run_trae_cn_all(conn, force=force))
            finally:
                conn.close()
            return

        if path == "/api/trae/auto-checkin/logs/clear":
            conn = store.connect()
            try:
                self._json(scheduler.clear_trae_cn_checkin_logs(conn))
            finally:
                conn.close()
            return

        if path == "/api/accounts/refresh-token":
            plat = str(payload.get("platform") or "").strip()
            aid = str(payload.get("account_id") or "").strip()
            try:
                if plat in trae.PLATFORMS:
                    conn = store.connect()
                    try:
                        if aid:
                            res = trae.refresh_account_token(conn, aid)
                        else:
                            res = trae.refresh_all_tokens(conn, plat)
                    finally:
                        conn.close()
                elif plat == mm.PLATFORM:
                    if aid:
                        res = mm.refresh_account(aid)
                    else:
                        res = mm.refresh_all_accounts()
                    if res.get("ok"):
                        conn = store.connect()
                        try:
                            report.sync_platform(conn, mm.PLATFORM, with_quota=False)
                        finally:
                            conn.close()
                elif plat == doubao.PLATFORM:
                    res = {"ok": False, "error": "豆包登录态来自本机客户端 Cookie，暂不支持自动刷新，请重新登录客户端后重新导入"}
                elif aid:
                    res = wb.refresh_account_token(plat, aid)
                else:
                    res = wb.refresh_all_tokens(plat)
            except Exception as exc:
                res = {"ok": False, "error": f"刷新登录凭据失败：{exc}"}
            if res.get("ok"):
                try:
                    wb.clear_cache(plat)
                except Exception:
                    pass
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/accounts/delete":
            plat = str(payload.get("platform") or "").strip()
            ids = payload.get("ids") or payload.get("account_ids") or []
            if isinstance(ids, str):
                ids = [x.strip() for x in ids.replace("，", ",").split(",") if x.strip()]
            if not plat or not isinstance(ids, list):
                self._json({"ok": False, "error": "缺少参数"}, 400)
                return
            conn = store.connect()
            try:
                managed_deleted: list[str] = []
                remaining: list[str] = []
                for aid in ids:
                    aid = str(aid).strip()
                    if not aid:
                        continue
                    managed = accounts.get_account(conn, aid)
                    if (managed and str(managed.get("platform") or "") == plat
                            and accounts.delete_account(conn, aid)):
                        managed_deleted.append(aid)
                    else:
                        remaining.append(aid)
                imported = store.delete_imported_accounts(conn, plat, remaining) if remaining else {
                    "deleted": [], "missing": []}
                if managed_deleted or imported.get("deleted"):
                    wb.clear_cache()
                    try:
                        report.sync_platform(conn, plat)
                    except Exception:
                        pass
            finally:
                conn.close()
            deleted = managed_deleted + list(imported.get("deleted") or [])
            self._json({"ok": bool(deleted), "platform": plat, "deleted": deleted,
                        "missing": list(imported.get("missing") or [])})
            return

        if path == "/api/accounts/usage/recent":
            self._usage_recent(str(payload.get("platform") or ""),
                               str(payload.get("account_id") or ""))
            return

        if path == "/api/accounts/usage/enterprise":
            self._usage_enterprise(str(payload.get("platform") or ""),
                                   str(payload.get("account_id") or ""))
            return

        if path == "/api/accounts/usage/credit-packages":
            codes = payload.get("package_codes")
            if isinstance(codes, str):
                codes = [c for c in codes.split(",") if c.strip()]
            elif not isinstance(codes, list):
                codes = []
            try:
                page = int(payload.get("page") or 1)
            except (TypeError, ValueError):
                page = 1
            self._usage_credit_packages(
                str(payload.get("platform") or ""),
                str(payload.get("account_id") or ""),
                [str(c) for c in codes if str(c or "").strip()],
                wb._as_bool(payload.get("expired"), False),
                page,
                str(payload.get("locale") or "zh"),
            )
            return

        if path == "/api/quota-alert/config":
            plat = str(payload.get("platform") or "")
            conn = store.connect()
            try:
                if plat == mm.PLATFORM:
                    cfg, err = wb.set_minimax_quota_alert_config(conn, payload)
                elif plat in wb.SUPPORTED:
                    cfg, err = wb.set_quota_alert_config(conn, payload, platform=plat)
                else:
                    cfg, err = wb.set_quota_alert_config(conn, payload)
            finally:
                conn.close()
            if err:
                self._json({"ok": False, "error": err}, 400)
                return
            self._json({"ok": True, "config": cfg})
            return

        if path == "/api/quota-alert/clear":
            conn = store.connect()
            try:
                wb.clear_quota_alerts(conn)
            finally:
                conn.close()
            self._json({"ok": True, "alerts": []})
            return

        if path == "/api/quota-alert/run":
            conn = store.connect()
            try:
                alerts = wb.run_quota_alert_if_needed(conn)
            finally:
                conn.close()
            self._json({"ok": True, "alerts": alerts})
            return

        if path == "/api/token-keeper/config":
            conn = store.connect()
            try:
                cfg = token_keeper.set_config(conn, payload)
            finally:
                conn.close()
            self._json({"ok": True, "config": cfg})
            return

        if path == "/api/token-keeper/run":
            res = token_keeper.run_cycle(force=wb._as_bool(payload.get("force"), True))
            self._json(res)
            return

        if path == "/api/models/cloud":
            try:
                res = model_probe.fetch_cloud_models(str(payload.get("platform") or ""),
                                                     str(payload.get("account_id") or ""))
            except ValueError as exc:
                res = {"ok": False, "error": str(exc)}
            except Exception as exc:
                res = {"ok": False, "error": f"模型列表查询失败：{exc}"}
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/models/free-quota":
            try:
                res = model_probe.fetch_model_free_quota(str(payload.get("platform") or ""),
                                                         str(payload.get("account_id") or ""),
                                                         str(payload.get("model") or ""))
            except ValueError as exc:
                res = {"ok": False, "error": str(exc)}
            except Exception as exc:
                res = {"ok": False, "error": f"模型额度查询失败：{exc}"}
            self._json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/models/probe":
            try:
                res = model_probe.probe_model(
                    str(payload.get("platform") or ""),
                    str(payload.get("account_id") or ""),
                    str(payload.get("model") or ""),
                    keep_conversation=wb._as_bool(payload.get("keepConversation"), False),
                )
            except Exception as exc:
                res = {"status": "error", "message": f"模型探测失败：{exc}"}
            self._json(res)
            return

        if path == "/api/workbuddy/instances":
            plat = str(payload.get("platform") or "workbuddy")
            try:
                res = instances.create_instance(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"创建实例失败：{exc}"}, 500)
                return
            self._json(res)
            return

        if path == "/api/workbuddy/instances/update":
            plat = str(payload.get("platform") or "workbuddy")
            try:
                res = instances.update_instance(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"更新实例失败：{exc}"}, 500)
                return
            self._json(res)
            return

        if path == "/api/workbuddy/instances/start":
            plat = str(payload.get("platform") or "workbuddy")
            try:
                res = instances.start_instance(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"启动实例失败：{exc}"}, 500)
                return
            self._json(res)
            return

        if path == "/api/workbuddy/instances/stop":
            plat = str(payload.get("platform") or "workbuddy")
            try:
                res = instances.stop_instance(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"停止实例失败：{exc}"}, 500)
                return
            self._json(res)
            return

        if path == "/api/workbuddy/instances/open-window":
            plat = str(payload.get("platform") or "workbuddy")
            try:
                res = instances.open_instance_window(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"定位实例窗口失败：{exc}"}, 500)
                return
            self._json(res)
            return

        if path == "/api/workbuddy/instances/close-all":
            plat = str(payload.get("platform") or "workbuddy")
            try:
                res = instances.close_all_instances(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"关闭全部实例失败：{exc}"}, 500)
                return
            self._json(res)
            return

        if path == "/api/workbuddy/instances/delete":
            plat = str(payload.get("platform") or "workbuddy")
            try:
                res = instances.delete_instance(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"删除实例失败：{exc}"}, 500)
                return
            self._json(res)
            return

        if path == "/api/checkin/logs/clear":
            conn = store.connect()
            try:
                deleted = store.clear_checkin_logs(conn)
            finally:
                conn.close()
            self._json({"ok": True, "deleted": deleted})
            return

        if path == "/api/checkin/migrate-legacy":
            conn = store.connect()
            try:
                res = checkin_migration.migrate_legacy(conn)
            finally:
                conn.close()
            self._json(res)
            return

        # /api/accounts/<id>/<action>
        if path.startswith("/api/accounts/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) == 4:
                _, _, acc_id, action = parts
                self._account_action(acc_id, action, payload)
                return

        self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        if not self._guard_request():
            return
        if not self._guard_api_token():
            return
        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "accounts"]:
            conn = store.connect()
            try:
                old = accounts.get_account(conn, parts[2])
                ok = accounts.delete_account(conn, parts[2])
                if ok and old and old.get("platform") in trae.PLATFORMS:
                    report.sync_platform(conn, old.get("platform"))
            finally:
                conn.close()
            if not ok:
                self._json({"ok": False, "error": "账号不存在或删除失败"}, 404)
                return
            self._json({"ok": True})
            return
        if parts[:3] == ["api", "workbuddy", "instances"]:
            qs = urllib.parse.parse_qs(parsed.query)
            instance_id = (qs.get("id") or (parts[3] if len(parts) > 3 else [""]))[0]
            plat = (qs.get("platform") or ["workbuddy"])[0]
            payload = {"id": instance_id}
            if "removeFiles" in qs:
                payload["removeFiles"] = (qs.get("removeFiles") or ["1"])[0] != "0"
            try:
                res = instances.delete_instance(payload, plat)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            except Exception as exc:
                self._json({"ok": False, "error": f"删除实例失败：{exc}"}, 500)
                return
            self._json(res)
            return
        self._json({"error": "not found"}, 404)

    def _usage_account(self, platform: str, account_id: str) -> dict | None:
        if platform not in wb.SUPPORTED or not account_id:
            return None
        try:
            return wb.find_account(platform, account_id, force=True)
        except Exception:
            return None

    def _usage_recent(self, platform: str, account_id: str) -> None:
        acc = self._usage_account(platform, account_id)
        if not acc:
            self._json({"ok": False, "error": "未找到该账号"}, 404)
            return
        items = wb.fetch_recent_credit_usage(acc, platform)
        if items is None:
            self._json({"ok": False, "error": "最近积分消耗查询失败"}, 502)
            return
        self._json({"ok": True, "platform": platform, "account_id": account_id, "items": items})

    def _usage_enterprise(self, platform: str, account_id: str) -> None:
        acc = self._usage_account(platform, account_id)
        if not acc:
            self._json({"ok": False, "error": "未找到该账号"}, 404)
            return
        body = wb.fetch_enterprise_usage(acc, platform)
        if body is None:
            self._json({"ok": False, "error": "企业用量查询失败"}, 502)
            return
        self._json({"ok": True, "platform": platform, "account_id": account_id, "data": body})

    def _usage_credit_packages(self, platform: str, account_id: str, package_codes: list[str],
                               expired: bool, page: int, locale: str) -> None:
        if platform == mm.PLATFORM:
            acc = mm.find_account(account_id, force=True)
            if not acc:
                self._json({"ok": False, "error": "未找到该账号"}, 404)
                return
            res = mm.credit_packages(acc, expired=expired, page=page)
            if res.get("error"):
                self._json({"ok": False, "error": res["error"]}, 502)
                return
            self._json({"ok": True, "platform": platform, "account_id": account_id,
                        "items": res.get("items") or [], "hasMore": bool(res.get("hasMore"))})
            return
        acc = self._usage_account(platform, account_id)
        if not acc:
            self._json({"ok": False, "error": "未找到该账号"}, 404)
            return
        res = wb.fetch_credit_packages(acc, platform, package_codes, expired, page, locale)
        if not isinstance(res, dict):
            self._json({"ok": False, "error": "积分包查询失败"}, 502)
            return
        self._json({"ok": True, "platform": platform, "account_id": account_id,
                    "items": res.get("items") or [], "hasMore": bool(res.get("hasMore"))})

    def _account_action(self, acc_id: str, action: str, payload: dict):
        conn = store.connect()
        try:
            acc = accounts.get_account(conn, acc_id)
            if not acc:
                self._json({"error": "账号不存在"}, 404)
                return

            if action == "checkin":
                res = scheduler.run_checkin(conn, acc_id, action="manual")
                try:
                    report.sync_platform(conn, acc["platform"])
                except Exception:
                    pass
                self._json(res)
                return

            if action == "credits":
                if acc.get("platform") not in trae.PLATFORMS:
                    self._json({"error": "该平台暂无积分查询"}, 400)
                    return
                try:
                    detail = trae.refresh_account_credits(conn, acc_id, acc)
                except Exception as exc:
                    self._json({"ok": False, "error": f"刷新失败：{exc}"}, 400)
                    return
                if detail.get("checked_in"):
                    accounts.mark_checked_in(conn, acc_id)
                try:
                    report.sync_platform(conn, acc["platform"])
                except Exception:
                    pass
                self._json({"ok": True, "credit_detail": detail})
                return

            if action == "schedule":
                # 兼容旧的 minute 字段：直接指定分钟等于缩窄窗口
                minute = payload.get("minute")
                ws = payload.get("window_start")
                we = payload.get("window_end")
                try:
                    if minute is not None and ws is None and we is None:
                        ws, we = int(minute), int(minute) + 1
                    elif ws is not None and we is not None:
                        ws, we = int(ws), int(we)
                        if we <= ws:
                            self._json({"error": "结束时间必须晚于开始时间"}, 400)
                            return
                except (TypeError, ValueError):
                    self._json({"error": "参数格式不正确"}, 400)
                    return
                try:
                    new_acc = accounts.update_schedule(
                        conn, acc_id,
                        enabled=payload.get("enabled"),
                        window_start=ws,
                        window_end=we,
                        max_retries=payload.get("max_retries"),
                        retry_interval=payload.get("retry_interval"),
                        reschedule=wb._as_bool(payload.get("reschedule"), False),
                    )
                except (TypeError, ValueError):
                    self._json({"error": "参数格式不正确"}, 400)
                    return
                self._json({"ok": True, "account": accounts._public(
                    {k: v for k, v in (new_acc or {}).items() if k not in ("access_token", "refresh_token", "device_key", "extra")}
                ) if new_acc else None})
                return

            if action == "rename":
                name = str(payload.get("name") or "").strip()[:40]
                if name:
                    accounts.update_account(conn, acc_id, name=name)
                    try:
                        report.sync_platform(conn, acc["platform"])
                    except Exception:
                        pass
                self._json({"ok": True})
                return

            self._json({"error": "unknown action"}, 400)
        finally:
            conn.close()


class _LocalHTTPServer(LoopbackHTTPServer):
    # 端口传 0 时由系统分配，LoopbackHTTPServer 会记录实际监听端口供回调页面 URL 使用
    pass


def serve(port: int = 8765):
    rotate_session_token()
    httpd = _LocalHTTPServer(("127.0.0.1", port), Handler)
    # 自动签到任务打开小浣熊领取页时需要主服务实际监听端口（端口 0 时由系统分配）
    xiaohuanxiong.set_runtime_port(httpd.server_port)
    if os.environ.get("TOKENDECK_NO_BACKGROUND") != "1":
        scheduler.start()
        platform_refresh.start()
        token_keeper.start()
        trae.cleanup_sessions()
        sessions.start_sync_watcher()
        try:
            conn = store.connect()
            try:
                checkin_migration.migrate_legacy(conn)
            finally:
                conn.close()
        except Exception:
            pass
        try:
            sessions.prune_session_backups()
        except Exception:
            pass
    print(f"TokenDeck 已启动：http://127.0.0.1:{httpd.server_port}")
    print("Ctrl+C 停止")
    _rt_log("后端服务已就绪，开始监听请求")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()

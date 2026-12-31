"""TRAE 国内版适配器：多账号 OAuth 登录 + 每日签到。

接口细节参考 cockpit-tools（jlcodes99/cockpit-tools，src-tauri trae_oauth.rs /
trae_account_token_injection.rs）的实现，协议保持一致。
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import random
import os
import platform
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler

from . import sslctx
from .local_http import LoopbackHTTPServer

PLATFORM = "trae_cn"
CLIENT_ID = "ono9krqynydwx5"
APP_VERSION = "3.5.54"
PLUGIN_VERSION = "local"
AUTH_FROM = "trae"
LOGIN_HOST_FALLBACK = "https://www.trae.cn"
UA = "Trae/1.0.0 antigravity-cockpit-tools"

GUIDANCE_URL = "https://api.trae.cn/cloudide/api/v3/trae/GetLoginGuidance"
AUTH_CODE_EXCHANGE = "/trae/api/v3/oauth/ExchangeToken"
REFRESH_EXCHANGE = "/cloudide/api/v3/trae/oauth/ExchangeToken"
USER_INFO_PATH = "/cloudide/api/v3/trae/GetUserInfo"
CHECKIN_STATUS = "https://api.trae.cn/trae/api/v2/ug/checkin_credits/status"
CHECKIN_CLAIM = "https://api.trae.cn/trae/api/v2/ug/checkin_credits/claim"

API_ORIGINS_CN = ["https://api.trae.cn", "https://api.trae.com.cn", "https://www.trae.cn"]

LOGIN_TTL = 600

_sessions: dict[str, dict] = {}
_lock = threading.Lock()
_token_locks_guard = threading.Lock()
_token_locks: dict[str, threading.RLock] = {}


def _account_token_lock(account_id: str) -> threading.RLock:
    key = str(account_id or "")
    with _token_locks_guard:
        lk = _token_locks.get(key)
        if lk is None:
            lk = threading.RLock()
            _token_locks[key] = lk
        return lk


def _jwt_exp(token: str) -> int:
    try:
        part = str(token or "").split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part.encode()))
        return int(payload.get("exp") or 0)
    except Exception:
        return 0


_ssl_ctx = sslctx.default_context


def _http_json(url: str, body: dict, headers: dict | None = None, timeout: int = 20):
    data = json.dumps(body).encode()
    hdrs = {"Accept": "application/json", "Content-Type": "application/json",
            "User-Agent": UA, "Accept-Encoding": "identity"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return status, {"_raw": raw[:500]}
    return status, data if isinstance(data, dict) else {"_raw": raw[:500]}


def _pick(obj, paths: list[list[str]]):
    for path in paths:
        cur = obj
        ok = True
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                ok = False
                break
        if ok and isinstance(cur, (str, int, float)) and str(cur) != "":
            return cur
    return None


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _device_keypair() -> tuple[str, str]:
    """生成 P-256 设备密钥对（PKCS8 私钥 PEM + SPKI 公钥 PEM）。

    用系统 openssl，避免依赖第三方 Python 包。
    """
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        priv = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()
        pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        return priv, pub
    except Exception:
        pass
    try:
        from . import codearts_crypto
        return codearts_crypto.generate_p256_keypair_pem()
    except Exception:
        pass
    priv = subprocess.check_output(
        ["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256"],
        text=True, timeout=10)
    pub = subprocess.check_output(["openssl", "pkey", "-pubout"], input=priv, text=True, timeout=10)
    return priv, pub


def _mac_info() -> tuple[str, str, str, str]:
    """返回 (设备类型 mac/win, 品牌, 系统版本, 设备型号)。"""
    if os.name == "nt":
        osver = f"Windows {platform.release() or platform.version()}".strip()
        model = platform.machine() or "PC"
        return "win", "Microsoft", osver, model
    try:
        ver = subprocess.check_output(["sw_vers", "-productVersion"], text=True, timeout=5).strip()
        osver = f"macOS {ver}"
    except Exception:
        osver = f"macOS {platform.mac_ver()[0] or ''}".strip()
    try:
        model = subprocess.check_output(["sysctl", "-n", "hw.model"], text=True, timeout=5).strip()
    except Exception:
        model = "Mac"
    return "mac", "Apple", osver or "macOS", model


def _guidance_host(trace: str) -> str:
    status, data = _http_json(GUIDANCE_URL, {"loginTraceID": trace, "login_trace_id": trace})
    host = _pick(data, [
        ["Result", "LoginHost"], ["Result", "loginUrl"], ["result", "LoginHost"],
        ["result", "loginHost"], ["data", "LoginHost"], ["LoginHost"], ["loginHost"],
    ])
    if host:
        host = str(host)
        return host if host.startswith("http") else "https://" + host.lstrip("/")
    return LOGIN_HOST_FALLBACK


def _build_auth_url(login_host: str, trace: str, callback_url: str, challenge: str,
                    device_id: str, machine_id: str, brand: str, osver: str, device_type: str = "mac") -> str:
    params = [
        ("login_version", "1"), ("auth_from", AUTH_FROM), ("login_channel", "native_ide"),
        ("plugin_version", PLUGIN_VERSION), ("auth_type", "local"), ("client_id", CLIENT_ID),
        ("redirect", "0"), ("login_trace_id", trace), ("auth_callback_url", callback_url),
        ("machine_id", machine_id), ("device_id", device_id),
        ("x_device_id", device_id), ("x_machine_id", machine_id),
        ("x_device_brand", brand), ("x_device_type", device_type), ("x_os_version", osver),
        ("x_env", ""), ("x_app_version", APP_VERSION), ("x_app_type", "stable"),
        ("code_challenge", challenge), ("code_challenge_method", "S256"),
    ]
    query = "&".join(f"{k}={urllib.parse.quote(str(v), safe='')}" for k, v in params)
    return f"{login_host.rstrip('/')}/authorization?{query}"


def _exchange_by_auth_code(auth_code: str, verifier: str, public_pem: str,
                           device_id: str, machine_id: str, brand: str, osver: str, model: str,
                           device_type: str = "mac"):
    device_name = os.environ.get("USER") or os.environ.get("USERNAME") or "PC"
    device_info = {
        "DeviceID": device_id, "MachineID": machine_id, "PlatformCode": "IDE_PC",
        "DeviceType": "PC", "DeviceName": device_name,
        "DeviceModel": model or brand, "ClientVersion": APP_VERSION, "DevicePublicKey": public_pem,
        "DeviceBrand": brand, "DeviceCPU": "", "OSInfo": device_type, "OSVersion": osver,
    }
    body = {"ClientID": CLIENT_ID, "AuthCode": auth_code, "CodeVerifier": verifier,
            "DeviceInfo": device_info, "IDEVersion": APP_VERSION}
    errors = []
    for origin in API_ORIGINS_CN:
        url = origin + AUTH_CODE_EXCHANGE
        status, data = _http_json(url, body, {"x-cloudide-token": ""})
        token = _pick(data, [["Result", "AccessToken"], ["Result", "accessToken"], ["Result", "Token"],
                             ["result", "accessToken"], ["result", "access_token"], ["data", "accessToken"],
                             ["accessToken"], ["access_token"], ["token"]])
        if status < 300 and token:
            return data, origin
        errors.append(f"{origin} HTTP {status} {json.dumps(data, ensure_ascii=False)[:160]}")
    raise RuntimeError("ExchangeToken 失败：" + " | ".join(errors))


def _get_user_info(access_token: str, origin: str) -> dict:
    for base in [origin] + [o for o in API_ORIGINS_CN if o != origin]:
        status, data = _http_json(base + USER_INFO_PATH, {}, {"x-cloudide-token": access_token})
        if status < 300 and isinstance(data, dict) and data:
            return data
    return {}


def _extract_account_fields(exchange: dict, user_info: dict, callback_params: dict) -> dict:
    token = _pick(exchange, [["Result", "AccessToken"], ["Result", "accessToken"], ["Result", "Token"],
                             ["result", "accessToken"], ["result", "access_token"], ["data", "accessToken"],
                             ["data", "access_token"], ["accessToken"], ["access_token"], ["token"]])
    refresh = _pick(exchange, [["Result", "RefreshToken"], ["Result", "refreshToken"],
                               ["result", "refreshToken"], ["result", "refresh_token"],
                               ["data", "refreshToken"], ["refreshToken"], ["refresh_token"]]) \
        or callback_params.get("refreshToken") or callback_params.get("refresh_token")
    email = _pick(user_info, [["Result", "NonPlainTextEmail"], ["Result", "Email"], ["Result", "email"],
                              ["NonPlainTextEmail"], ["result", "email"], ["data", "email"],
                              ["data", "user", "email"], ["email"]]) or ""
    uid = _pick(user_info, [["Result", "UserID"], ["Result", "userId"], ["Result", "UID"],
                            ["result", "userId"], ["result", "uid"], ["data", "userId"],
                            ["data", "uid"], ["userId"], ["uid"]]) or ""
    nick = _pick(user_info, [["Result", "ScreenName"], ["Result", "Nickname"], ["Result", "nickname"],
                             ["Result", "Name"], ["result", "nickname"], ["result", "name"],
                             ["data", "nickname"], ["data", "name"], ["nickname"], ["name"]]) or ""
    return {"access_token": str(token), "refresh_token": str(refresh) if refresh else None,
            "email": str(email), "uid": str(uid) if uid else str(email) or str(nick), "name": str(nick or email or "TRAE 账号")}


def start_login() -> dict:
    cleanup_sessions()
    login_id = uuid.uuid4().hex
    trace = str(uuid.uuid4())
    verifier, challenge = _pkce()
    priv_pem, pub_pem = _device_keypair()
    # Trae CN 客户端使用 15 位纯数字设备号（国际站为 19 位），hex 形态会被签到风控 9074 拒绝
    device_id = str(random.randint(1, 9)) + "".join(str(random.randint(0, 9)) for _ in range(14))
    machine_id = hashlib.sha256(uuid.uuid4().bytes).hexdigest()[:32]
    device_type, brand, osver, model = _mac_info()

    login_host = _guidance_host(trace)

    session: dict = {"id": login_id, "trace": trace, "verifier": verifier, "private_pem": priv_pem,
                     "public_pem": pub_pem, "device_id": device_id, "machine_id": machine_id,
                     "brand": brand, "model": model, "device_type": device_type, "osver": osver,
                     "login_host": login_host,
                     "created": time.time(), "status": "pending", "error": None, "account": None}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/authorize":
                self.send_response(404)
                self.end_headers()
                return
            params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            try:
                _finish_login(session, params)
            except Exception as exc:  # 登录失败也要把页面回给用户
                session["status"] = "error"
                session["error"] = str(exc)
            ok = session["status"] == "done"
            html = _page("登录成功" if ok else "登录失败",
                         "账号已托管，可以关闭此页面回到 TokenDeck。" if ok
                         else f"失败：{session.get('error') or '未知错误'}")
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            if session.get("status") in ("done", "error"):
                _stop_session_server(session)

    httpd = LoopbackHTTPServer(("127.0.0.1", 0), Callback)
    port = httpd.server_address[1]
    callback_url = f"http://127.0.0.1:{port}/authorize"
    try:
        verification_uri = _build_auth_url(login_host, trace, callback_url, challenge,
                                           device_id, machine_id, brand, osver, device_type)
    except Exception:
        try:
            httpd.server_close()
        except Exception:
            pass
        raise
    session["port"] = port
    session["httpd"] = httpd
    session["verification_uri"] = verification_uri
    with _lock:
        _sessions[login_id] = session
    threading.Thread(target=httpd.serve_forever, daemon=True, name="trae-login-callback").start()
    # 即使客户端从未轮询到过期，也按时关闭回调监听，避免 socket/线程泄漏。
    timer = threading.Timer(LOGIN_TTL + 1, lambda: _stop_session_server(session))
    timer.daemon = True
    session["expiry_timer"] = timer
    timer.start()
    return {"login_id": login_id, "url": session["verification_uri"],
            "expires_in": LOGIN_TTL, "callback_url": callback_url}


def _stop_session_server(session: dict):
    """幂等关闭登录回调 HTTP server（成功/失败/过期/清理均调用），避免端口与线程泄漏。"""
    httpd = session.pop("httpd", None)
    timer = session.pop("expiry_timer", None)
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass
    if session.get("status") in ("done", "error", "expired"):
        # 会话已结束后不再保留 PKCE / 设备私钥等敏感材料
        for secret_key in ("verifier", "private_pem", "public_pem"):
            session.pop(secret_key, None)
    if httpd is None:
        return

    def _close():
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass

    threading.Thread(target=_close, daemon=True, name="trae-login-close").start()


def _finish_login(session: dict, params: dict):
    from . import accounts, store

    auth_code = params.get("authCode") or params.get("auth_code") or params.get("AuthCode") \
        or params.get("authorization_code") or params.get("code")
    if not auth_code and params.get("authCodeInfo"):
        try:
            info = json.loads(params["authCodeInfo"])
            auth_code = info.get("AuthCode") or info.get("authCode") or info.get("auth_code")
        except Exception:
            pass
    if not auth_code:
        if params.get("refreshToken") or params.get("refresh_token"):
            raise RuntimeError("回调只带了 refreshToken，暂不支持此回调形式")
        # 浏览器可能先打开回调页再跳转，没有 code 就保持等待
        session["status"] = "pending"
        return

    exchange, origin = _exchange_by_auth_code(
        auth_code, session["verifier"], session["public_pem"],
        session["device_id"], session["machine_id"], session["brand"], session["osver"],
        session.get("model") or session["brand"], session.get("device_type") or "mac")
    fields = _extract_account_fields(exchange, {}, params)
    user_info = _get_user_info(fields["access_token"], origin)
    fields = _extract_account_fields(exchange, user_info, params)

    conn = store.connect()
    try:
        acc = accounts.upsert_account(conn, {
            "platform": PLATFORM, "uid": fields["uid"], "name": fields["name"] or fields["email"],
            "email": fields["email"], "access_token": fields["access_token"],
            "refresh_token": fields["refresh_token"], "device_id": session["device_id"],
            "machine_id": session["machine_id"], "device_key": session["private_pem"],
            "extra": {"api_host": origin, "login_host": session["login_host"],
                      "device_model": session.get("model") or session["brand"],
                      "device_brand": session["brand"], "device_type": session.get("device_type") or "mac",
                      "os_version": session["osver"]},
        })
        try:
            detail = fetch_credits(acc)
            accounts.set_credit_detail(conn, acc["id"], detail)
            if detail.get("checked_in"):
                accounts.mark_checked_in(conn, acc["id"])
        except TraeAuthError as exc:
            accounts.update_account(conn, acc["id"], status="invalid",
                                    last_error=str(exc)[:300])
        except Exception:
            pass
        try:
            from . import report
            report.sync_platform(conn, PLATFORM)
        except Exception:
            pass
        public = dict(acc)
        for k in ("access_token", "refresh_token", "device_key"):
            public.pop(k, None)
        session["account"] = {k: v for k, v in public.items() if k != "extra"}
    finally:
        conn.close()
    session["status"] = "done"


def poll_login(login_id: str) -> dict:
    with _lock:
        session = _sessions.get(login_id)
    if not session:
        return {"status": "expired", "error": "登录会话不存在或已过期，请重新发起"}
    if time.time() - session["created"] > LOGIN_TTL:
        session["status"] = "expired"
        _stop_session_server(session)
        with _lock:
            if _sessions.get(login_id) is session:
                _sessions.pop(login_id, None)
    return {"status": session["status"], "error": session.get("error"), "account": session.get("account")}


def cleanup_sessions():
    now = time.time()
    cutoff = now - LOGIN_TTL * 2
    done_grace = now - 300
    removed = []
    with _lock:
        for k, s in list(_sessions.items()):
            st = s.get("status")
            stale_done = st in ("done", "error") and s.get("created", 0) < done_grace
            if st == "expired" or s.get("created", 0) < cutoff or stale_done:
                removed.append(_sessions.pop(k))
    for s in removed:
        _stop_session_server(s)


def _page(title: str, desc: str) -> str:
    safe_title = html.escape(str(title or ""))
    safe_desc = html.escape(str(desc or ""))
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{safe_title}</title>
<style>body{{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#f6f5f2;font-family:-apple-system,"PingFang SC",sans-serif;color:#1e1d1a}}
.box{{background:#fff;border:1px solid #e4e0d8;border-radius:16px;padding:36px 44px;text-align:center;max-width:420px}}
h1{{font-size:20px;margin:0 0 8px}}p{{color:#77736a;margin:0;font-size:14px}}</style></head>
<body><div class="box"><h1>{safe_title}</h1><p>{safe_desc}</p></div></body></html>"""


# ---------- 签到 ----------

# ---------- 本机 TRAE CN 客户端登录态（用于「从本机导入」） ----------

_ICUBE_AES_VEC = bytes([
    82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
    124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233, 203,
    84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250, 195, 78,
    8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109, 139, 209, 37,
])
_ICUBE_AES_XOR = bytes([
    31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
    96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156, 239,
    160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83, 153, 97,
    23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33, 12, 125,
])
_LOCAL_CACHE: dict[str, tuple] = {}


def local_storage_paths() -> list[str]:
    env = os.environ.get("TRAE_STATE_JSON")
    if env:
        return [os.path.expanduser(env)]
    from . import ospaths
    home = os.path.expanduser("~")
    base = ospaths.app_support_base(home)
    return [
        os.path.join(base, "Trae CN", "User", "globalStorage", "storage.json"),
        os.path.join(base, "Trae", "User", "globalStorage", "storage.json"),
    ]


def local_storage_dir() -> str:
    paths = local_storage_paths()
    return os.path.dirname(paths[0]) if paths else ""


def _icube_decrypt_text(text: str) -> bytes | None:
    """解开 TRAE 客户端 iCubeAuthInfo 的 `tc` 信封（AES-128-CBC + SHA-512 校验）。"""
    try:
        from . import codearts_crypto as _cc
        raw = base64.b64decode(str(text or "").strip() + "=" * (-len(str(text or "").strip()) % 4))
        # 头部：t c 05 10 00 00；AES 模式（version=1）
        if len(raw) < 38 + 16 or raw[:2] != b"tc" or raw[2:6] != bytes([5, 16, 0, 0]):
            return None
        seed = raw[6:38]
        first = hashlib.sha512(seed).digest()
        block = bytearray(128)
        block[:64] = first
        block[64:] = bytes(a ^ b for a, b in zip(_ICUBE_AES_VEC, _ICUBE_AES_XOR))
        derived = hashlib.sha512(bytes(block)).digest()
        aes_key, iv = derived[:16], derived[16:32]
        plain = _cc.aes128_cbc_decrypt(aes_key, iv, raw[38:])
        pad = plain[-1]
        if pad < 1 or pad > 16 or plain[-pad:] != bytes([pad]) * pad:
            return None
        plain = plain[:-pad]
        if len(plain) < 64:
            return None
        digest, payload = plain[:64], plain[64:]
        if hashlib.sha512(payload).digest() != digest:
            return None
        return payload
    except Exception:
        return None


def _icube_encrypt_text(payload: bytes) -> str:
    """按 TRAE 客户端 iCubeAuthInfo 的 `tc` 信封加密（与 ``_icube_decrypt_text`` 对称）。

    用于写入本机客户端 storage.json：6 字节头 ``tc 05 10 00 00`` + 32 字节随机种子
    + AES-128-CBC(PKCS7, sha512(payload) || payload)，整体 base64。
    """
    from . import codearts_crypto as _cc
    seed = os.urandom(32)
    first = hashlib.sha512(seed).digest()
    block = bytearray(128)
    block[:64] = first
    block[64:] = bytes(a ^ b for a, b in zip(_ICUBE_AES_VEC, _ICUBE_AES_XOR))
    derived = hashlib.sha512(bytes(block)).digest()
    aes_key, iv = derived[:16], derived[16:32]
    body = hashlib.sha512(payload).digest() + bytes(payload)
    cipher = _cc.aes128_cbc_encrypt(aes_key, iv, body)
    raw = b"tc" + bytes([5, 16, 0, 0]) + seed + cipher
    return base64.b64encode(raw).decode("ascii")


def _parse_iso_ts(value) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        v = float(value)
        try:
            return int(v / 1000 if v > 1e12 else v)
        except (ValueError, OverflowError):
            return 0
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return int(dt.timestamp())
    except Exception:
        return 0


def _account_from_icube(obj: dict, path: str) -> dict | None:
    if not isinstance(obj, dict):
        return None
    access = str(obj.get("token") or obj.get("accessToken") or obj.get("access_token") or "")
    refresh = str(obj.get("refreshToken") or obj.get("refresh_token") or "")
    if not access and not refresh:
        return None
    uid = str(obj.get("userId") or obj.get("user_id") or "")
    if not uid and access:
        try:
            parts = access.split(".")
            if len(parts) >= 2:
                payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
                uid = str((payload.get("data") or {}).get("id") or "") if isinstance(payload, dict) else ""
        except Exception:
            uid = ""
    if not uid:
        return None
    acct = obj.get("account") if isinstance(obj.get("account"), dict) else {}
    email = str(acct.get("email") or obj.get("email") or "")
    if email.lower() in ("unknown", "none", "null"):
        email = ""
    nickname = str(acct.get("username") or acct.get("name") or acct.get("nickname") or email or uid)
    exp = _parse_iso_ts(obj.get("expiredAt") or obj.get("expiresAt")) or _jwt_exp(access)
    rexp = _parse_iso_ts(obj.get("refreshExpiredAt") or obj.get("refreshExpiresAt")) or _jwt_exp(refresh)
    return {
        "cockpit_id": uid,
        "source_file": path,
        "uid": uid,
        "name": nickname,
        "email": email,
        "plan": str(obj.get("plan") or ""),
        "access_token": access,
        "refresh_token": refresh or None,
        "device_id": "",
        "machine_id": "",
        "device_key": "",
        "expires_at": int(exp or 0),
        "refresh_expires_at": int(rexp or 0),
        "last_used": 0,
        "created_at": 0,
        "host": str(obj.get("host") or ""),
    }


def read_local_accounts(force: bool = False) -> list[dict]:
    """只读读取本机 TRAE CN 客户端当前登录的账号（iCubeAuthInfo://icube.cloudide）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for path in local_storage_paths():
        if not path or not os.path.isfile(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size)
        hit = _LOCAL_CACHE.get(path)
        if not force and hit and hit[0] == stamp:
            items = hit[1]
        else:
            items = []
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                data = {}
            if isinstance(data, dict):
                keys = ["iCubeAuthInfo://icube.cloudide"] + [
                    k for k in data.keys()
                    if isinstance(k, str) and k.startswith("iCubeAuthInfo://")
                    and k not in ("iCubeAuthInfo://icube.cloudide", "iCubeAuthInfo://usertag")
                    and not k.startswith("iCubeAuthInfo://icube-dc")
                ]
                for key in keys:
                    val = data.get(key)
                    if isinstance(val, dict):
                        obj = val
                    else:
                        plain = _icube_decrypt_text(str(val or ""))
                        if not plain:
                            continue
                        try:
                            obj = json.loads(plain.decode("utf-8"))
                        except Exception:
                            continue
                    acc = _account_from_icube(obj, path)
                    if acc and all(x.get("uid") != acc["uid"] for x in items):
                        items.append(acc)
            _LOCAL_CACHE[path] = (stamp, items)
        for a in items:
            if a["uid"] not in seen:
                seen.add(a["uid"])
                out.append(a)
    return out


def current_local_uids() -> set[str]:
    """读取本机 TRAE 客户端当前登录账号 UID（最多返回一个，避免历史残留导致多选）。

    优先读取客户端登录缓存（`iCubeAuthInfo://icube.cloudide` 等），没有时回退
    `iCubeAuthInfo://usertag` 中与当前客户端区域匹配的 UID；CN 客户端与 intl 客户端
    同时存在时只取 CN（`trae_cn`）。
    """
    paths = local_storage_paths()
    target = ""
    is_cn = True
    if os.environ.get("TRAE_STATE_JSON"):
        target = paths[0] if paths else ""
    else:
        for p in paths:
            if os.path.isfile(p):
                target = p
                is_cn = "Trae CN" in p.replace("\\", "/")
                break
    if not target and paths:
        target = paths[0]

    def _norm(p: str) -> str:
        v = os.path.normcase(os.path.normpath(os.path.expanduser(str(p or ""))))
        return v

    if target:
        want = _norm(target)
        try:
            for a in read_local_accounts():
                if _norm(a.get("source_file") or "") == want:
                    uid = str(a.get("uid") or "").strip()
                    if uid:
                        return {uid}
        except Exception:
            pass

    if not target or not os.path.isfile(target):
        return set()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return set()
    if not isinstance(data, dict):
        return set()
    val = data.get("iCubeAuthInfo://usertag")
    if isinstance(val, str) and val.strip():
        plain = _icube_decrypt_text(val.strip())
        if plain:
            try:
                val = json.loads(plain.decode("utf-8"))
            except Exception:
                val = None
    if not isinstance(val, dict):
        return set()
    digits: list[tuple[str, str]] = []
    for key, tag in val.items():
        uid = str(key or "").strip()
        if uid.isdigit():
            digits.append((uid, str(tag or "").strip().lower()))
    if not digits:
        return set()
    if is_cn:
        matched = [uid for uid, tag in digits if tag in ("", "cn", "china")]
    else:
        matched = [uid for uid, tag in digits if tag not in ("cn", "china")]
    if not matched and len(digits) == 1:
        matched = [digits[0][0]]
    return {matched[-1]} if matched else set()


def _checkin_headers(acc: dict) -> dict:
    h = {
        "Accept": "application/json, text/plain, */*", "Content-Type": "application/json",
        "Origin": "https://www.trae.cn", "Referer": "https://www.trae.cn/",
        "User-Agent": UA, "x-app-type": "trae", "x-user-region": "cn",
        "Authorization": f"Cloud-IDE-JWT {acc['access_token']}",
    }
    h["x-device-id"] = _checkin_device_id(acc)
    return h


def _checkin_device_id(acc: dict) -> str:
    """签到 / 支付接口所需的 x-device-id：必须是 Trae CN 的 15 位纯数字形态。

    登录注册用的 device_id 如果是旧版生成的 32 位 hex（或不是 15 位数字），
    签到会被风控返回 9074；这里为每个账号稳定派生一个 15 位数字设备号。
    """
    stored = str(acc.get("device_id") or "")
    if stored.isdigit() and len(stored) == 15:
        return stored
    seed = f"{acc.get('uid') or ''}:{acc.get('id') or ''}:{acc.get('device_id') or ''}"
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    num = int.from_bytes(digest[:8], "big")
    return str(1 + num % 9) + str(num % 10**14).zfill(14)


def _code_message(code: int, message: str) -> str:
    if code == 1001:
        return "会话失效，请重新登录"
    if code == 9074:
        return "签到被拒绝（账号风控限制）"
    return f"签到接口返回异常 (code={code}): {message}" if message else f"签到接口返回异常 (code={code})"


class TraeAuthError(RuntimeError):
    """TRAE 登录态已失效（refresh token 无法续期）。"""


def is_auth_error_status(st: dict | None) -> bool:
    st = st or {}
    if st.get("ok"):
        return False
    code = st.get("code")
    msg = str(st.get("message") or "")
    if code in (1001, 4014, "1001", "4014"):
        return True
    from . import cockpit
    if cockpit.is_auth_error(msg):
        return True
    return any(k in msg.lower() for k in ("会话失效", "登录已过期", "登录已失效", "未授权"))


def _account_extra(acc: dict) -> dict:
    raw = (acc or {}).get("extra")
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _is_cockpit_account(acc: dict) -> bool:
    extra = _account_extra(acc)
    return extra.get("source") in ("cockpit", "cockpit_import") or bool(extra.get("cockpit_id"))


def _is_auth_code(value) -> bool:
    return value in (1001, 4014, "1001", "4014")


def _cockpit_record(base: dict) -> dict | None:
    """只读查找与当前账号对应的 Cockpit TRAE 记录。"""
    uid = str(base.get("uid") or "")
    extra = _account_extra(base)
    cockpit_id = str(extra.get("cockpit_id") or "")
    try:
        from . import transfer
        records = transfer.read_cockpit_trae_accounts(force=True)
    except Exception:
        return None
    rec = None
    if cockpit_id:
        rec = next((x for x in records if str(x.get("cockpit_id") or "") == cockpit_id), None)
    if rec is None and uid:
        rec = next((x for x in records if str(x.get("uid") or "") == uid), None)
    return rec if isinstance(rec, dict) else None


def _adopt_cockpit_credentials(acc: dict, base: dict, rec: dict) -> bool:
    """从 Cockpit 导入的 TRAE 账号：采用 Cockpit 里更新的登录态。

    TRAE 的 refresh token 每次轮换后会令旧凭据失效；Cockpit 继续使用同一账号时
    会定期刷新并写回自己的目录。这里只读 Cockpit 已显式导入过的同账号记录，
    不改写 Cockpit 文件，也不用于本地/独立 OAuth 账号。
    """
    if not _is_cockpit_account(base) or not isinstance(rec, dict):
        return False
    from . import accounts, store

    new_access = str(rec.get("access_token") or "")
    new_refresh = str(rec.get("refresh_token") or "")
    old_access = str(base.get("access_token") or "")
    if not new_access or new_access == old_access:
        return False
    old_exp = _jwt_exp(old_access) or int(base.get("expires_at") or 0)
    new_exp = _jwt_exp(new_access) or int(rec.get("expires_at") or 0)
    if new_exp and new_exp <= time.time() + 30:
        return False
    if old_exp and new_exp and new_exp < old_exp:
        return False

    fields = {"access_token": new_access}
    if new_refresh:
        fields["refresh_token"] = new_refresh
    for key in ("device_id", "machine_id", "device_key"):
        if rec.get(key):
            fields[key] = rec.get(key)
    conn = store.connect()
    try:
        accounts.update_account(conn, base["id"], **fields)
    finally:
        conn.close()
    acc.update(fields)
    return True


def _refresh_token(acc: dict) -> bool:
    """用 refresh_token 换新的 access_token，成功写回数据库。

    TRAE 的 refresh token 可能轮换；同一账号的额度轮询、状态轮询和手动请求并发时，
    必须串行刷新，并在真正请求前读取库里最新 refresh token，避免旧 token 被重复使用。
    """
    if not acc.get("id"):
        return False
    from . import accounts, store

    with _account_token_lock(str(acc["id"])):
        conn = store.connect()
        try:
            latest = accounts.get_account(conn, acc["id"])
        finally:
            conn.close()
        if latest:
            latest_access = str(latest.get("access_token") or "")
            latest_refresh = str(latest.get("refresh_token") or "")
            # 其它线程可能已经完成轮换；若新 access token 仍有效，直接复用结果。
            if latest_access and latest_access != str(acc.get("access_token") or ""):
                exp = _jwt_exp(latest_access)
                if not exp or exp > time.time() + 30:
                    acc["access_token"] = latest_access
                    if latest_refresh:
                        acc["refresh_token"] = latest_refresh
                    return True
            if latest_refresh:
                acc["refresh_token"] = latest_refresh

        base = latest or acc
        # 从 Cockpit 显式导入的账号先跟随 Cockpit 的最新登录态；
        # 不自行轮换共享的 refresh token，避免把仍在使用的 Cockpit 登录态顶掉。
        if _is_cockpit_account(base):
            rec = _cockpit_record(base)
            if rec is not None:
                if _adopt_cockpit_credentials(acc, base, rec):
                    return True
                return False
            # Cockpit 中已没有该账号：按普通账号刷新自己的 refresh token。

        # 从本机 TRAE CN 客户端导入的账号：客户端刷新后 token 会更新，先采用本机较新的登录态，
        # 尽量避免与正在运行的客户端重复轮换 refresh token。
        if str(_account_extra(base).get("source") or "") == "local" and not _is_cockpit_account(base):
            try:
                recs = read_local_accounts(force=True)
            except Exception:
                recs = []
            rec = next((r for r in recs if str(r.get("uid") or "") == str(base.get("uid") or acc.get("uid") or "")), None)
            if rec:
                new_access = str(rec.get("access_token") or "")
                if new_access and new_access != str(acc.get("access_token") or ""):
                    new_exp = _jwt_exp(new_access) or int(rec.get("expires_at") or 0)
                    if not new_exp or new_exp > time.time() + 30:
                        fields = {"access_token": new_access}
                        if rec.get("refresh_token"):
                            fields["refresh_token"] = str(rec["refresh_token"])
                        conn = store.connect()
                        try:
                            accounts.update_account(conn, acc["id"], **fields)
                        finally:
                            conn.close()
                        acc.update(fields)
                        return True

        refresh_token = str(acc.get("refresh_token") or "")
        if not refresh_token:
            return False
        body = {"ClientID": CLIENT_ID, "RefreshToken": refresh_token,
                "ClientSecret": "-", "UserID": ""}
        for origin in API_ORIGINS_CN:
            status, data = _http_json(origin + REFRESH_EXCHANGE, body)
            token = _pick(data, [["Result", "AccessToken"], ["Result", "accessToken"], ["Result", "Token"],
                                 ["result", "accessToken"], ["result", "access_token"],
                                 ["data", "accessToken"], ["accessToken"], ["access_token"], ["token"]])
            if status < 300 and token:
                new_refresh = _pick(data, [["Result", "RefreshToken"], ["Result", "refreshToken"],
                                           ["result", "refreshToken"], ["data", "refreshToken"],
                                           ["refreshToken"], ["refresh_token"]])
                saved_refresh = str(new_refresh) if new_refresh else refresh_token
                conn = store.connect()
                try:
                    accounts.update_account(conn, acc["id"], access_token=str(token),
                                            refresh_token=saved_refresh)
                finally:
                    conn.close()
                acc["access_token"] = str(token)
                acc["refresh_token"] = saved_refresh
                return True
        return False


def _call_checkin(acc: dict, url: str, retry: bool = True) -> dict:
    if not acc.get("access_token"):
        if not retry or not _refresh_token(acc):
            return {"http": 401, "data": {}}
        retry = False
    status, data = _http_json(url, {"req_source": 1}, _checkin_headers(acc), timeout=30)
    if status == 401 or data.get("code") == 1001 or data.get("code") == 4014:
        if retry and _refresh_token(acc):
            return _call_checkin(acc, url, retry=False)
    return {"http": status, "data": data if isinstance(data, dict) else {}}


def get_status(acc: dict) -> dict:
    res = _call_checkin(acc, CHECKIN_STATUS)
    d = res["data"]
    code = d.get("code", 0)
    if res["http"] >= 300 or code != 0:
        return {"ok": False, "code": code, "message": _code_message(code, d.get("message", ""))
                if code else f"HTTP {res['http']} {d}"}
    return {"ok": True, "checked_in": bool(d.get("checked_in")), "credits": int(d.get("credits") or 0),
            "extra_credits": int(d.get("extra_credits") or 0), "enable": bool(d.get("enable", True))}


def claim(acc: dict) -> dict:
    """返回 {status: success|already_checked|invalid|failed, message, credits}"""
    res = _call_checkin(acc, CHECKIN_CLAIM)
    d = res["data"]
    code = d.get("code", 0)
    message = _code_message(code, d.get("message", "")) if code else str(d.get("message") or "")
    auth_bad = res["http"] in (401, 403) or code in (1001, 4014) or is_auth_error_status(
        {"code": code, "message": message}
    )
    if res["http"] >= 300:
        return {"status": "invalid" if auth_bad else "failed", "auth": auth_bad,
                "message": message or f"HTTP {res['http']}: {str(d)[:160]}"}
    if code == 9095:
        st = get_status(acc)
        return {"status": "already_checked", "message": "今日已签到",
                "credits": st.get("credits") if st.get("ok") else None}
    if code != 0:
        return {"status": "invalid" if auth_bad else "failed", "auth": auth_bad,
                "message": message or "签到失败"}
    st = get_status(acc)
    credits = st.get("credits") if st.get("ok") else None
    msg = f"签到成功 · 共 {credits} 积分" if credits is not None else "签到成功"
    return {"status": "success", "message": msg, "credits": credits}

# ---------- 积分余额 / 明细 ----------

PAY_STATUS = "https://api.trae.cn/trae/api/v1/pay/ide_user_pay_status"
ENT_USAGE = "https://api.trae.cn/trae/api/v1/pay/ide_user_ent_usage"

PLAN_LABEL = {
    "free": "免费版", "免费": "免费版", "免费版": "免费版",
    "pro": "Pro", "pro+": "Pro+", "lite": "Lite", "ultra": "Ultra",
    "trial": "Pro", "cnexpress": "CNExpress", "enterprise": "企业版", "team": "团队版",
}
# 对齐 Cockpit src/types/trae.ts 的 TRAE_PRODUCT_TYPE
TRAE_PRODUCT_TYPE = {
    "FREE": 0, "PRO": 1, "PACKAGE": 2, "PROMO_CODE": 3, "PRO_PLUS": 4,
    "PRO_PLUS_PACK": 5, "ULTRA": 6, "PAY_GO": 7, "LITE": 8, "TRIAL": 9,
    "CN_EXPRESS": 100,
}
TRAE_PLAN_ORDER_CN = (100, 6, 5, 4, 1, 9, 8, 0)
TRAE_PLAN_ORDER = (6, 4, 1, 9, 8, 0)


def _trae_pack_product_type(pack: dict) -> int | None:
    if not isinstance(pack, dict):
        return None
    base = pack.get("entitlement_base_info") if isinstance(pack.get("entitlement_base_info"), dict) else {}
    raw = base.get("product_type") if base.get("product_type") is not None else pack.get("product_type")
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def _trae_identity_from_product_type(pt: int | None) -> str:
    return {
        TRAE_PRODUCT_TYPE["CN_EXPRESS"]: "CNExpress",
        TRAE_PRODUCT_TYPE["ULTRA"]: "Ultra",
        TRAE_PRODUCT_TYPE["PRO_PLUS"]: "Pro+",
        TRAE_PRODUCT_TYPE["PRO_PLUS_PACK"]: "Pro+",
        TRAE_PRODUCT_TYPE["PRO"]: "Pro",
        TRAE_PRODUCT_TYPE["TRIAL"]: "Pro",
        TRAE_PRODUCT_TYPE["LITE"]: "Lite",
        TRAE_PRODUCT_TYPE["FREE"]: "Free",
    }.get(pt)


def _trae_plan_from_usage(usage: dict, prefer_cn: bool = True) -> str:
    """参考 Cockpit getUsageStatusFromPackList：按有效权益包 product_type 选套餐标识。"""
    packs = usage.get("user_entitlement_pack_list") if isinstance(usage, dict) else None
    if not isinstance(packs, list) or not packs:
        return ""
    by_type: dict[int, dict] = {}
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        pt = _trae_pack_product_type(pack)
        if pt == TRAE_PRODUCT_TYPE["PROMO_CODE"]:
            continue
        if pt is not None and pt not in by_type:
            by_type[pt] = pack
    order = TRAE_PLAN_ORDER_CN if prefer_cn else TRAE_PLAN_ORDER
    selected_type = None
    selected_pack = None
    for pt in order:
        if pt in by_type:
            selected_type, selected_pack = pt, by_type[pt]
            break
    if selected_pack is not None:
        if prefer_cn:
            desc = str(selected_pack.get("display_desc") or "").strip()
            if desc:
                return desc
        ident = _trae_identity_from_product_type(selected_type)
        if ident:
            return ident
    return "Free"


ENT_USAGE_V2 = "https://api.trae.cn/trae/api/v2/pay/ide_user_ent_usage"
PAY_STATUS_V2 = "https://api.trae.cn/trae/api/v2/pay/ide_user_pay_status"


def _v2_pay(acc: dict, url: str, body: dict, retry: bool = True) -> dict:
    """v2 支付接口：POST JSON，401 / 1001 时刷新 token 重试一次。

    失败时返回带 __error__ 的内部结果，方便上层把账号标记为登录失效，
    避免把空响应误当成「0 积分」写回额度缓存。
    """
    if not acc.get("access_token"):
        if not retry or not _refresh_token(acc):
            return {"__error__": "auth", "__message__": "登录已失效，请重新登录"}
        retry = False
    status, data = _http_json(url, body, _checkin_headers(acc), timeout=25)
    if not isinstance(data, dict):
        data = {}
    auth_code = _is_auth_code(data.get("code"))
    if status in (401, 403) or auth_code:
        if retry and _refresh_token(acc):
            return _v2_pay(acc, url, body, retry=False)
    if status in (401, 403) or auth_code:
        return {"__error__": "auth", "__status__": status,
                "__message__": str(data.get("message") or "登录已失效，请重新登录")[:200]}
    if status >= 300:
        return {"__error__": "http", "__status__": status,
                "__message__": str(data.get("message") or f"HTTP {status}")[:200]}
    return data


def _auth_get_json(acc: dict, url: str, retry: bool = True) -> dict:
    h = _checkin_headers(acc)
    h.pop("Content-Type", None)
    req = urllib.request.Request(url, headers=h, method="GET")
    status, raw = 0, ""
    try:
        with urllib.request.urlopen(req, timeout=20, context=_ssl_ctx()) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {}
    if (status == 401 or (isinstance(data, dict) and _is_auth_code(data.get("code")))) and retry and _refresh_token(acc):
        return _auth_get_json(acc, url, retry=False)
    return data if isinstance(data, dict) else {}


def _fmt_ts(ts, fmt: str = "%Y-%m-%d") -> str | None:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts).strftime(fmt)


def _num(v):
    """JSON 数字归一：整数值输出 int，小数保留两位。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    if f != f:  # NaN
        return 0
    return int(f) if f == int(f) else round(f, 2)


# 套餐类（会员积分）包类型，与 cockpit TRAE_CN_CREDIT_PLAN_PRODUCT_TYPES 对齐；
# 其余（签到奖励 / 每月赠送 / 活动赠送等，product_type=2）统一归到「奖励积分」。
_PLAN_PRODUCT_TYPES = {0, 1, 4, 6, 8, 9, 10, 11}


def _pack_quota(pack: dict) -> dict:
    base = pack.get("entitlement_base_info") or {}
    extra = base.get("product_extra") or {}
    sub = (extra.get("subscription_extra") or {}).get("quota") or {}
    pkg = (extra.get("package_extra") or {}).get("quota") or {}
    q = base.get("quota") or {}
    return q or sub or pkg or pack.get("quota") or {}


def _aggregate(items: list[dict]) -> dict:
    unlimited = any(i.get("unlimited") for i in items)
    total = sum(i["total"] for i in items if not i.get("unlimited"))
    remain = sum(i["remaining"] for i in items if not i.get("unlimited"))
    used = sum(i["used"] for i in items if not i.get("unlimited"))
    pct = round(min(100, max(0, used / total * 100)), 1) if total > 0 and not unlimited else 0
    return {"total": total, "remaining": remain, "used": _num(used), "used_percent": pct,
            "unlimited": unlimited}


def earliest_expiry(detail: dict) -> str | None:
    """返回仍有余量且未过期的最早到期日期（YYYY-MM-DD），与前端「最近到期」口径一致。"""
    today = date.today()
    best_d = None
    best_s = None
    for group in (detail or {}).get("groups") or []:
        for item in group.get("items") or []:
            if not isinstance(item, dict) or item.get("unlimited"):
                continue
            try:
                rem = float(item.get("remaining") or 0)
            except (TypeError, ValueError):
                continue
            if rem <= 0:
                continue
            raw = str(item.get("expire_at") or "").strip()
            if len(raw) < 10:
                continue
            try:
                d = date.fromisoformat(raw[:10])
            except ValueError:
                continue
            if d < today:
                continue
            if best_d is None or d < best_d:
                best_d, best_s = d, raw[:10]
    return best_s


def refresh_account_credits(conn, acc_id: str, acc: dict | None = None) -> dict:
    """拉取 TRAE 额度并同步账号状态（失效时写回 status=invalid）。"""
    from . import accounts
    full = acc or accounts.get_account(conn, acc_id)
    if not full:
        raise RuntimeError("账号不存在")
    try:
        detail = fetch_credits(full)
    except TraeAuthError as exc:
        accounts.update_account(conn, acc_id, status="invalid", last_error=str(exc)[:300])
        raise
    accounts.set_credit_detail(conn, acc_id, detail)
    accounts.update_account(conn, acc_id, status="ok", last_error=None)
    return detail


def fetch_credits(acc: dict) -> dict:
    """获取 TRAE 积分余额与明细。

    口径与 cockpit 对齐，走 v2 支付接口（POST）：
    - ide_user_ent_usage  body {"require_usage": true, "req_source": 1}
      返回 usage_summary.total_amount / consumed_amount、total_balance、
      expiring_soon_credits 以及 user_entitlement_pack_list（每个积分包一条）。
    - ide_user_pay_status  body {"req_source": 1}  取套餐标识 user_pay_identity_str。
    - checkin_credits/status 只用于判断今天是否已签到，它返回的 credits 只是当日签到奖励，不是总余额。
    """
    now = datetime.now().isoformat(timespec="seconds")
    usage = _v2_pay(acc, ENT_USAGE_V2, {"require_usage": True, "req_source": 1})
    if usage.get("__error__") == "auth":
        raise TraeAuthError(usage.get("__message__") or "登录已失效，请重新登录")
    if usage.get("__error__"):
        raise RuntimeError(usage.get("__message__") or "额度接口请求失败")
    pay = _v2_pay(acc, PAY_STATUS_V2, {"req_source": 1})
    if pay.get("__error__") == "auth":
        raise TraeAuthError(pay.get("__message__") or "登录已失效，请重新登录")
    if pay.get("__error__"):
        pay = {}

    checked_in = None
    st = get_status(acc)
    if st.get("ok"):
        checked_in = bool(st.get("checked_in"))
    elif is_auth_error_status(st):
        raise TraeAuthError(st.get("message") or "登录已失效，请重新登录")

    # 参考 Cockpit getTraePlanBadge：优先 usage 权益包 product_type，其次 pay_status/entitlement 标识。
    prefer_cn = str(acc.get("platform") or PLATFORM) == PLATFORM
    usage_plan_raw = _trae_plan_from_usage(usage, prefer_cn=prefer_cn)
    pay_plan_raw = str(pay.get("user_pay_identity_str") or "").strip()
    ent_plan_raw = ""
    if isinstance(pay.get("entitlementInfo"), dict):
        ent_plan_raw = str(pay["entitlementInfo"].get("identityStr") or "").strip()
    if not ent_plan_raw:
        ent_plan_raw = str(pay.get("identityStr") or usage.get("identityStr") or "").strip()
    plan_raw = usage_plan_raw or pay_plan_raw or ent_plan_raw
    plan = PLAN_LABEL.get(plan_raw.lower(), plan_raw or None) if plan_raw else None

    base_items: list[dict] = []
    bonus_items: list[dict] = []
    monthly_items: list[dict] = []
    for pack in usage.get("user_entitlement_pack_list") or []:
        base = pack.get("entitlement_base_info") or {}
        quota = _pack_quota(pack)
        u = pack.get("usage") or {}
        # 与 cockpit 一致：只要求存在 credits_limit / credits_amount 任一字段，不按 status / is_hide 过滤
        if "credits_limit" not in quota and "credits_amount" not in u:
            continue
        limit_raw = quota.get("credits_limit")
        try:
            limit = int(limit_raw) if limit_raw is not None else 0
        except (TypeError, ValueError):
            limit = 0
        used = _num(u.get("credits_amount") or 0)
        if limit == -1:
            item = {"name": pack.get("display_desc") or pack.get("group_name") or "积分包",
                    "group": pack.get("group_name") or "", "total": None, "used": used,
                    "remaining": None, "unlimited": True,
                    "expire_at": _fmt_ts(base.get("end_time") or pack.get("expire_time")),
                    "claimed_at": _fmt_ts(base.get("start_time"))}
        elif limit > 0:
            item = {"name": pack.get("display_desc") or pack.get("group_name") or "积分包",
                    "group": pack.get("group_name") or "", "total": limit, "used": used,
                    "remaining": _num(max(limit - used, 0)), "unlimited": False,
                    "expire_at": _fmt_ts(base.get("end_time") or pack.get("expire_time")),
                    "claimed_at": _fmt_ts(base.get("start_time"))}
        else:
            continue
        prod_type = base.get("product_type")
        if prod_type is None:
            prod_type = pack.get("product_type")
        label_blob = f"{item.get('name') or ''} {item.get('group') or ''}"
        item["monthly"] = "每月" in label_blob
        if item["monthly"]:
            item["name"] = "基础体验包"
            item["group"] = "基础体验包"
            monthly_items.append(item)
        else:
            (base_items if prod_type in _PLAN_PRODUCT_TYPES else bonus_items).append(item)

    def _sorted(items):
        return sorted(items, key=lambda i: (i.get("expire_at") or "9999", i.get("name") or ""))

    groups = []
    for key, label, items in (("monthly", "基础体验包", monthly_items),
                              ("base", "会员积分", base_items), ("activity", "奖励积分", bonus_items)):
        agg = _aggregate(items)
        agg.update({"key": key, "label": label, "items": _sorted(items)})
        if agg["unlimited"] or agg["total"] > 0:
            groups.append(agg)
    monthly_summary = None
    if monthly_items:
        m_agg = _aggregate(monthly_items)
        m_exp = min([i.get("expire_at") for i in monthly_items if i.get("expire_at")], default=None)
        monthly_summary = {"label": "基础体验包", "remaining": m_agg["remaining"],
                           "total": m_agg["total"] if m_agg["total"] else None}
        if m_exp:
            monthly_summary["expire_at"] = m_exp

    us = usage.get("usage_summary") or {}
    total_amount = usage.get("total_amount")
    if total_amount is None:
        total_amount = us.get("total_amount")
    consumed = us.get("consumed_amount")
    remaining = usage.get("total_balance")
    if remaining is None:
        remaining = usage.get("total_quota")
    if remaining is None:
        remaining = sum(g["remaining"] for g in groups if not g["unlimited"])
    if total_amount is None:
        total_amount = sum(g["total"] for g in groups if not g["unlimited"])
    if consumed is None:
        consumed = max((total_amount or 0) - (remaining or 0), 0)

    return {
        "total": _num(remaining),
        "total_amount": _num(total_amount),
        "consumed": _num(consumed),
        "plan": plan, "plan_raw": plan_raw,
        "checked_in": checked_in,
        "expiring_soon": _num(usage.get("expiring_soon_credits") or 0),
        "monthly": monthly_summary,
        "groups": groups,
        "updated_at": now,
    }

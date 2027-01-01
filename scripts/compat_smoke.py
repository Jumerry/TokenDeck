#!/usr/bin/env python3
"""跨平台兼容性冒烟测试（仅标准库；macOS / Windows / Linux 均可运行）。

CI 的 macOS 与 Windows job 都会执行：
    python scripts/compat_smoke.py

覆盖：SQLite 只读 URI、Windows 路径重绑、本地服务请求来源校验、
PyInstaller 冻结态解密回退、跨平台路径与应用定位等。
"""
from __future__ import annotations

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 隔离数据目录（必须在导入 store 之前设置）
_TMP = tempfile.mkdtemp(prefix="tokendeck-smoke-")
os.environ["WOOL_DATA_DIR"] = _TMP
os.environ["WOOL_ALLOW_REBIND_WHILE_RUNNING"] = "1"
# 隔离本机豆包 Cookie 库，避免冒烟测试触发真实 Keychain / 客户端数据读取
os.environ["DOUBAO_USER_DATA_DIR"] = os.path.join(_TMP, "missing-doubao")

from wooldash import apps, ospaths, sessions, sslctx, store, trae, wb  # noqa: E402

PASS = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"[ok] {name}")
    else:
        FAILURES.append(name)
        print(f"[FAIL] {name} {detail}".rstrip())


def _uri_case() -> None:
    data_dir = tempfile.mkdtemp(prefix="smoke uri 中文-")
    db_path = os.path.join(data_dir, "sample db.db")
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE t (k TEXT, v INTEGER)")
    con.execute("INSERT INTO t VALUES ('a', 1)")
    con.commit()
    con.close()
    uri = ospaths.sqlite_file_uri(db_path)
    check("sqlite_file_uri 不含反斜杠", "\\" not in uri, uri)
    roi = ospaths.sqlite_connect_ro(db_path)
    try:
        row = roi.execute("SELECT v FROM t WHERE k='a'").fetchone()
    finally:
        roi.close()
    check("sqlite_connect_ro 可读带空格/中文路径", row is not None and row[0] == 1)
    win_uri = ospaths.windows_sqlite_file_uri(r"C:\Users\张三\AppData\Local\a b.db")
    check("Windows 路径转 file:///C:/（各系统可验证）",
          win_uri == "file:///C:/Users/%E5%BC%A0%E4%B8%89/AppData/Local/a%20b.db?mode=ro", win_uri)
    if os.name == "nt":
        check("Windows sqlite_file_uri 使用正斜杠 URI",
              ospaths.sqlite_file_uri(r"C:\Users\张三\AppData\Local\a b.db")
              == "file:///C:/Users/%E5%BC%A0%E4%B8%89/AppData/Local/a%20b.db?mode=ro")


def _rebind_case() -> None:
    sep = os.sep
    base = tempfile.mkdtemp(prefix="smoke-rebind-")
    old_dir = os.path.join(base, "proj")
    new_dir = os.path.join(base, "proj2")
    os.makedirs(os.path.join(old_dir, "sub"), exist_ok=True)
    cfg = os.path.join(base, "cfg.json")
    with open(cfg, "w", encoding="utf-8") as fh:
        json.dump({"recent": [old_dir, os.path.join(old_dir, "sub"), "other"]}, fh)
    sessions._update_json_file(cfg, old_dir, new_dir)
    with open(cfg, encoding="utf-8") as fh:
        recent = json.load(fh)["recent"]
    check("_update_json_file 替换嵌套子路径", recent == [new_dir, os.path.join(new_dir, "sub"), "other"], str(recent))

    jl = os.path.join(base, "s.jsonl")
    with open(jl, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"cwd": old_dir}, ensure_ascii=False) + "\n")
    changed = sessions._replace_cwd_in_jsonl(jl, old_dir + sep, new_dir)
    with open(jl, encoding="utf-8") as fh:
        cwd = json.loads(fh.read())["cwd"]
    check("_replace_cwd_in_jsonl 兼容尾部路径分隔符", bool(changed) and cwd == new_dir, f"changed={changed} cwd={cwd}")

    if os.name == "nt":
        check("_same_dir 忽略大小写", sessions._same_dir(r"C:\Proj\Sub", "c:\\proj\\sub"))
    else:
        check("_same_dir 忽略尾部斜杠", sessions._same_dir("/tmp/proj/", "/tmp/proj"))

    # 混合分隔符：旧路径用反斜杠、JSON 里存正斜杠，也能替换到嵌套子路径
    cfg2 = os.path.join(base, "cfg2.json")
    with open(cfg2, "w", encoding="utf-8") as fh:
        json.dump({"recent": ["C:/proj", "C:/proj/sub"]}, fh)
    sessions._update_json_file(cfg2, "C:\\proj", "E:\\proj")
    with open(cfg2, encoding="utf-8") as fh:
        recent2 = json.load(fh)["recent"]
    check("_update_json_file 兼容混合分隔符子路径",
          recent2[0].startswith("E:") and recent2[1].startswith("E:") and recent2[1].endswith("/sub"),
          str(recent2))

    if os.name == "nt":
        vscdb = sessions._plat_cfg("workbuddy")["vscdb"]
        check("vscdb 路径不再写死 macOS Library", "Library" not in vscdb, vscdb)


def _store_case() -> None:
    c1 = store.connect()
    try:
        tables = {r[0] for r in c1.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        mode = c1.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        c1.close()
    check("store 建表完成", {"my_accounts", "imported_accounts", "checkin_logs"} <= tables)
    check("store 启用 WAL", str(mode).lower() == "wal", str(mode))
    c2 = store.connect()
    try:
        c2.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('smoke', '1')")
        c2.commit()
        v = store.meta_get(c2, "smoke")
    finally:
        c2.close()
    check("store 二次连接可写可读", v == "1", str(v))


def _server_guard_case() -> None:
    from wooldash import server

    server.rotate_session_token()
    token = server.session_token()
    httpd = server._LocalHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    host = f"127.0.0.1:{port}"

    def req(method: str, path: str, headers: dict | None = None, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            data = r.read()
            hdrs = {k.lower(): v for k, v in r.getheaders()}
            return r.status, data, hdrs
        finally:
            conn.close()

    try:
        code, _, _ = req("GET", "/api/ping", {"Host": host})
        check("正常本机 GET /api/ping 放行", code == 200, str(code))
        code, _, _ = req("GET", "/api/ping", {"Host": "127.0.0.1"})
        check("省略端口（非 80 端口服务）被拒绝", code == 403, str(code))
        code, _, _ = req("GET", "/api/ping", {"Host": "evil.example"})
        check("伪造 Host 被拒绝（防 DNS rebinding）", code == 403, str(code))
        code, _, _ = req("GET", "/api/ping", {"Host": host, "Sec-Fetch-Site": "cross-site"})
        check("跨站 Sec-Fetch-Site 被拒绝", code == 403, str(code))

        code, _, _ = req("GET", "/api/overview", {"Host": host})
        check("未携带会话令牌的 /api/* 被拒绝", code == 403, str(code))
        code, _, hdrs = req("GET", "/", {"Host": host})
        sc = hdrs.get("set-cookie", "")
        check("首页响应下发 HttpOnly 会话 Cookie",
              code == 200 and "td_token=" in sc and "HttpOnly" in sc and "SameSite=Strict" in sc, sc)
        cookie = sc.split(";", 1)[0]
        code, _, _ = req("GET", "/api/overview", {"Host": host, "Cookie": cookie})
        check("携带会话 Cookie 可访问 /api/overview", code == 200, str(code))
        code, _, _ = req("GET", "/api/overview", {"Host": host, "X-Token": "wrong"})
        check("错误 X-Token 被拒绝", code == 403, str(code))
        code, _, _ = req("GET", "/api/overview", {"Host": host, "X-Token": token})
        check("正确 X-Token 可访问 /api/overview", code == 200, str(code))

        auth = {"Host": host, "Content-Type": "application/json", "X-Token": token}
        code, _, _ = req("POST", "/api/xhx/claim/complete",
                         {**auth, "Origin": "http://127.0.0.1"}, b'{"key":"x"}')
        check("Origin 默认端口不匹配被拒绝", code == 403, str(code))
        code, _, _ = req("POST", "/api/xhx/claim/complete",
                         {**auth, "Content-Type": "text/plain", "Origin": f"http://{host}"},
                         b'{"key":"x"}')
        check("POST text/plain 被拒绝（防 CSRF 简单请求）", code == 403, str(code))
        code, _, _ = req("POST", "/api/xhx/claim/complete",
                         {**auth, "Origin": "https://evil.example"}, b'{"key":"x"}')
        check("POST 跨站 Origin 被拒绝", code == 403, str(code))
        code, _, _ = req("POST", "/api/xhx/claim/complete",
                         {"Host": host, "Content-Type": "application/json", "Origin": f"http://{host}"},
                         b'{"key":"x"}')
        check("同源 JSON POST 缺少令牌被拒绝", code == 403, str(code))
        code, _, _ = req("POST", "/api/xhx/claim/complete",
                         {**auth, "Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"},
                         b'{"key":"x"}')
        check("同源 JSON POST 不被 403 拦截", code != 403, str(code))
        code, _, _ = req("DELETE", "/api/accounts/missing", {"Host": host})
        check("DELETE 缺少令牌被拒绝", code == 403, str(code))
    finally:
        httpd.shutdown()
        httpd.server_close()


def _frozen_decrypt_case() -> None:
    import subprocess as sp

    orig_run = sp.run
    calls = []

    def fake_run(*a, **k):
        calls.append(a)
        raise AssertionError("frozen 状态不应启动子进程")

    had_frozen = hasattr(sys, "frozen")
    old_frozen = getattr(sys, "frozen", None)
    sys.frozen = True  # type: ignore[attr-defined]
    sp.run = fake_run  # type: ignore[assignment]
    try:
        out = wb._decrypt_many_parallel([], "key")
    finally:
        sp.run = orig_run  # type: ignore[assignment]
        if had_frozen:
            sys.frozen = old_frozen  # type: ignore[attr-defined]
        elif hasattr(sys, "frozen"):
            delattr(sys, "frozen")
    check("frozen 态并行解密不拉起子进程", out == {} and not calls, f"out={out} calls={calls}")


def _ssl_case() -> None:
    """验证打包后默认 CA 路径失效时仍能回退到系统证书（修复打包版 SSL 校验失败）。"""
    import ssl as _ssl

    ctx = sslctx.create_default_context()
    check("SSL 默认上下文包含系统 CA 证书", ctx.cert_store_stats().get("x509_ca", 0) > 0)
    empty = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
    orig = _ssl.create_default_context
    _ssl.create_default_context = lambda *a, **k: empty  # type: ignore[assignment]
    try:
        ctx2 = sslctx.create_default_context()
    finally:
        _ssl.create_default_context = orig  # type: ignore[assignment]
    check("空默认信任库自动回退系统 CA 且保持证书校验",
          ctx2.cert_store_stats().get("x509_ca", 0) > 0 and ctx2.verify_mode == _ssl.CERT_REQUIRED)


def _apps_and_trae_case() -> None:
    info = apps.app_info("workbuddy")
    check("app_info 返回当前系统标识", info.get("os") == apps.current_os(), str(info.get("os")))
    base = tempfile.mkdtemp(prefix="smoke-app-")
    if os.name == "nt":
        exe = os.path.join(base, "FakeApp.exe")
        open(exe, "wb").close()
        check("Windows 接受 .exe 自定义路径", apps._usable_override(exe) == exe)
        check("Windows 拒绝非可执行后缀", apps._usable_override(os.path.join(base, "x.txt")) is None)
        mi = trae._mac_info()
        check("TRAE 设备信息在 Windows 返回 win", len(mi) == 4 and mi[0] == "win" and mi[1] == "Microsoft", str(mi))
        url = trae._build_auth_url("https://example.test", "t", "http://127.0.0.1:1/cb", "ch",
                                   "1", "m", "Microsoft", "Windows 11", "win")
        check("TRAE 登录 URL 使用 win 设备类型", "x_device_type=win" in url, url[:120])
        from wooldash import winapi
        check("DPAPI 解密无效数据返回 None", winapi.dpapi_unprotect(b"not-dpapi") is None)
        sys.path.insert(0, os.path.join(ROOT, "app"))
        import windows_app  # noqa: E402
        check("windows_app.free_port 可用", isinstance(windows_app.free_port(19000, 20), int))
        check("webview2_runtime_present 返回 bool", isinstance(windows_app.webview2_runtime_present(), bool))
    else:
        app_dir = os.path.join(base, "Fake.app")
        os.makedirs(app_dir)
        check("macOS 接受 .app 目录自定义路径", apps._usable_override(app_dir) == app_dir)
        check("macOS 拒绝非 .app 路径", apps._usable_override("/bin/ls") is None)
        mi = trae._mac_info()
        check("TRAE 设备信息返回 4 元组", len(mi) == 4, str(mi))


def _windows_app_index_case() -> None:
    """模拟 Windows 目录结构验证 _find_app_windows 的 .lnk / .exe 定位与缓存。"""
    base = tempfile.mkdtemp(prefix="smoke-winapps-")
    roaming = os.path.join(base, "Roaming")
    programdata = os.path.join(base, "ProgramData")
    pf = os.path.join(base, "ProgramFiles")
    local = os.path.join(base, "Local")
    lnk_dir = os.path.join(roaming, "Microsoft", "Windows", "Start Menu", "Programs", "Fake")
    exe_dir = os.path.join(pf, "FakeApp")
    os.makedirs(lnk_dir, exist_ok=True)
    os.makedirs(exe_dir, exist_ok=True)
    os.makedirs(local, exist_ok=True)
    with open(os.path.join(lnk_dir, "FakeTool.lnk"), "wb") as fh:
        fh.write(b"")
    exe_path = os.path.join(exe_dir, "FakeExe.exe")
    with open(exe_path, "wb") as fh:
        fh.write(b"")
    saved = {k: os.environ.get(k) for k in ("APPDATA", "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")}
    apps._WIN_INDEX.clear()
    try:
        os.environ.update({"APPDATA": roaming, "ProgramData": programdata,
                           "ProgramFiles": pf, "ProgramFiles(x86)": os.path.join(base, "none"),
                           "LOCALAPPDATA": local})
        hit_lnk = apps._find_app_windows(["FakeTool.app"])
        check("Windows 索引找到开始菜单 .lnk", bool(hit_lnk) and hit_lnk.lower().endswith("faketool.lnk"), str(hit_lnk))
        hit_exe = apps._find_app_windows(["FakeExe.app"])
        check("Windows 索引找到安装目录 .exe", bool(hit_exe) and hit_exe.lower().endswith("fakeexe.exe"), str(hit_exe))
        check("Windows 索引未命中返回 None", apps._find_app_windows(["NoSuchApp.app"]) is None)
        check("Windows 索引已缓存", "index" in apps._WIN_INDEX)
    finally:
        apps._WIN_INDEX.clear()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main() -> int:
    for fn in (_uri_case, _rebind_case, _store_case, _server_guard_case,
               _ssl_case, _frozen_decrypt_case, _apps_and_trae_case, _windows_app_index_case):
        fn()
    total = PASS + len(FAILURES)
    print(f"\ncompat_smoke: {PASS}/{total} passed")
    if FAILURES:
        print("failed:", ", ".join(FAILURES))
        return 1
    return 0


if __name__ == "__main__":
    # Windows CI redirects stdout to a pipe, which can otherwise use an ANSI code page.
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())

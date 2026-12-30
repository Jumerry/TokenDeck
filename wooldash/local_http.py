"""本机回环 HTTP 回调服务的共享基类。

标准库 HTTPServer.server_bind() 会调用 socket.getfqdn(host) 做反向 DNS 解析；
在 Windows（尤其配置了不稳定 DNS 或代理的企业网络）上可能阻塞数秒到数十秒，
导致授权页迟迟不弹出。回环地址无需解析主机名，这里直接使用绑定地址。
"""
from __future__ import annotations

import os
import socketserver
from http.server import ThreadingHTTPServer


class LoopbackHTTPServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 允许抢占已被监听的端口，不启用端口复用
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

"""跨平台 SSL 信任库测试（PyInstaller 打包版 CA 路径失效修复）。"""
from __future__ import annotations

import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wooldash import (
    huaweiyundao, mm, mm_oauth, sslctx, trae, updater, wb, xiaohuanxiong,
)

DUMMY_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIC+DCCAeCgAwIBAgIUeeZd5zqGPOu1Y/vV+TaRt/vQnDkwDQYJKoZIhvcNAQEL
BQAwHDEaMBgGA1UEAwwRVG9rZW5EZWNrIFRlc3QgQ0EwHhcNMjYxMjMwMDEyMjA2
WhcNMzYxMjI3MDEyMjA2WjAcMRowGAYDVQQDDBFUb2tlbkRlY2sgVGVzdCBDQTCC
ASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEBAJlSZ02CWCI199tk4z5PUF11
uDzz6l6ouzA8LgNcuzdMSqz3roQ0b4Ckc2tflelPx3zIhECvO8xsIK06fwE69uJx
b2UYumkaw9iUrGiIcy0/8sMMzqSUJj9DwAjAGwdGSkAuwdEUlhQt6ppwdr2Cxr6t
DvB6r9EUEGBDEgQRnslOtlJBfUW8kAIYQro6O26rUNU/9yg0MCmWGiHEbqdeBuHs
jhlyqihv9QrR2pU5bChWjV139m5rFxYvbvjA79tDqeI5LTRiSlYGS0IgPGXHyNy6
rs/zjjjvf9PlC+w9kSrEiR2pUhuf4OP+qSZlE0jDXP5L13QWyp3GacawmL7enGUC
AwEAAaMyMDAwHQYDVR0OBBYEFPL1ZRt2c6BAA9aleYcUZ77RNUOrMA8GA1UdEwEB
/wQFMAMBAf8wDQYJKoZIhvcNAQELBQADggEBAI/BtectXiItollZzEd0aDRFuxWt
wwyO9FWlNw4/N43KORt4Pd+ZTMB4yB7e7kSFI+bTfSu5ZzEfis7P1qDR5CfjhxSi
9cx147oB6tt6wBRKPNhan32L0/6rZeOrdKLSIYpF8CnErO3HEvkzic6V9TF31x39
q8h6RaZK4Q6eDgc92D801eKw6a37z3uImSrP5+DPfWZrcf3rpExGAdKYRMkmg5rp
G7/mbg5FVvdfFTr+gURQzCQQO+fMM5f5SkftdPvttqJWJUiKrtYVv9XqYj/Dx088
JmnsYkEIQPMRoamaOQ3EXFy/3awoW68BYyCqwcgobqA4TTJsjyFwO1m35GQ=
-----END CERTIFICATE-----
"""


class SslctxTests(unittest.TestCase):
    def test_default_context_has_system_ca(self) -> None:
        ctx = sslctx.create_default_context()
        self.assertGreater(ctx.cert_store_stats().get("x509_ca", 0), 0)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_empty_trust_store_falls_back_to_system_or_dummy(self) -> None:
        empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.assertEqual(empty.cert_store_stats().get("x509_ca", 0), 0)
        with tempfile.TemporaryDirectory() as d:
            pem = os.path.join(d, "cacert.pem")
            Path(pem).write_text(DUMMY_CA_PEM, encoding="utf-8")
            with mock.patch.object(ssl, "create_default_context", return_value=empty), \
                    mock.patch.object(sslctx, "ca_bundle_candidates", return_value=[pem]):
                ctx = sslctx.create_default_context()
            self.assertGreater(ctx.cert_store_stats().get("x509_ca", 0), 0)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)

    def test_empty_trust_store_uses_real_system_bundle(self) -> None:
        # 真实系统 CA 回退（POSIX 读取 /etc/ssl/cert.pem 等；Windows 读取系统证书库）
        empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with mock.patch.object(ssl, "create_default_context", return_value=empty):
            ctx = sslctx.create_default_context()
        self.assertGreater(ctx.cert_store_stats().get("x509_ca", 0), 0)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_env_ssl_cert_file_and_explicit_cafile(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            pem = os.path.join(d, "custom-ca.pem")
            Path(pem).write_text(DUMMY_CA_PEM, encoding="utf-8")
            ctx = sslctx.create_default_context(cafile=pem)
            self.assertGreater(ctx.cert_store_stats().get("x509_ca", 0), 0)
            empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            with mock.patch.object(ssl, "create_default_context", return_value=empty), \
                    mock.patch.dict(os.environ, {"SSL_CERT_FILE": pem}):
                ctx2 = sslctx.create_default_context()
                self.assertGreater(ctx2.cert_store_stats().get("x509_ca", 0), 0)
                self.assertIn(pem, sslctx.ca_bundle_candidates())

    def test_never_falls_back_to_unverified_context(self) -> None:
        empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with mock.patch.object(ssl, "create_default_context", return_value=empty), \
                mock.patch.object(sslctx, "ca_bundle_candidates", return_value=[]), \
                mock.patch.object(sslctx, "_load_windows_store", return_value=False):
            ctx = sslctx.create_default_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_macos_system_keychain_roots_are_loaded(self) -> None:
        empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        done = mock.Mock(returncode=0, stdout=DUMMY_CA_PEM)
        with mock.patch.object(sslctx.sys, "platform", "darwin"), \
                mock.patch.object(sslctx.shutil, "which", return_value="/usr/bin/security"), \
                mock.patch.object(sslctx.os.path, "isfile", return_value=True), \
                mock.patch.object(sslctx.subprocess, "run", return_value=done) as run:
            loaded = sslctx._load_macos_keychain(empty)
        self.assertTrue(loaded)
        self.assertGreater(empty.cert_store_stats().get("x509_ca", 0), 0)
        self.assertTrue(run.called)
        with mock.patch.object(sslctx.sys, "platform", "linux"):
            self.assertFalse(sslctx._load_macos_keychain(empty))

    def test_all_platform_ssl_helpers_use_fallback_context(self) -> None:
        mods = (wb, mm, mm_oauth, huaweiyundao, xiaohuanxiong, trae, updater)
        with tempfile.TemporaryDirectory() as d:
            pem = os.path.join(d, "cacert.pem")
            Path(pem).write_text(DUMMY_CA_PEM, encoding="utf-8")
            empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            with mock.patch.object(ssl, "create_default_context", return_value=empty), \
                    mock.patch.object(sslctx, "ca_bundle_candidates", return_value=[pem]), \
                    mock.patch.object(sslctx, "_DEFAULT_CTX", None):
                shared = sslctx.default_context()
                self.assertIsNotNone(shared)
                self.assertGreater(shared.cert_store_stats().get("x509_ca", 0), 0)
                self.assertEqual(shared.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(shared.check_hostname)
                for m in mods:
                    self.assertIs(m._ssl_ctx, sslctx.default_context, m.__name__)
                    ctx = m._ssl_ctx()
                    self.assertIs(ctx, shared, m.__name__)

    def test_all_https_urlopen_calls_pass_explicit_context(self) -> None:
        # 防止后续新增的 HTTPS 请求漏传 context（回退到可能为空的全局默认信任库）
        root = Path(__file__).resolve().parent.parent / "wooldash"
        offenders = []
        import re
        for path in sorted(root.glob("*.py")):
            src = path.read_text(encoding="utf-8")
            for call in re.finditer(r"urllib\.request\.urlopen\((.*?)\)", src, re.S):
                snippet = call.group(0)
                if "context=" not in snippet:
                    offenders.append((path.name, snippet.splitlines()[0][:100]))
        self.assertEqual(offenders, [], f"存在未显式传入 SSL context 的 urlopen 调用: {offenders}")


if __name__ == "__main__":
    unittest.main()

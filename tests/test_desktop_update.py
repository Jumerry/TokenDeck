"""Desktop update selection, installation handoff and rollback with isolated fixtures."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

import _support
from wooldash import desktop_update, updater


class DesktopUpdateTests(_support.IsolatedCase):
    def setUp(self):
        super().setUp()
        self.quit = mock.Mock()
        self.desktop = desktop_update.Desktop("macos", Path(self.root) / "TokenDeck.app", self.quit)
        self.payload = b"trusted release fixture"
        self.asset = {"name": "TokenDeck-9.1.0-macOS.zip", "size": len(self.payload),
                      "digest": "sha256:" + hashlib.sha256(self.payload).hexdigest()}
        self.release = {"version": "9.1.0", "tag": "v9.1.0", "assets": [self.asset]}
        self._patch(mock.patch.object(updater, "_desktop", self.desktop))
        self._patch(mock.patch.object(updater, "_state", {**updater._state, "status": "idle"}))

    def _patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_install_selects_matching_version_and_package(self):
        for kind, suffix in (("macos", "macOS.zip"), ("windows-setup", "Windows-Setup.exe"),
                             ("windows-portable", "Windows.zip")):
            name = "TokenDeck-9.1.0-" + suffix
            asset = {"name": name}
            with self.subTest(kind=kind), mock.patch.object(updater, "_desktop", desktop_update.Desktop(
                    kind, self.desktop.target, self.quit)):
                self.assertIs(updater._desktop_asset({**self.release, "assets": [{"name": "other.zip"}, asset]}), asset)
                self.assertIsNone(updater._desktop_asset({**self.release, "prerelease": True}))
                self.assertIsNone(updater._desktop_asset({**self.release, "tag": "wrong"}))

    def test_macos_install_selects_current_architecture_and_accepts_legacy_zip(self):
        arm = {"name": "TokenDeck-9.1.0-macOS-arm64.zip", "size": 1}
        intel = {"name": "TokenDeck-9.1.0-macOS-x86_64.zip", "size": 2}
        legacy = {"name": "TokenDeck-9.1.0-macOS.zip", "size": 3}
        split_release = {**self.release, "assets": [legacy, intel, arm]}
        with mock.patch.object(updater, "platform_info", return_value=("macos", "arm64")):
            self.assertIs(updater._desktop_asset(split_release), arm)
            self.assertIs(updater.pick_asset(split_release["assets"]), arm)
        with mock.patch.object(updater, "platform_info", return_value=("macos", "x86_64")):
            self.assertIs(updater._desktop_asset(split_release), intel)
            self.assertIs(updater.pick_asset(split_release["assets"]), intel)
        with mock.patch.object(updater, "platform_info", return_value=("macos", "arm64")):
            self.assertIs(updater._desktop_asset({**self.release, "assets": [legacy]}), legacy)
            self.assertIsNone(updater._desktop_asset({**self.release, "assets": [intel]}))
            self.assertIsNone(updater.pick_asset([intel]))

    def test_default_automatic_update_respects_saved_switch(self):
        self.assertTrue(updater.auto_enabled())
        self.assertTrue(updater.set_auto_enabled(False)["ok"])
        self.assertFalse(updater.auto_enabled())
        with mock.patch.object(updater, "_fetch_release") as fetch:
            self.assertFalse(updater.start_install(automatic=True)["started"])
        fetch.assert_not_called()

    def test_verified_download_hands_off_to_installer(self):
        response = io.BytesIO(self.payload)
        response.headers = {"Content-Length": str(len(self.payload))}
        response.geturl = lambda: "https://release-assets.githubusercontent.com/fixture"
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=response) as urlopen, \
                mock.patch.object(desktop_update, "launch") as launch:
            updater._apply_worker(self.desktop, self.release, self.asset, automatic=True)
        self.assertEqual(updater.download_status()["state"]["status"], "installing")
        self.assertTrue(urlopen.call_args.args[0].full_url.startswith("https://github.com/Jumerry/TokenDeck/releases/download/"))
        desktop, path, version, result = launch.call_args.args
        self.assertEqual(path.read_bytes(), self.payload)
        self.assertEqual(updater._read_result()["version"], version)
        self.assertEqual(result, updater._result_path())
        self.assertIs(desktop, self.desktop)

    def test_bad_digest_keeps_old_app_running(self):
        response = io.BytesIO(b"x" * len(self.payload))
        response.headers = {"Content-Length": str(len(self.payload))}
        response.geturl = lambda: "https://release-assets.githubusercontent.com/fixture"
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=response), \
                mock.patch.object(desktop_update, "launch") as launch:
            updater._apply_worker(self.desktop, self.release, self.asset, automatic=True)
        launch.assert_not_called()
        self.assertIn("SHA-256", updater.download_status()["state"]["error"])
        self.assertFalse((updater._updates_dir() / self.asset["name"]).exists())
        self.assertEqual(updater._read_result(), {})

    def test_network_failure_retries_download_before_giving_up(self):
        """弱网下握手 / 读取超时会重试下载；重试成功即完成安装。"""
        response = io.BytesIO(self.payload)
        response.headers = {"Content-Length": str(len(self.payload))}
        response.geturl = lambda: "https://release-assets.githubusercontent.com/fixture"
        attempts = []

        def flaky(*args, **kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise urllib.error.URLError("timed out")
            return response

        with mock.patch.object(updater.urllib.request, "urlopen", side_effect=flaky), \
                mock.patch.object(updater.time, "sleep"), \
                mock.patch.object(desktop_update, "launch") as launch:
            updater._apply_worker(self.desktop, self.release, self.asset, automatic=True)
        self.assertEqual(len(attempts), 3)
        launch.assert_called_once()
        self.assertEqual(updater.download_status()["state"]["status"], "installing")

    def test_digest_mismatch_is_not_retried(self):
        """大小 / 校验和不符属于确定性失败，不做无谓重试。"""
        response = io.BytesIO(b"x" * len(self.payload))
        response.headers = {"Content-Length": str(len(self.payload))}
        response.geturl = lambda: "https://release-assets.githubusercontent.com/fixture"
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=response) as urlopen:
            updater._apply_worker(self.desktop, self.release, self.asset, automatic=True)
        self.assertEqual(urlopen.call_count, 1)
        self.assertIn("SHA-256", updater.download_status()["state"]["error"])

    def test_redirect_outside_trusted_https_download_hosts_is_rejected(self):
        response = io.BytesIO(self.payload)
        response.geturl = lambda: "http://github.com/fixture"
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=response), \
                mock.patch.object(desktop_update, "launch") as launch:
            updater._apply_worker(self.desktop, self.release, self.asset, automatic=True)
        launch.assert_not_called()
        self.assertIn("来源", updater.download_status()["state"]["error"])

    def test_previous_failed_install_is_not_retried_automatically(self):
        updater._write_result("error", self.release["version"], "disk full")
        with mock.patch.object(updater, "_fetch_release", return_value=(self.release, "")), \
                mock.patch.object(updater.threading, "Thread") as thread:
            self.assertFalse(updater.start_install(automatic=True)["started"])
            thread.assert_not_called()
            self.assertTrue(updater.start_install()["started"])
            thread.return_value.start.assert_called_once()

    def test_fallback_reads_release_checksum_manifest(self):
        digest = self.asset["digest"][7:]
        response = io.BytesIO(f"{digest}  {self.asset['name']}\n".encode())
        response.geturl = lambda: "https://release-assets.githubusercontent.com/fixture"
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=response) as request:
            self.assertEqual(updater._asset_digest(self.release, {**self.asset, "digest": ""}), digest)
        self.assertTrue(request.call_args.args[0].full_url.endswith("/v9.1.0/SHA256SUMS.txt"))

    def test_atom_fallback_keeps_only_assets_in_release_checksum_manifest(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>v9.1.0</title>
            <updated>2026-12-30T00:00:00Z</updated>
            <content>release notes</content>
            <link rel="alternate" href="https://github.com/Jumerry/TokenDeck/releases/tag/v9.1.0"/>
          </entry>
        </feed>"""
        digest = "a" * 64
        manifest = (
            f"{digest}  TokenDeck-9.1.0-macOS-arm64.zip\n"
            f"{digest}  TokenDeck-9.1.0-Windows.zip\n"
        )

        def response(payload: str, url: str):
            stream = io.BytesIO(payload.encode())
            stream.geturl = lambda: url
            return stream

        atom = response(xml, f"https://github.com/{updater.GITHUB_REPO}/releases.atom")
        checksums = response(
            manifest,
            f"https://github.com/{updater.GITHUB_REPO}/releases/download/v9.1.0/SHA256SUMS.txt",
        )
        with mock.patch.object(updater.urllib.request, "urlopen", side_effect=[atom, checksums]):
            release, error = updater._fetch_atom()

        self.assertEqual(error, "")
        self.assertEqual(
            [asset["name"] for asset in release["assets"]],
            ["TokenDeck-9.1.0-macOS-arm64.zip", "TokenDeck-9.1.0-Windows.zip"],
        )
        self.assertEqual(release["assets"][0]["digest"], "sha256:" + digest)

    def test_rejects_escaping_archive_paths_before_macos_extraction(self):
        archive = Path(self.root) / "bad.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("TokenDeck.app/../../unexpected", "fixture")
        with mock.patch.object(desktop_update.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                desktop_update._stage_bundle(archive, Path(self.root), "9.1.0")
        run.assert_not_called()

    def test_portable_zip_stage_and_reject_escaping_paths(self):
        archive = Path(self.root) / "portable.zip"
        stage = Path(self.root) / "stage"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("TokenDeck/TokenDeck.exe", "fixture")
            zipped.writestr("TokenDeck/_internal/runtime", "fixture")
        self.assertEqual(desktop_update._stage_portable(archive, stage), stage / "TokenDeck")
        with zipfile.ZipFile(archive, "a") as zipped:
            zipped.writestr("TokenDeck/../../unexpected", "fixture")
        with self.assertRaises(ValueError):
            desktop_update._stage_portable(archive, stage)

    @unittest.skipUnless(os.name == "nt", "native Windows PowerShell")
    def test_windows_portable_helper_updates_runtime_and_preserves_other_files(self):
        root = Path(self.root)
        target = root / "TokenDeck"
        incoming = target / ".update" / "TokenDeck"
        for app, label in ((target, "old"), (incoming, "new")):
            (app / "_internal").mkdir(parents=True)
            (app / "TokenDeck.exe").write_text(label)
            (app / "_internal" / "runtime").write_text(label)
        (target / "user-file.txt").write_text("preserve")
        result = root / "result.json"
        result.write_text("{}")
        args = {"mode": "windows-portable", "target": str(target), "asset": str(incoming),
                "result": str(result), "ready": str(root / "ready"), "version": "9.1.0",
                "pid": 2147483647, "browser_mode": False}
        data = base64.b64encode(json.dumps(args, ensure_ascii=False).encode()).decode()
        script = f"$update = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{data}')) | ConvertFrom-Json\n"
        script += (desktop_update._HELPERS / "install-windows.ps1").read_text(encoding="utf-8").replace(
            "Start-Process @launch", "return"
        )
        executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        encoded = base64.b64encode(script.encode("utf-16-le")).decode()
        subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                       check=True, timeout=30)
        self.assertEqual((target / "TokenDeck.exe").read_text(), "new")
        self.assertEqual((target / "_internal" / "runtime").read_text(), "new")
        self.assertEqual((target / "user-file.txt").read_text(), "preserve")
        self.assertEqual(json.loads(result.read_text())["status"], "installed")
        self.assertFalse(incoming.parent.exists())

    @unittest.skipUnless(sys.platform == "darwin", "macOS desktop helper")
    def test_macos_helper_moves_bundle_and_records_result(self):
        # Exercise the bundle swap independently of the runner’s GUI session.
        target = self.desktop.target
        stage = Path(self.root) / "stage"
        incoming = stage / "TokenDeck.app"
        for app, version in ((target, "1.0.0"), (incoming, "9.1.0")):
            exe = app / "Contents/MacOS/TokenDeck"
            exe.parent.mkdir(parents=True)
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(stat.S_IRWXU)
            with (app / "Contents/Info.plist").open("wb") as out:
                plistlib.dump({"CFBundleIdentifier": "local.tokendeck.fixture", "CFBundleExecutable": "TokenDeck",
                               "CFBundlePackageType": "APPL", "CFBundleShortVersionString": version}, out)
        result = Path(self.root) / "result.json"
        command = ["/bin/bash", str(desktop_update._HELPERS / "install-macos.sh"), "2147483647", "2147483647",
                   str(target), str(incoming), str(result), "9.1.0", str(Path(self.root) / "ready")]
        # Keep the CI fixture independent of GUI sessions by stub-testing only open.
        script = Path(command[1]).read_text().replace("/usr/bin/open", "/usr/bin/true")
        command[1:2] = ["-c", script, "tokendeck-test"]
        subprocess.run(command, check=True, timeout=10)
        self.assertIn('"status":"installed"', result.read_text())
        with (target / "Contents/Info.plist").open("rb") as stream:
            self.assertEqual(plistlib.load(stream)["CFBundleShortVersionString"], "9.1.0")
        self.assertFalse(stage.exists())

        incoming.mkdir(parents=True)
        (incoming / "fixture.txt").write_text("new")
        command[2] = script.replace("/usr/bin/true", "/usr/bin/false")
        failed = subprocess.run(command, capture_output=True, timeout=10)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(json.loads(result.read_text())["status"], "error")
        self.assertTrue((target / "Contents/Info.plist").is_file())
        self.assertFalse((target / "fixture.txt").exists())
        self.assertFalse(stage.exists())

    def test_windows_installer_allows_silent_scope_overrides(self):
        root = Path(__file__).resolve().parent.parent
        script = (root / "app" / "windows_installer.iss").read_text(encoding="utf-8")
        self.assertIn("PrivilegesRequiredOverridesAllowed=dialog commandline", script)
        helper = (root / "wooldash" / "update_helpers" / "install-windows.ps1").read_text(encoding="utf-8")
        self.assertIn("Move-WithRetry", helper)
        launcher = (root / "app" / "windows_app.py").read_text(encoding="utf-8")
        self.assertIn("force_exit_soon", launcher)

    def test_windows_desktop_detects_machine_and_user_install_scope(self):
        target = Path(self.root) / "TokenDeck"
        target.mkdir()
        (target / "unins000.exe").write_text("fixture", encoding="utf-8")

        class _Key:
            def __init__(self, location):
                self.location = location

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Winreg:
            HKEY_LOCAL_MACHINE = "HKLM"
            HKEY_CURRENT_USER = "HKCU"
            KEY_READ = 1
            KEY_WOW64_64KEY = 2
            KEY_WOW64_32KEY = 4

            def __init__(self, locations):
                self.locations = locations

            def OpenKey(self, root, name, reserved, access):
                if root in self.locations:
                    return _Key(self.locations[root])
                raise OSError("missing")

            def QueryValueEx(self, key, value):
                return key.location, 1

        quit_app = mock.Mock()
        for root_key, all_users in (("HKLM", True), ("HKCU", False)):
            with self.subTest(all_users=all_users), \
                    mock.patch.dict(sys.modules, {"winreg": _Winreg({root_key: str(target)})}):
                desktop = desktop_update.windows_desktop(target / "TokenDeck.exe", quit_app)
            self.assertEqual(desktop.kind, "windows-setup")
            self.assertEqual(desktop.all_users, all_users)
        with mock.patch.dict(sys.modules, {"winreg": _Winreg({})}):
            desktop = desktop_update.windows_desktop(target / "TokenDeck.exe", quit_app)
        self.assertEqual(desktop.kind, "windows-setup")
        self.assertFalse(desktop.all_users)
        (target / "unins000.exe").unlink()
        desktop = desktop_update.windows_desktop(target / "TokenDeck.exe", quit_app)
        self.assertEqual(desktop.kind, "windows-portable")

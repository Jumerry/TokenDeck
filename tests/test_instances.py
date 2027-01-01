"""WorkBuddy 系列多实例管理测试。"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from wooldash import instances


class WorkbuddyInstanceTests(_support.IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.wb_default = os.path.join(self.root, "wb-default")
        os.makedirs(os.path.join(self.wb_default, "app"), exist_ok=True)
        with open(os.path.join(self.wb_default, "workbuddy.db"), "w", encoding="utf-8") as fh:
            fh.write("db")
        self._p1 = mock.patch.object(
            instances, "_default_config_dir",
            side_effect=lambda platform="workbuddy": self.wb_default)
        self._p2 = mock.patch.object(
            instances, "_default_user_data_dir",
            side_effect=lambda platform="workbuddy": os.path.join(self.wb_default, "app"))
        self._p3 = mock.patch.object(instances, "_home", return_value=self.root)
        self._p1.start()
        self._p2.start()
        self._p3.start()
        self.addCleanup(self._p1.stop)
        self.addCleanup(self._p2.stop)
        self.addCleanup(self._p3.stop)

    def test_resolve_runtime_dirs(self) -> None:
        wb_base = os.path.join(self.root, "rt-wb")
        wb_app = os.path.join(wb_base, "app")
        cfg, app = instances.resolve_runtime_dirs(wb_app, "workbuddy")
        self.assertEqual(cfg, wb_base)
        self.assertEqual(app, wb_app)
        cfg, app = instances.resolve_runtime_dirs(wb_base, "workbuddy")
        self.assertEqual(cfg, wb_base)
        self.assertEqual(app, wb_app)
        cb_base = os.path.join(self.root, "rt-cb")
        cfg, app = instances.resolve_runtime_dirs(cb_base, "codebuddy_cn")
        self.assertEqual((cfg, app), (cb_base, cb_base))

    def test_list_instances_default(self) -> None:
        res = instances.list_instances()
        self.assertTrue(res["ok"])
        self.assertEqual(res["platform"], "workbuddy")
        self.assertEqual(len(res["instances"]), 1)
        first = res["instances"][0]
        self.assertTrue(first["isDefault"])
        self.assertEqual(first["id"], instances.DEFAULT_INSTANCE_ID)
        self.assertEqual(first["userDataDir"], os.path.join(self.wb_default, "app"))

    def test_create_copy_and_unique(self) -> None:
        target = os.path.join(self.root, "inst-a")
        res = instances.create_instance({"name": "A", "userDataDir": target, "initMode": "copy"})
        self.assertTrue(res["ok"])
        self.assertTrue(os.path.isfile(os.path.join(target, "workbuddy.db")))
        self.assertTrue(os.path.isdir(os.path.join(target, "app")))
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "A", "userDataDir": os.path.join(self.root, "inst-b"),
                                       "initMode": "empty"})
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "B", "userDataDir": target, "initMode": "empty"})
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "C", "userDataDir": target, "initMode": "copy"})

    def test_create_empty_and_existing(self) -> None:
        empty = os.path.join(self.root, "inst-empty")
        res = instances.create_instance({"name": "空", "userDataDir": empty, "initMode": "empty"})
        self.assertTrue(res["ok"])
        self.assertTrue(os.path.isdir(empty))
        existing = os.path.join(self.root, "inst-existing")
        os.makedirs(existing, exist_ok=True)
        res2 = instances.create_instance({"name": "已有", "userDataDir": existing,
                                          "initMode": "existingDir"})
        self.assertTrue(res2["ok"])
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "不存在", "userDataDir": os.path.join(self.root, "nope"),
                                       "initMode": "existingDir"})

    def test_update_bind_and_delete(self) -> None:
        target = os.path.join(self.root, "inst-u")
        created = instances.create_instance({"name": "U", "userDataDir": target, "initMode": "empty"})
        iid = created["instance"]["id"]
        upd = instances.update_instance({"id": iid, "bindAccountId": "acc-1", "extraArgs": "--foo"})
        self.assertEqual(upd["instance"]["bindAccountId"], "acc-1")
        self.assertEqual(upd["instance"]["extraArgs"], "--foo")
        instances.update_instance({"id": instances.DEFAULT_INSTANCE_ID, "followLocalAccount": False,
                                   "bindAccountId": "acc-2"})
        self.assertEqual(instances.list_instances()["defaultSettings"]["bindAccountId"], "acc-2")
        with self.assertRaises(ValueError):
            instances.delete_instance({"id": instances.DEFAULT_INSTANCE_ID})
        instances.delete_instance({"id": iid, "removeFiles": True})
        self.assertFalse(os.path.exists(target))
        self.assertEqual(len(instances.list_instances()["instances"]), 1)

    def test_start_instance_launches_and_records_pid(self) -> None:
        target = os.path.join(self.root, "inst-s")
        created = instances.create_instance({"name": "S", "userDataDir": target, "initMode": "empty"})
        iid = created["instance"]["id"]
        called = {}
        def _launch(*a, **k):
            called["launch"] = a
            return 8888

        def _bind(*a, **k):
            called["bind"] = a
            return True, False, ""

        with mock.patch.object(instances.apps, "detect_app", return_value="/Applications/WorkBuddy.app"), \
                mock.patch.object(instances, "_launch_process", side_effect=_launch), \
                mock.patch.object(instances, "_bind_instance_account", side_effect=_bind):
            res = instances.start_instance({"id": iid, "accountId": "acc-9"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["pid"], 8888)
        self.assertEqual(called["bind"][0], "workbuddy")
        self.assertEqual(called["bind"][2], target)
        self.assertEqual(called["launch"][2], os.path.join(target, "app"))
        stored = {x["id"]: x for x in instances._load()["instances"]}
        self.assertEqual(stored[iid]["lastPid"], 8888)

    def test_codebuddy_platform_store(self) -> None:
        cb_root = os.path.join(self.root, "cb-default")
        os.makedirs(cb_root, exist_ok=True)
        with mock.patch.object(instances, "_default_config_dir",
                               side_effect=lambda platform="workbuddy": cb_root), \
                mock.patch.object(instances, "_default_user_data_dir",
                                  side_effect=lambda platform="workbuddy": cb_root):
            res = instances.list_instances("codebuddy_cn")
            self.assertEqual(res["platform"], "codebuddy_cn")
            target = os.path.join(self.root, "cb-inst")
            created = instances.create_instance({"name": "CB", "userDataDir": target,
                                                 "initMode": "empty"}, "codebuddy_cn")
            self.assertTrue(created["ok"])
            self.assertTrue(os.path.isdir(target))
            self.assertTrue(os.path.isfile(instances._instances_path("codebuddy_cn")))
        with self.assertRaises(ValueError):
            instances.list_instances("unknown_platform")

    def test_create_existing_mode_matches_frontend_value(self) -> None:
        existing = os.path.join(self.root, "inst-existing-ui")
        os.makedirs(existing, exist_ok=True)
        with open(os.path.join(existing, "workbuddy.db"), "w", encoding="utf-8") as fh:
            fh.write("db")
        res = instances.create_instance({"name": "前端已有", "userDataDir": existing,
                                         "initMode": "existing"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["instance"]["initMode"], "existing")
        self.assertTrue(os.path.isfile(os.path.join(existing, "workbuddy.db")))
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "不存在", "userDataDir": os.path.join(self.root, "nope"),
                                       "initMode": "existing"})

    def test_windows_pid_alive_uses_tasklist_not_kill(self) -> None:
        from wooldash import proc_utils
        proc = mock.Mock(stdout="python.exe  4321 Console  1  10,000 K\n", returncode=0)
        with mock.patch.object(proc_utils.os, "name", "nt"), \
                mock.patch.object(proc_utils.subprocess, "run", return_value=proc) as run, \
                mock.patch.object(proc_utils.os, "kill",
                                  side_effect=AssertionError("Windows 上不能调用 os.kill")):
            self.assertTrue(proc_utils.pid_alive(4321))
            self.assertEqual(run.call_args[0][0][0], "tasklist")
            self.assertFalse(proc_utils.pid_alive(9999))
        self.assertFalse(proc_utils.pid_alive(0))
        self.assertFalse(proc_utils.pid_alive("bad"))

    def test_windows_pid_start_token_uses_creation_time(self) -> None:
        from wooldash import proc_utils
        with mock.patch.object(proc_utils.os, "name", "nt"), \
                mock.patch.object(proc_utils, "_windows_pid_start", return_value="12345") as start:
            self.assertEqual(proc_utils.pid_start_token(4321), "12345")
            start.assert_called_once_with(4321)
        self.assertEqual(proc_utils.pid_start_token(0), "")
        self.assertEqual(proc_utils.pid_start_token("bad"), "")

    def test_windows_file_lock_uses_msvcrt(self) -> None:
        import sys
        import types
        calls: list[tuple[int, int]] = []
        fake = types.ModuleType("msvcrt")
        fake.LK_NBLCK = 2
        fake.LK_UNLCK = 0
        fake.locking = lambda fd, mode, nbytes: calls.append((mode, nbytes))
        with mock.patch.dict(sys.modules, {"msvcrt": fake}), \
                mock.patch.object(instances.os, "name", "nt"), \
                mock.patch.object(instances, "_LOCK_TIMEOUT", 0.05):
            with instances._file_lock("workbuddy"):
                self.assertEqual(calls[-1], (fake.LK_NBLCK, 1))
            self.assertEqual(calls[-1], (fake.LK_UNLCK, 1))

            def busy(fd, mode, nbytes):
                if mode == fake.LK_NBLCK:
                    raise OSError("busy")

            fake.locking = busy
            with self.assertRaises(ValueError):
                with instances._file_lock("workbuddy"):
                    pass

    def test_stop_failure_keeps_stored_pid(self) -> None:
        target = os.path.join(self.root, "inst-stop-fail")
        created = instances.create_instance({"name": "SF", "userDataDir": target, "initMode": "empty"})
        iid = created["instance"]["id"]
        data = instances._load()
        next(x for x in data["instances"] if x["id"] == iid)["lastPid"] = 4242
        instances._save(data)
        with mock.patch.object(instances, "_pid_alive", return_value=True), \
                mock.patch.object(instances, "_stop_pid", return_value=False):
            with self.assertRaises(ValueError):
                instances.stop_instance({"id": iid})
        stored = next(x for x in instances._load()["instances"] if x["id"] == iid)
        self.assertEqual(stored["lastPid"], 4242)

    def test_start_failure_restores_previous_instance(self) -> None:
        target = os.path.join(self.root, "inst-start-fail")
        created = instances.create_instance({"name": "SF2", "userDataDir": target, "initMode": "empty"})
        iid = created["instance"]["id"]
        data = instances._load()
        next(x for x in data["instances"] if x["id"] == iid)["lastPid"] = 1111
        instances._save(data)
        launches: list[tuple] = []

        def _launch(*args, **kwargs):
            launches.append(args)
            if len(launches) == 1:
                raise OSError("boom")
            return 2222

        with mock.patch.object(instances, "_pid_alive", return_value=True), \
                mock.patch.object(instances, "_stop_pid", return_value=True), \
                mock.patch.object(instances.apps, "detect_app", return_value="/Applications/WorkBuddy.app"), \
                mock.patch.object(instances, "_bind_instance_account", return_value=(True, True, "")), \
                mock.patch.object(instances, "_launch_process", side_effect=_launch):
            with self.assertRaises(ValueError) as ctx:
                instances.start_instance({"id": iid, "accountId": "acc-1"})
        self.assertIn("重新拉起", str(ctx.exception))
        self.assertEqual(len(launches), 2)
        stored = next(x for x in instances._load()["instances"] if x["id"] == iid)
        self.assertEqual(stored["lastPid"], 2222)

    def test_delete_existing_dir_keeps_files_unless_forced(self) -> None:
        existing = os.path.join(self.root, "inst-keep")
        os.makedirs(existing, exist_ok=True)
        marker = os.path.join(existing, "keep.txt")
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("data")
        created = instances.create_instance({"name": "K", "userDataDir": existing, "initMode": "existing"})
        instances.delete_instance({"id": created["instance"]["id"], "removeFiles": True})
        self.assertTrue(os.path.isfile(marker))
        rest = instances.list_instances()["instances"]
        self.assertEqual(len(rest), 1)
        self.assertTrue(rest[0]["isDefault"])
        created2 = instances.create_instance({"name": "K2", "userDataDir": existing,
                                              "initMode": "existing"})
        instances.delete_instance({"id": created2["instance"]["id"],
                                   "removeFiles": True, "forceRemoveFiles": True})
        self.assertFalse(os.path.exists(existing))

    def test_create_rejects_default_instance_directory(self) -> None:
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "Def", "userDataDir": self.wb_default,
                                       "initMode": "existing"})
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "DefApp",
                                       "userDataDir": os.path.join(self.wb_default, "app"),
                                       "initMode": "existing"})

    def test_delete_refuses_symlinked_ancestor_outside_home(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as outside:
            victim = os.path.join(outside, "victim")
            os.makedirs(victim)
            link = os.path.join(self.root, "link-parent")
            try:
                os.symlink(outside, link)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"当前环境不允许创建符号链接：{exc}")
            created = instances.create_instance({"name": "L",
                                                 "userDataDir": os.path.join(link, "victim"),
                                                 "initMode": "existing"})
            with self.assertRaises(ValueError):
                instances.delete_instance({"id": created["instance"]["id"],
                                           "removeFiles": True,
                                           "forceRemoveFiles": True})
            self.assertTrue(os.path.isdir(victim))

    def test_safe_remove_refuses_ancestor_of_default_dir(self) -> None:
        container = os.path.join(self.root, "container")
        default_cfg = os.path.join(container, "default-cfg")
        os.makedirs(default_cfg, exist_ok=True)
        with mock.patch.object(instances, "_default_config_dir", return_value=default_cfg), \
                mock.patch.object(instances, "_default_user_data_dir",
                                  return_value=os.path.join(default_cfg, "app")):
            with self.assertRaises(ValueError):
                instances._safe_remove_dir(container)
        self.assertTrue(os.path.isdir(container))

    def test_rejects_dotdot_name_and_symlink_duplicate_dir(self) -> None:
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "..", "userDataDir": os.path.join(self.root, "x"),
                                       "initMode": "empty"})
        base = os.path.join(self.root, "inst-src")
        os.makedirs(base, exist_ok=True)
        instances.create_instance({"name": "S1", "userDataDir": base, "initMode": "existing"})
        link = os.path.join(self.root, "inst-link")
        try:
            os.symlink(base, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"当前环境不允许创建符号链接：{exc}")
        with self.assertRaises(ValueError):
            instances.create_instance({"name": "S2", "userDataDir": link, "initMode": "existing"})

    def test_delete_refuses_dir_containing_other_instance(self) -> None:
        outer = os.path.join(self.root, "inst-outer")
        inner = os.path.join(outer, "inner")
        os.makedirs(inner, exist_ok=True)
        a = instances.create_instance({"name": "Outer", "userDataDir": outer, "initMode": "existing"})
        instances.create_instance({"name": "Inner", "userDataDir": inner, "initMode": "existing"})
        with self.assertRaises(ValueError):
            instances.delete_instance({"id": a["instance"]["id"], "removeFiles": True,
                                       "forceRemoveFiles": True})
        self.assertTrue(os.path.isdir(inner))

    def test_trae_instance_bind_injects_storage(self) -> None:
        from wooldash import accounts, store, trae, trae_switch
        conn = store.connect()
        try:
            acc = accounts.upsert_account(conn, {
                "platform": "trae_cn", "uid": "u-inst", "name": "T Inst",
                "email": "ti@example.com", "access_token": "at-inst", "refresh_token": "rt-inst",
                "device_id": "1" * 15, "machine_id": "c" * 64,
                "extra": {"api_host": "https://api.trae.cn"},
            })
        finally:
            conn.close()
        target = os.path.join(self.root, "trae-inst")
        os.makedirs(target, exist_ok=True)
        created = instances.create_instance(
            {"name": "TI", "userDataDir": target, "initMode": "empty",
             "bindAccountId": acc["id"]}, "trae_cn")
        self.assertEqual(created["instance"]["platform"], "trae_cn")
        ok, current, _warn = instances._bind_instance_account("trae_cn", acc["id"], target)
        self.assertTrue(ok)
        self.assertFalse(current)
        storage = os.path.join(target, "User", "globalStorage", "storage.json")
        self.assertTrue(os.path.isfile(storage))
        with open(storage, "r", encoding="utf-8") as fh:
            root = json.load(fh)
        auth = json.loads(trae._icube_decrypt_text(root["iCubeAuthInfo://icube.cloudide"]))
        self.assertEqual(auth.get("userId"), "u-inst")
        self.assertEqual(auth.get("token"), "at-inst")
        listed = instances.list_instances("trae_cn")
        self.assertTrue(any(x.get("id") == created["instance"]["id"] for x in listed["instances"]))
        # 默认实例绑定
        instances.bind_default_account("trae_cn", acc["id"])
        ds = instances.list_instances("trae_cn")["defaultSettings"]
        self.assertEqual(ds.get("bindAccountId"), acc["id"])
        self.assertFalse(ds.get("followLocalAccount"))
        del trae_switch

    def test_default_follow_local_strict_bool(self) -> None:
        instances.update_instance({"id": instances.DEFAULT_INSTANCE_ID, "followLocalAccount": "false"})
        self.assertFalse(instances.list_instances()["defaultSettings"]["followLocalAccount"])

    def test_pid_reuse_detected_via_start_token(self) -> None:
        target = os.path.join(self.root, "inst-reuse")
        created = instances.create_instance({"name": "R", "userDataDir": target, "initMode": "empty"})
        iid = created["instance"]["id"]
        data = instances._load()
        item = next(x for x in data["instances"] if x["id"] == iid)
        item["lastPid"] = 7777
        item["lastPidStart"] = "start-A"
        instances._save(data)
        with mock.patch.object(instances, "_pid_alive", return_value=True), \
                mock.patch.object(instances.proc_utils, "pid_start_token", return_value="start-B"):
            view = next(x for x in instances.list_instances()["instances"] if x["id"] == iid)
        self.assertFalse(view["running"])
        self.assertIsNone(view["lastPid"])
        with mock.patch.object(instances, "_pid_alive", return_value=True), \
                mock.patch.object(instances.proc_utils, "pid_start_token", return_value="start-A"):
            self.assertTrue(instances._view(item)["running"])

    @unittest.skipIf(os.name == "nt", "flock 语义仅在 POSIX 上验证")
    def test_cross_process_lock_blocks_second_writer(self) -> None:
        import fcntl
        instances.list_instances()
        lock_path = f"{instances._instances_path()}.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with mock.patch.object(instances, "_LOCK_TIMEOUT", 0.2):
                with self.assertRaises(ValueError):
                    instances.create_instance({"name": "L", "userDataDir": os.path.join(self.root, "inst-lock"),
                                               "initMode": "empty"})
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        res = instances.create_instance({"name": "L", "userDataDir": os.path.join(self.root, "inst-lock"),
                                         "initMode": "empty"})
        self.assertTrue(res["ok"])

    def test_concurrent_updates_preserve_both_changes(self) -> None:
        import threading
        target = os.path.join(self.root, "inst-conc")
        created = instances.create_instance({"name": "C", "userDataDir": target, "initMode": "empty"})
        iid = created["instance"]["id"]
        errors: list[Exception] = []

        def _worker(payload: dict) -> None:
            try:
                instances.update_instance({"id": iid, **payload})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=({"extraArgs": "--a"},)),
                   threading.Thread(target=_worker, args=({"bindAccountId": "acc-2"},))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        item = next(x for x in instances._load()["instances"] if x["id"] == iid)
        self.assertEqual(item["extraArgs"], "--a")
        self.assertEqual(item["bindAccountId"], "acc-2")


if __name__ == "__main__":
    unittest.main()

"""Exercise kernel reboot decisions without reaching the system manager."""

from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import kernel_reboot as reboot


class KernelRebootTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.run = self.enterContext(patch.object(reboot, "run", return_value=""))

    def test_marker_must_match_booted_deployed_and_grub(self):
        target, booted = self.root / "new", self.root / "boot"
        for directory in (target, booted):
            directory.mkdir()
            for name in ("init", "initrd", "kernel"):
                (directory / name).touch()
        profile = self.root / "profile"
        profile.symlink_to(target)
        grub = self.root / "grub.cfg"
        grub.write_text(f"set default=0\nlinux ($drive2){target}/kernel init={target}/init\n"
                        f"initrd ($drive2){target}/initrd\n")
        marker = self.root / "reboot-required"
        check = lambda: reboot.check_target(self.root, target, booted, profile, grub)
        marker.write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "stale"):
            check()
        reboot.updater["mark_reboot_required"](self.root, target, lambda _: None, booted=booted)
        self.assertTrue(check())
        self.run.return_value = "next_entry=rescue"
        with self.assertRaisesRegex(RuntimeError, "GRUB"):
            check()
        self.run.return_value = ""
        grub.write_text(grub.read_text().replace("default=0", "default=1"))
        with self.assertRaisesRegex(RuntimeError, "GRUB"):
            check()
        profile.unlink()
        profile.symlink_to(booted)
        with self.assertRaisesRegex(RuntimeError, "differ"):
            check()
        self.assertFalse(reboot.check_target(self.root, booted, booted, profile, grub))
        self.assertFalse(marker.exists())

    def test_active_ssh_or_unknown_status_prevents_restart(self):
        self.run.return_value = "connected"
        with self.assertRaisesRegex(RuntimeError, "remote"):
            reboot.check_idle()
        self.run.side_effect = ["", "[]", '{"open_files":{}}',
                                '[{"unit":"nixos-kernel-reboot.service"},{"unit":"backup.service"}]']
        with self.assertRaisesRegex(RuntimeError, "transition"):
            reboot.check_idle()

    def test_runner_busy_or_unknown_defers(self):
        (self.root / "github-token").write_text("fixture")
        runner = Mock()
        with patch.dict(reboot.os.environ, RUNNER_REPOSITORIES='["repo"]',
                        CREDENTIALS_DIRECTORY=str(self.root)), \
                patch.dict(reboot.fleet, runners=lambda: runner):
            for status in ({}, {"status":"online", "busy":True}, {"status":"online", "busy":False}):
                runner.registered.return_value = status
                runner.processes.return_value = [(1, "Runner.Listener"), (2, "Runner.Worker")]
                with self.assertRaises(RuntimeError):
                    reboot.check_runners()
            runner.processes.return_value = [(1, "Runner.Listener")]
            reboot.check_runners()

    def test_dispatch_stays_frozen_through_request_and_unwinds_on_failure(self):
        (self.root / "github-token").write_text("fixture")
        frozen = []
        runner = Mock()
        runner.registered.return_value = {"status": "online", "busy": False}
        runner.processes.return_value = [(1, "Runner.Listener")]

        @contextmanager
        def freeze(name):
            frozen.append(name)
            try:
                yield None if name == busy else 1
            finally:
                frozen.remove(name)

        runner.idle_listener = freeze
        def command(*args, **kwargs):
            if args[0] == "tailscale":
                return '{"BackendState":"Running","Self":{"Online":true}}'
            if "reboot" in args:
                self.assertEqual(frozen, ["one", "two"])
                raise RuntimeError("inhibited")

        self.run.side_effect = command
        with patch.dict(reboot.os.environ, RUNNER_REPOSITORIES='["one","two"]',
                        CREDENTIALS_DIRECTORY=str(self.root)), \
                patch.dict(reboot.fleet, runners=lambda: runner), \
                patch.object(reboot.time, "sleep"), \
                patch.object(reboot, "overnight", return_value=True), \
                patch.object(reboot, "check_target", return_value=True), \
                patch.object(reboot, "check_idle", return_value={}):
            for busy, reason in (("two", "dispatch busy"), (None, "inhibited")):
                with self.assertRaisesRegex(RuntimeError, reason):
                    reboot.attempt(True, self.root)
                self.assertEqual(frozen, [])

    def test_recheck_window_target_and_work_before_reboot(self):
        self.run.return_value = json.dumps({"BackendState": "Running", "Self": {"Online": True}})
        self.enterContext(patch.object(reboot.time, "sleep"))
        self.enterContext(patch.object(reboot, "check_runners"))
        for window, target, work, expected in (
                ([False], [], [], False),
                ([True, False], [True], [{}, {}], False),
                ([True, True], [True, False], [{}, {}], False),
                ([True], [True], [{}, RuntimeError("busy")], False),
                ([True], [True], [{}, {"web": 999999}], False),
                ([True, True], [True, True], [{}, {}], True)):
            self.run.reset_mock()
            with self.subTest(window=window, target=target, work=work), \
                    patch.object(reboot, "overnight", side_effect=window), \
                    patch.object(reboot, "check_target", side_effect=target), \
                    patch.object(reboot, "check_idle", side_effect=work):
                try:
                    reboot.attempt(True, self.root)
                except RuntimeError:
                    self.assertFalse(expected)
                issued = [c.args for c in self.run.call_args_list if "reboot" in c.args]
                self.assertEqual(issued, [("systemctl", "--check-inhibitors=yes", "reboot")] if expected else [])

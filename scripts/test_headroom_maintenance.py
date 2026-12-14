import subprocess
import unittest
from unittest.mock import Mock, call, patch

import headroom_maintenance as maintenance


class HeadroomTests(unittest.TestCase):
    @patch.dict(maintenance.os.environ, HEADROOM_PYTHON="python")
    @patch.object(maintenance.os, "geteuid", return_value=1000)
    @patch.object(maintenance.pwd, "getpwnam")
    @patch.object(maintenance.subprocess, "run")
    def test_unknown_idle_state_defers_but_failed_restore_is_an_error(self, run, user, uid):
        user.return_value = Mock(pw_uid=1000, pw_dir="/home/amahi")
        run.return_value = Mock(returncode=1)
        with self.assertRaisesRegex(maintenance.Busy, "Cannot verify"):
            with maintenance.pause():
                self.fail("deployment proceeded")
        run.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, "resume failed"):
            maintenance.owner_action("resume")
        run.side_effect = subprocess.TimeoutExpired("probe", 130)
        with self.assertRaisesRegex(maintenance.Busy, "timed out"):
            maintenance.owner_action("probe")

    def test_both_listeners_and_no_live_clients_required(self):
        v4 = "0: 00000000:2253 00000000:0000 0A\n"
        v6 = "1: 00000000000000000000000000000000:2254 00000000:0000 0A\n"
        self.assertFalse(maintenance.connected(v4 + v6))
        self.assertTrue(maintenance.connected(v4))
        self.assertTrue(maintenance.connected(""))
        self.assertTrue(maintenance.connected(v4 + v6 + v4.replace("0A", "01")))
        self.assertTrue(maintenance.connected(v4 + v6 + v6.replace("0A", "03")))
        self.assertFalse(maintenance.connected(v4 + v6 + v4.replace("0A", "06")))

    def test_inactive_service_stays_off(self):
        with patch.object(maintenance, "owner_action", return_value=None) as action:
            with maintenance.pause():
                pass
        action.assert_called_once_with("probe")

    def test_restore_follows_failure_and_preserves_route_baseline(self):
        baseline = [{"requested": True}, {"requested": False}]
        with patch.object(maintenance, "owner_action", return_value=baseline) as action:
            with self.assertRaisesRegex(RuntimeError, "deployment failed"):
                with maintenance.pause():
                    raise RuntimeError("deployment failed")
        self.assertEqual(action.call_args_list, [call("probe"), call("stop"), call("resume", baseline)])

    def test_failed_stop_still_attempts_recovery(self):
        with patch.object(maintenance, "owner_action", side_effect=[[], RuntimeError("stop"), None]) as action:
            with self.assertRaisesRegex(RuntimeError, "stop"):
                with maintenance.pause():
                    self.fail("deployment proceeded")
        action.assert_called_with("resume", [])

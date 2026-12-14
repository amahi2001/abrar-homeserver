import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("expiry", Path(__file__).with_name("tailscale-expiry-alert.py"))
expiry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(expiry)


class ExpiryTest(unittest.TestCase):
    def test_warning_boundaries_and_nonexpiring_devices(self):
        now = datetime.now(timezone.utc)
        status = {"BackendState": "Running", "Self": {}}
        self.assertIsNone(expiry.expiry_warning(status, now))
        for days, expected in ((31, None), (30, 30), (8, 30), (7, 7), (1, 1), (0, 0)):
            with self.subTest(days=days):
                stamp = (now + timedelta(days=days)).isoformat()
                status["Self"]["KeyExpiry"] = stamp
                warning = expiry.expiry_warning(status, now)
                if expected is None:
                    self.assertIsNone(warning)
                else:
                    self.assertEqual(warning[0], f"{stamp}:{expected}" if expected else "authorization-required")

    @patch.object(expiry.sys, "argv", ["alert", "tailscale"])
    @patch.object(expiry.subprocess, "run")
    @patch.object(expiry, "send")
    def test_retry_deduplication_and_reauthorization(self, send, run):
        run.return_value.stdout = json.dumps({"BackendState": "NeedsLogin"})
        with tempfile.TemporaryDirectory() as directory, patch.dict(expiry.os.environ, STATE_DIRECTORY=directory):
            send.side_effect = [OSError("offline"), None, None]
            with self.assertRaises(OSError):
                expiry.main()
            expiry.main()
            expiry.main()
            self.assertEqual(send.call_count, 2)
            run.return_value.stdout = json.dumps({"BackendState": "Running", "Self": {}})
            expiry.main()
            run.return_value.stdout = json.dumps({"BackendState": "NeedsMachineAuth"})
            expiry.main()
            self.assertEqual(send.call_count, 3)

    @patch.object(expiry, "urlopen")
    def test_rejects_nonprivate_destination(self, request):
        with patch.dict(expiry.os.environ, TELEGRAM_BOT_TOKEN="1:test", TELEGRAM_HOME_CHANNEL="-123"):
            with self.assertRaises(ValueError):
                expiry.send("private")
        request.assert_not_called()

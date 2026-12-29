import importlib.util
from pathlib import Path
import unittest
from unittest.mock import call, patch


spec = importlib.util.spec_from_file_location(
    "media_queue", Path(__file__).resolve().parents[1] / "scripts/media_queue.py")
queue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(queue)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.task = {"taskName": "ApplicationIndexerSync", "interval": 360,
                     "nextExecution": "2026-12-01T00:00:00Z"}
        self.addCleanup(patch.stopall)
        patch.object(queue.time, "time", return_value=1796083190).start()
        patch.object(queue.time, "sleep").start()
        patch.object(queue, "prowlarr_key", return_value="test").start()
        self.get = patch.object(queue, "api_get", return_value=[self.task]).start()
        self.post = patch.object(queue, "api_request", return_value={"status": "completed"}).start()
        self.run = patch.object(queue, "command", return_value="inactive").start()

    def test_recent_sync_leaves_managers_asleep(self):
        self.task["nextExecution"] = "2026-12-01T05:55:00Z"
        queue.sync_indexers()
        self.run.assert_not_called()
        self.post.assert_not_called()

    def test_waits_for_completion_and_leaves_existing_manager_running(self):
        self.run.side_effect = ["active", "inactive", "", ""]
        self.get.side_effect = [[self.task], {"status": "completed"}]
        self.post.return_value = {"status": "started", "id": 7}
        queue.sync_indexers()
        self.get.assert_called_with("/command/7")
        self.assertEqual([c for c in self.run.call_args_list if c.args[0][0] == "media-library"],
                         [call(["media-library", "start", "radarr"]),
                          call(["media-library", "stop", "radarr"])])

    def test_failed_sync_stops_both_managers(self):
        self.post.return_value = {"status": "failed"}
        with self.assertRaises(queue.QueueError):
            queue.sync_indexers()
        self.run.assert_has_calls([call(["media-library", "stop", "radarr"]),
                                   call(["media-library", "stop", "sonarr"])])

"""Only temporary file trees, a temporary Sonarr catalog and fake RPCs."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_cleanup import cleanup as c


class SeriesTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.manual = root / "library/manual"
        self.tv = root / "library/tv"
        self.series = self.tv / "The Middle"
        self.manual.mkdir(parents=True)
        self.series.mkdir(parents=True)
        self.record = dict(id=3, title="The Middle", year=2009, tvdbId=95021, path=str(self.series))
        self.db = root / "sonarr.db"
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE Series (Id, Title, Year, TvdbId, Path)")
            db.execute("INSERT INTO Series VALUES (?,?,?,?,?)", tuple(self.record.values()))
            db.commit()
        self.jobs = []
        self.manifests = {}
        self.first, self.link = self.job(5, "The Middle (2009) Season 2 S02", "S02E01.mkv")
        self.second, self.episode = self.job(9, "The.Middle.S03E04.mkv")
        self.neighbor, _ = self.job(22, "Malcolm in the Middle (2000) Season 1", "other.mkv", other=True)
        self.job(23, "Malcolm.In.The.Middle.Lifes.Still.Unfair.S01E01.mkv", other=True)
        self.sub = self.link.with_suffix(".en.sdh.srt")
        self.sub.write_text("subtitle")
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.multiple(
            c, MEDIA_ROOT=root, MANUAL_ROOT=self.manual, INCOMPLETE_ROOT=root / "incomplete",
            LIBRARY_ROOTS={"tv": self.tv, "movie": root / "library/movies"},
            PLAN_FILE=root / "plan.json", EVENT_DIR=root / "events",
            TRASH_ROOT=root / "trash", MANAGERS={"tv": dict(c.MANAGERS["tv"], config=root / "config.xml")},
            transmission_torrents=lambda: self.jobs,
        ))
        self.run = stack.enter_context(patch.object(c.subprocess, "run"))
        self.run.return_value.returncode = 3
        stack.enter_context(patch.object(c, "urlopen", side_effect=AssertionError("live HTTP")))
        self.command = stack.enter_context(patch.object(c, "command", side_effect=self.rpc))
        self.api = stack.enter_context(patch.object(c, "manager_api", side_effect=self.manager))
        self.actions = []
        self.after_stop = self.after_start = self.after_remove = lambda: None
        self.rescan = "completed"

    def job(self, number, name, child=None, other=False):
        source = self.manual / name
        if child:
            source.mkdir()
            source = source / child
        source.write_bytes(b"test")
        dest = (self.tv / "Malcolm" if other else self.series) / f"Season {number}" / source.name
        dest.parent.mkdir(parents=True)
        os.link(source, dest)
        key = f"{number:040x}"
        self.jobs.append(dict(id=number, name=name, hash_string=key, added_date=1,
                              download_dir="/downloads/library/manual", percent_done=1,
                              size_when_done=4, total_size=4, left_until_done=0, error=0, status=6))
        self.manifests[key] = dict(name=name, files=[dict(name=str(source.relative_to(self.manual)),
                                                        bytes_completed=4, length=4)])
        return source, dest

    def rpc(self, args):
        if args[0] == "media-library":
            self.assertEqual(args[2], "sonarr")
            if args[1] == "start":
                self.after_start()
            return ""
        self.assertEqual(args[:len(c.TRANSMISSION)], c.TRANSMISSION)
        key, action = args[-2:]
        if action == "--files":
            return json.dumps({"result": {"torrents": [self.manifests[key]]}})
        job = next(j for j in self.jobs if j["hash_string"] == key)
        self.actions.append((job["id"], action))
        if action == "--stop":
            job["status"] = 0
            self.after_stop()
        elif action == "--remove":
            self.jobs.remove(job)
            self.after_remove()
        else:
            self.fail(action)

    def manager(self, kind, path, *args, **kwargs):
        self.assertEqual(kind, "tv")
        if path == "/series":
            return [self.record]
        if path == "/episodefile":
            self.assertEqual(kwargs, {"query": {"seriesId": 3}})
            return []
        if path == "/command":
            self.assertEqual(args, ("POST", {"name": "RescanSeries", "seriesId": 3}))
            return {"id": 7}
        self.assertEqual(path, "/command/7")
        return {"status": self.rescan}

    def plan(self):
        c.create_series_plan("The Middle", 2009)
        self.saved = c.PLAN_FILE.read_bytes()
        self.token = json.loads(self.saved)["token"]
        self.journal = c.journal_path(self.token)

    def blocked(self):
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)
        self.assertFalse(self.actions)
        self.assertTrue(self.first.exists())
        self.assertTrue(self.neighbor.exists())

    def events(self):
        return [json.loads(line) for line in self.journal.read_text().splitlines()]

    def test_specific_preview_only_and_no_live_manager_start(self):
        self.plan()
        report = self.output.getvalue()
        for path in [self.first, self.second, self.link, self.episode, self.sub]:
            self.assertIn(str(path), report)
            self.assertTrue(path.exists())
        for job in self.jobs[:2]:
            self.assertIn(job["hash_string"], report)
        self.assertNotIn("Malcolm", report)
        self.assertIn("not atomic", report)
        self.assertFalse(self.actions)
        self.api.assert_not_called()
        self.run.assert_not_called()
        self.assertEqual(c.PLAN_FILE.stat().st_mode & 0o777, 0o600)

    def test_cli_needs_confirmation_and_exact_title_year(self):
        with patch.object(sys, "argv", ["media-cleanup", "apply", "token"]), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                c.parse_args()
        for title, year in [("Middle", 2009), ("The Middle", 2008)]:
            with self.assertRaises(c.CleanupError):
                c.create_series_plan(title, year)
        self.assertFalse(c.PLAN_FILE.exists())

    def test_duplicate_id_or_hash(self):
        for field in ("id", "hash_string"):
            with self.subTest(field=field), patch.dict(self.jobs[1], {field: self.jobs[0][field]}):
                with self.assertRaises(c.CleanupError):
                    self.plan()

    def test_overlapping_active_job(self):
        self.plan()
        self.jobs[2].update(download_dir="/downloads/library/manual/" + self.first.parent.name,
                            name=self.first.name)
        self.blocked()

    def test_unexpected_link_at_planning_or_apply(self):
        alias = self.manual / "extra"
        os.link(self.first, alias)
        with self.assertRaises(c.CleanupError):
            self.plan()
        alias.unlink()
        self.plan()
        os.link(self.second, alias)
        self.blocked()

    def test_cross_series_links_and_mixed_payload_rejected(self):
        self.episode.rename(self.tv / "Malcolm" / "unrelated")
        with self.assertRaises(c.CleanupError):
            self.plan()

    def test_unplanned_payload_rejected_even_at_preview(self):
        (self.first.parent / "private.txt").touch()
        with self.assertRaises(c.CleanupError):
            self.plan()

    def test_changed_manifest_or_incomplete(self):
        self.plan()
        self.manifests[self.jobs[1]["hash_string"]]["files"][0]["bytes_completed"] = 2
        self.blocked()

    def test_last_job_missing_changed_reused_incomplete_or_checking(self):
        self.plan()
        for delta in (dict(id=77), dict(hash_string="b"*40), dict(added_date=2),
                      dict(left_until_done=4), dict(percent_done=.9), dict(status=1),
                      dict(error=3), dict(download_dir="/downloads/incomplete")):
            with self.subTest(delta=delta), patch.dict(self.jobs[1], delta):
                self.blocked()
        self.jobs.pop(1)
        self.blocked()

    def test_new_episode_after_plan(self):
        self.plan()
        self.job(31, "The.Middle.2009.S03E05.mkv")
        self.blocked()

    def test_symlink_and_new_directory(self):
        self.plan()
        (self.first.parent / "new").mkdir()
        self.blocked()
        (self.first.parent / "new").rmdir()
        self.episode.unlink()
        self.episode.symlink_to(self.second)
        self.blocked()

    def test_special_file_and_read_only_path(self):
        self.plan()
        with patch.object(os, "statvfs") as fs:
            fs.return_value.f_flag = os.ST_RDONLY
            self.blocked()
        os.mkfifo(self.first.parent / "fifo")
        self.blocked()

    def test_concurrent_plans_and_wrong_or_expired_token(self):
        self.plan()
        for create in (lambda: c.create_plan("5", "delete"), self.plan, lambda: c.apply_plan("wrong")):
            with self.assertRaises(c.CleanupError):
                create()
            self.assertEqual(c.PLAN_FILE.read_bytes(), self.saved)
        with patch.object(c.time, "time", return_value=json.loads(self.saved)["createdAt"] + c.PLAN_LIFETIME):
            self.blocked()

    def test_start_failure(self):
        self.plan()
        def fail():
            raise c.CleanupError("startup failure")
        self.after_start = fail
        self.blocked()
        self.command.assert_any_call(["media-library", "stop", "sonarr"])

    def test_changed_ownership(self):
        self.plan()
        self.record["id"] = 44
        self.blocked()

    def test_last_job_changes_during_startup(self):
        self.plan()
        self.after_start = lambda: self.second.write_bytes(b"edit")
        self.blocked()

    def test_expiry_during_startup(self):
        self.plan()
        with patch.object(c.time, "time", return_value=json.loads(self.saved)["createdAt"]) as clock:
            def expire():
                clock.return_value += c.PLAN_LIFETIME + 1
            self.after_start = expire
            self.blocked()

    def test_journal_creation_failure_no_actions(self):
        self.plan()
        with patch.object(os, "fsync", side_effect=OSError("disk error")):
            self.blocked()

    def test_interrupted_intent_and_restored_token_cannot_replay(self):
        self.plan()
        def interrupt():
            self.assertFalse(c.PLAN_FILE.exists())
            self.assertEqual(self.events()[-1]["intent"], "stop")
            raise KeyboardInterrupt()
        self.after_stop = interrupt
        with self.assertRaises(KeyboardInterrupt):
            c.apply_plan(self.token)
        self.assertTrue(self.first.exists())
        self.assertNotIn(self.token, self.journal.read_text())
        c.PLAN_FILE.write_bytes(self.saved)
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)
        self.assertEqual(len(self.actions), 1)
        with self.journal.open("ab") as out:
            out.write(b'{"torn"')
        c.series_status(None)
        self.assertIn("stop", self.output.getvalue())
        self.assertIn("unattempted", self.output.getvalue())

    def test_drift_after_stop(self):
        self.plan()
        self.after_stop = lambda: os.link(self.first, self.manual / "surprise")
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)
        self.assertTrue(self.first.exists())
        self.assertTrue(self.second.exists())
        self.assertFalse(c.PLAN_FILE.exists())

    def test_partial_filesystem_failure(self):
        self.plan()
        original = os.unlink
        def refuse(name, *args, **kwargs):
            if Path(name).name == self.sub.name:
                raise OSError("blocked")
            return original(name, *args, **kwargs)
        with patch.object(os, "unlink", side_effect=refuse):
            with self.assertRaises(c.CleanupError):
                c.apply_plan(self.token)
        self.assertTrue(self.second.exists())
        self.assertIn(str(self.sub), self.journal.read_text())
        self.assertEqual(self.events()[-1]["status"], "failed")
        self.assertFalse(c.PLAN_FILE.exists())

    def test_second_job_drift_stops_batch(self):
        self.plan()
        self.after_remove = lambda: self.second.write_bytes(b"changed")
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)
        self.assertFalse(self.first.exists())
        self.assertTrue(self.second.exists())
        self.assertEqual(self.actions, [(5, "--stop"), (5, "--remove")])
        c.series_status(None)
        self.assertIn("removed=[5]", self.output.getvalue())

    def test_rescan_failure_not_reported_as_success(self):
        self.plan()
        self.rescan = "failed"
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)
        self.assertEqual(self.events()[-1]["status"], "failed")
        c.series_status(None)
        self.assertIn("removed=[5, 9]", self.output.getvalue())
        self.assertIn("rescan", self.output.getvalue())

    def test_success_only_planned_files_and_stable_hashes(self):
        self.plan()
        c.apply_plan(self.token)
        for path in [self.first.parent, self.second, self.link, self.episode, self.sub]:
            self.assertFalse(path.exists())
        self.assertTrue(self.neighbor.exists())
        self.assertEqual([job["id"] for job in self.jobs], [22, 23])
        self.assertEqual(self.events()[-1]["status"], "completed")
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)

    def test_explicit_cancel_and_existing_single_plan_protected(self):
        c.create_plan("5", "delete")
        single = c.PLAN_FILE.read_bytes()
        with self.assertRaises(c.CleanupError):
            self.plan()
        self.assertEqual(c.PLAN_FILE.read_bytes(), single)
        c.cancel_plan()
        self.plan()
        with self.assertRaises(c.CleanupError):
            c.cancel_plan("wrong")
        c.cancel_plan(self.token)
        self.assertFalse(c.PLAN_FILE.exists())
        self.assertFalse(self.actions)

    def test_hardlinked_sidecar_rejected(self):
        os.link(self.sub, self.manual / "extra.srt")
        with self.assertRaises(c.CleanupError):
            self.plan()

    def test_other_year_and_prefix_do_not_match(self):
        self.job(31, "The Middle (2010) Season 1", "different.mkv", other=True)
        self.job(32, "The Middle East.S01E01.mkv", other=True)
        self.plan()
        self.assertEqual([j["id"] for j in json.loads(self.saved)["snapshot"]["jobs"]], [5, 9])

    def test_sonarr_overlap_or_changed_tvdb_id(self):
        self.plan()
        with patch.dict(self.record, tvdbId=2):
            self.blocked()
        self.api.side_effect = lambda *_: [self.record, dict(self.record, title="Other", id=500)]
        self.blocked()

    def test_directory_redirected_during_execution(self):
        self.plan()
        original = c.unlink_planned
        def redirect(entry, linked):
            dest = self.first.parent.with_name("elsewhere")
            self.first.parent.rename(dest)
            self.first.parent.symlink_to(dest)
            original(entry, linked)
        with patch.object(c, "unlink_planned", side_effect=redirect):
            with self.assertRaises(c.CleanupError):
                c.apply_plan(self.token)
        self.assertTrue(self.first.exists())
        self.assertTrue(self.second.exists())

    def test_link_changed_during_execution(self):
        self.plan()
        original = c.unlink_planned
        def changed(entry, linked):
            original(entry, linked)
            if entry["path"] == str(self.first):
                os.link(self.link, self.manual / "new-link")
        with patch.object(c, "unlink_planned", side_effect=changed):
            with self.assertRaises(c.CleanupError):
                c.apply_plan(self.token)
        self.assertTrue(self.link.exists())
        self.assertTrue(self.second.exists())

    def test_remove_does_not_stick(self):
        self.plan()
        with patch.object(c, "remove_torrent"), patch.object(c.time, "sleep"):
            with self.assertRaises(c.CleanupError):
                c.apply_plan(self.token)
        self.assertTrue(self.second.exists())
        self.assertFalse(any("removed" in event for event in self.events()))

    def test_path_reappears_after_remove(self):
        self.plan()
        self.after_remove = lambda: self.link.touch()
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)
        self.assertTrue(self.second.exists())
        self.assertFalse(any("removed" in event for event in self.events()))

    def test_disk_failure_after_unlink_prevents_next_action(self):
        self.plan()
        original = c.append_event
        def fail(handle, **event):
            if "unlinked" in event:
                raise OSError("disk full")
            original(handle, **event)
        with patch.object(c, "append_event", side_effect=fail):
            with self.assertRaises(c.CleanupError):
                c.apply_plan(self.token)
        self.assertFalse(self.first.exists())
        self.assertTrue(self.link.exists() and self.second.exists())
        self.assertEqual(self.events()[-2]["intent"], "unlink")
        with self.assertRaises(c.CleanupError):
            c.apply_plan(self.token)

    def test_manager_shutdown_failure_keeps_verified_progress(self):
        self.plan()
        def shutdown(args):
            if args[:2] == ["media-library", "stop"]:
                raise c.CleanupError("shutdown failed")
            return self.rpc(args)
        self.command.side_effect = shutdown
        with self.assertRaisesRegex(c.CleanupError, "shutdown failed"):
            c.apply_plan(self.token)
        self.assertTrue(self.events()[-2]["verified"])
        self.assertEqual(self.events()[-1]["status"], "failed")

    def test_single_job_delete_and_archive_still_work(self):
        # These existing modes address jobs by ID and start the appropriate manager.
        self.command.side_effect = None
        def remove(number):
            self.jobs.remove(next(j for j in self.jobs if j["id"] == number))
        with patch.object(c, "remove_torrent", side_effect=remove):
            for number, mode in [(5, "delete"), (9, "archive")]:
                c.create_plan(str(number), mode)
                c.apply_plan(json.loads(c.PLAN_FILE.read_text())["token"])
        self.assertFalse(self.first.exists() or self.link.exists() or self.second.exists())
        self.assertTrue(self.episode.exists() and self.neighbor.exists())

    def test_late_change_during_journal_sync_blocks_first_stop(self):
        self.plan()
        original = c.sync_directory
        def swap(path):
            original(path)
            if not c.PLAN_FILE.exists():
                self.episode.unlink()
        with patch.object(c, "sync_directory", side_effect=swap):
            self.blocked()

    def test_expiry_before_first_stop(self):
        self.plan()
        with patch.object(c.time, "time", return_value=json.loads(self.saved)["createdAt"]) as clock:
            original = c.sync_directory
            def expire(path):
                original(path)
                if not c.PLAN_FILE.exists():
                    clock.return_value += c.PLAN_LIFETIME
            with patch.object(c, "sync_directory", side_effect=expire):
                self.blocked()

    def test_stale_sonarr_files_after_rescan(self):
        self.plan()
        self.api.side_effect = lambda k, path, *a, **kw: (
            [dict(path=str(self.link))] if path == "/episodefile" else self.manager(k, path, *a, **kw))
        with self.assertRaisesRegex(c.CleanupError, "still lists episode"):
            c.apply_plan(self.token)
        self.assertEqual(self.events()[-1]["status"], "failed")

    def test_multiple_episodes_and_unmatched_subtitles(self):
        extra = self.first.with_name("S02E02.mkv")
        extra.write_bytes(b"test")
        published = self.link.with_name(extra.name)
        os.link(extra, published)
        caption = published.with_suffix(".srt")
        caption.touch()
        unrelated = published.with_name("S02E020.en.srt")
        unrelated.touch()
        job = self.jobs[0]
        job.update(size_when_done=8, total_size=8)
        self.manifests[job["hash_string"]]["files"].append(
            dict(name=str(extra.relative_to(self.manual)), bytes_completed=4, length=4))
        self.plan()
        c.apply_plan(self.token)
        self.assertTrue(unrelated.exists())
        self.assertFalse(extra.exists() or published.exists() or caption.exists())

    def test_async_stop_and_removal_only_poll_readback(self):
        self.plan()
        pending = []
        def delay(args):
            if args[-1] in ("--stop", "--remove"):
                pending.append(args)
                return ""
            return self.rpc(args)
        self.command.side_effect = delay
        with patch.object(c.time, "sleep", side_effect=lambda _: self.rpc(pending.pop())) as sleep:
            c.apply_plan(self.token)
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual(self.actions, [(5, "--stop"), (5, "--remove"), (9, "--stop"), (9, "--remove")])
        self.assertFalse(pending)

    def test_stop_timeout_never_unlinks_or_retries(self):
        self.plan()
        with patch.object(c, "stop_torrent") as stop, patch.object(c.time, "sleep") as sleep:
            with self.assertRaisesRegex(c.CleanupError, "timed out"):
                c.apply_plan(self.token)
            stop.assert_called_once_with(self.jobs[0]["hash_string"])
            self.assertLessEqual(sleep.call_count, 20)
        self.assertTrue(self.first.exists() and self.second.exists())
        self.assertFalse(c.PLAN_FILE.exists())

    def test_identity_changed_while_stopping_is_not_retried(self):
        self.plan()
        self.after_stop = lambda: self.jobs[0].update(hash_string="f"*40, status=6)
        with patch.object(c.time, "sleep") as sleep:
            with self.assertRaises(c.CleanupError):
                c.apply_plan(self.token)
            sleep.assert_not_called()
        self.assertTrue(self.first.exists() and self.second.exists())

    def test_already_stopped_needs_no_second_stop_command(self):
        self.jobs[0]["status"] = 0
        self.plan()
        c.apply_plan(self.token)
        self.assertEqual(self.actions, [(5, "--remove"), (9, "--stop"), (9, "--remove")])

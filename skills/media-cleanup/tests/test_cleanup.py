import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "cleanup", Path(__file__).resolve().parents[1] / "scripts/media_cleanup.py"
)
cleanup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleanup)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.manual = self.root / "library/manual"
        self.partial = self.root / "incomplete"
        self.movies = self.root / "library/movies"
        for directory in (self.manual, self.partial, self.movies):
            directory.mkdir(parents=True)
        self.job = dict(id=42, name="movie", download_dir="/downloads/library/manual",
                        hash_string="a" * 40, left_until_done=0)
        self.jobs = []
        self.output = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(self.output))
        stack.enter_context(patch.multiple(
            cleanup, MEDIA_ROOT=self.root, MANUAL_ROOT=self.manual, INCOMPLETE_ROOT=self.partial,
            LIBRARY_ROOTS={"movie": self.movies}, PLAN_FILE=self.root / "plan.json",
            EVENT_DIR=self.root / "events", transmission_torrents=lambda: self.jobs,
        ))
        self.command = stack.enter_context(patch.object(cleanup, "command"))

    def token(self):
        return json.loads(cleanup.PLAN_FILE.read_text())["token"]

    def test_retained_partial_needs_a_new_confirmation(self):
        self.jobs.append(dict(self.job, left_until_done=100))
        path = self.partial / "movie.part"
        with path.open("wb") as f:
            f.truncate(1024**3)
        with self.assertRaises(cleanup.CleanupError):
            cleanup.create_plan("42", "delete")
        cleanup.create_plan("42", "remove-job")
        cleanup.apply_plan(self.token())
        self.assertTrue(path.exists())
        self.assertIn(f"Retained {path}", self.output.getvalue())
        self.jobs.clear()
        cleanup.show_leftovers()
        self.assertIn(f"Review {path}", self.output.getvalue())
        cleanup.create_path_delete_plan([path])
        self.assertNotIn("1.0 GiB", self.output.getvalue())
        self.assertTrue(path.exists())
        cleanup.apply_plan(self.token())
        self.assertFalse(path.exists())

    def test_job_added_after_planning_blocks_both_roots_and_children(self):
        for path in (self.manual / "movie", self.partial / "movie", self.partial / "movie.part"):
            self.jobs.clear()
            path.mkdir()
            child = path / "episode"
            child.touch()
            cleanup.create_path_delete_plan([path])
            self.jobs.append(self.job)
            with self.assertRaisesRegex(cleanup.CleanupError, "job 42"):
                cleanup.apply_plan(self.token())
            with self.assertRaisesRegex(cleanup.CleanupError, "job 42"):
                cleanup.path_snapshot([child])
            self.assertTrue(child.exists())
        cleanup.show_leftovers()
        self.assertIn("0 payload(s)", self.output.getvalue())

    def test_hard_links_must_all_be_confirmed(self):
        manual, published = self.manual / "movie", self.movies / "feature"
        manual.touch()
        os.link(manual, published)
        with self.assertRaisesRegex(cleanup.CleanupError, "hard links"):
            cleanup.path_snapshot([published])
        cleanup.create_path_delete_plan([manual, published])
        os.link(manual, self.root / "third")
        with self.assertRaisesRegex(cleanup.CleanupError, "hard links"):
            cleanup.apply_plan(self.token())
        self.assertTrue(manual.exists() and published.exists())

    def test_read_only_mount_fails_before_stopping_job(self):
        self.jobs.append(self.job)
        (self.manual / "movie").touch()
        cleanup.create_plan("42", "delete")
        with patch.object(os, "statvfs") as mount:
            mount.return_value.f_flag = os.ST_RDONLY
            with self.assertRaisesRegex(cleanup.CleanupError, "Read-only"):
                cleanup.apply_plan(self.token())
        self.command.assert_not_called()

    def test_symlink_and_changed_contents_are_rejected(self):
        movie = self.manual / "movie"
        movie.mkdir()
        (movie / "video").touch()
        alias = self.partial / "alias"
        alias.symlink_to(movie)
        with self.assertRaises(cleanup.CleanupError):
            cleanup.path_snapshot([alias / "video"])
        cleanup.create_path_delete_plan([movie])
        (movie / "later").touch()
        with self.assertRaisesRegex(cleanup.CleanupError, "changed"):
            cleanup.apply_plan(self.token())
        self.assertTrue(movie.exists())

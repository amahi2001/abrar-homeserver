import base64
import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "media_queue", Path(__file__).resolve().parents[1] / "scripts/media_queue.py")
queue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(queue)


def release(source, digest="a" * 40, seeders=2):
    return {"indexerId": source, "protocol": "torrent", "infoHash": digest,
            "title": "Example", "seeders": seeders,
            "downloadUrl": "http://172.17.0.1:9696/private-link"}


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.indexers = [
            {"id": i, "definitionName": name, "enable": True,
             "supportsSearch": True, "protocol": "torrent"}
            for i, name in enumerate(("Knaben", "internetarchive", "yts", "nyaasi", "other"), 70)
        ]
        self.status = []
        self.answers = {70: [release(70)], 71: [release(71, "b" * 40)], 72: [], 73: []}
        self.queries = {}
        self.enterContext(patch.object(queue, "api_get", side_effect=self.request))
        self.log = self.enterContext(patch.object(queue, "syslog"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(queue, "SEARCH_CACHE", root / "search.json"))

    def request(self, path, query=None, *, timeout):
        if path == "/indexer":
            return self.indexers
        if path == "/indexerstatus":
            return self.status
        self.assertEqual(path, "/search")
        source = query["indexerIds"]
        self.assertEqual(query["query"], "private query")
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 40 if source == 71 else 6)
        self.queries[source] = timeout
        answer = self.answers[source]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def search(self, **kwargs):
        return queue.search_results("private query", 10, **kwargs)

    def add_sources(self):
        self.indexers.extend(dict(self.indexers[0], id=i, definitionName=name)
                             for i, name in enumerate(("TorrentsCSV", "rutor"), 75))
        self.answers.update({75: [], 76: []})

    def test_csv_guid_needs_matching_infohash_and_deduplicates_before_rutor(self):
        self.add_sources()
        digest = "c" * 40
        magnet = "magnet:?xt=urn:btih:" + digest
        csv = dict(release(75, digest), downloadUrl=None, guid=magnet)
        self.answers[75] = [dict(csv, guid="https://invalid.test/"),
                            dict(csv, infoHash="d" * 40), dict(csv, infoHash=None),
                            dict(csv, guid=magnet + "&tr=extra"), csv]
        self.answers[76] = [dict(release(76, digest), title="Example English Dub")]
        result = self.search()
        self.assertEqual(set(self.queries), {70, 72, 73, 75, 76})
        self.assertEqual(result, [release(70), dict(csv, magnetUrl=magnet)])
        self.assertEqual(queue.selected_source(result[1]), magnet)

    def test_rutor_quick_requires_audio_label_deep_marks_uncertainty(self):
        self.add_sources()
        self.answers[76] = [dict(release(76, "c" * 40), title="Пример / Example (English Subs)"),
                            dict(release(76, "d" * 40), title="Example.ENG.Audio.1080p"),
                            dict(release(76, "e" * 40), title="Пример / Example")]
        quick = self.search()
        self.assertEqual([r.get("audioHint") for r in quick], [None, "English-labeled"])
        deep = self.search(deep=True)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            queue.print_results(deep)
        self.assertEqual(output.getvalue().count("audio=unverified"), 2)
        self.assertIn("audio=English-labeled", output.getvalue())
        self.assertTrue(queue.english_audio_label("Example English Dub"))

    def test_unverified_audio_does_not_prevent_archive_fallback(self):
        self.add_sources()
        self.answers[70] = []
        self.answers[76] = [release(76)]
        self.assertEqual(self.search(), self.answers[71])

    def test_direct_magnet_handoff_uses_vpn_and_no_descriptor(self):
        uri = "magnet:?xt=urn:btih:" + "c" * 40
        item = {"magnetUrl": uri, "infoHash": "c" * 40}
        guard = self.enterContext(patch.object(queue, "network_guardrails"))
        self.enterContext(patch.object(queue, "transmission_torrents", return_value=[]))
        self.enterContext(patch.object(queue, "record_watched_torrents", return_value=0))
        fetch = self.enterContext(patch.object(queue, "fetch_descriptor"))
        run = self.enterContext(patch.object(queue.subprocess, "run"))
        command = self.enterContext(patch.object(queue, "command"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        queue.queue_results([item], dry_run=True)
        command.assert_not_called()
        run.assert_not_called()
        with self.assertRaises(queue.QueueError):
            queue.queue_results([item, dict(item, infoHash="a" * 40)], dry_run=False)
        command.assert_not_called()
        queue.queue_results([item], dry_run=False)
        self.assertEqual(guard.call_count, 3)
        fetch.assert_not_called()
        command.assert_called_once_with(queue.TRANSMISSION + [
            "--add", uri, "--download-dir", queue.TRANSMISSION_DOWNLOAD_DIR, "--no-start-paused"])

    def test_bridge_links_still_require_private_endpoint(self):
        self.assertEqual(queue.selected_source(release(70)), release(70)["downloadUrl"])
        self.assertEqual(queue.selected_source({"magnetUrl": "http://127.0.0.1:9696/result"}),
                         "http://172.17.0.1:9696/result")
        with self.assertRaises(queue.QueueError):
            queue.selected_source({"downloadUrl": "https://invalid.test/"})

    def test_quick_skips_archive_and_unlisted_sources_and_logs_no_search_data(self):
        self.assertEqual(self.search(), [release(70)])
        self.assertEqual(set(self.queries), {70, 72, 73})
        logged = str(self.log.mock_calls)
        for metric in ("source=Knaben", "latency_ms=", "unique=1", "status=empty"):
            self.assertIn(metric, logged)
        for private in ("private query", "private-link", "Example", "a" * 40):
            self.assertNotIn(private, logged)

    def test_explicit_deep_preserves_numbers_and_skips_hash_duplicates(self):
        self.answers[72] = [release(72, "A" * 40)]
        self.answers[73] = [release(73, None), release(73, None)]
        with patch.object(queue, "require_root"), patch.object(queue.sys, "argv",
                ["media-queue", "search", "private query", "--deep"]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            queue.main()
        self.assertEqual(set(self.queries), {70, 71, 72, 73})
        self.assertIn("4. Example", output.getvalue())
        self.assertNotIn("5. Example", output.getvalue())
        self.assertEqual(queue.selected_results("private query", [4, 1]),
                         [self.answers[71][0], self.answers[72][0]])
        self.assertEqual(queue.SEARCH_CACHE.stat().st_mode & 0o777, 0o600)

    def test_magnet_and_hex_hash_are_equivalent(self):
        encoded = base64.b32encode(bytes.fromhex("a" * 40)).decode()
        self.answers[73] = [{"indexerId": 73, "protocol": "torrent", "seeders": 1,
                             "magnetUrl": "magnet:?xt=urn%3Abtih%3A" + encoded}]
        self.assertEqual(self.search(), self.answers[73])

    def test_disabled_and_backoff_skipped_and_archive_used(self):
        self.indexers[0]["enable"] = False
        self.status = [{"indexerId": 73, "disabledTill": "2099-01-01T00:00:00Z"},
                       {"indexerId": 72, "disabledTill": "2000-01-01T00:00:00Z"}]
        self.assertEqual(self.search(), self.answers[71])
        self.assertEqual(set(self.queries), {71, 72})

    def test_no_seeders_triggers_fallback_and_keeps_fast_rows(self):
        self.answers[70] = [release(70, seeders=0)]
        self.assertEqual(self.search(), self.answers[70] + self.answers[71])

    def test_prefer_seeded_duplicate_without_unnecessary_fallback(self):
        self.answers[72] = [release(72, seeders=0)]
        self.assertEqual(self.search(), self.answers[70])
        self.assertNotIn(71, self.queries)

    def test_empty_quick_search_triggers_archive_once(self):
        self.answers[70] = []
        self.assertEqual(self.search(), self.answers[71])
        self.assertEqual(set(self.queries), {70, 71, 72, 73})

    def test_archive_in_backoff_does_not_silently_narrow_deep_search(self):
        self.status = [{"indexerId": 71, "disabledTill": "2099-01-01T00:00:00Z"}]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.search(deep=True), self.answers[70])
        self.assertNotIn(71, self.queries)
        self.assertIn("Internet Archive unavailable", err.getvalue())

    def test_failed_deep_source_does_not_discard_fast_results(self):
        self.answers[71] = queue.QueueError("private-link")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.search(deep=True), self.answers[70])
        self.assertIn("internetarchive", err.getvalue())
        self.assertNotIn("private-link", err.getvalue())
        self.assertIn("status=failed", str(self.log.mock_calls))

    def test_no_eligible_source_never_sends_an_unfiltered_request(self):
        self.indexers = self.indexers[-1:]
        with self.assertRaisesRegex(queue.QueueError, "No search sources"):
            self.search()
        self.assertFalse(self.queries)

    def test_wrong_source_and_timeout_are_not_reported_as_no_matches(self):
        self.answers[70] = [release(74)]
        self.answers[71] = queue.QueueError("timeout")
        with self.assertRaisesRegex(queue.QueueError, "incomplete"):
            self.search()

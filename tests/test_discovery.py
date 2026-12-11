import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common import Failure
from config import Config, ConfigError
from source import VIDEO_TYPES, PlaylistScan, snapshot_rows, strict_pages
from state import State, replace_state


def song(number):
    return {"videoId": f"{number:011d}"}


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        self.state = State(self.path)

    def poll(self, playlist, rows, *, backfill=False):
        tracks, _ = snapshot_rows(rows, None)
        return self.state.snapshot(playlist, tracks, backfill=backfill)

    def test_A01_full_initial_and_routine_liked_scans(self):
        self.assertEqual(self.poll("LM", [song(i) for i in range(175)]), 0)
        self.assertEqual(len(self.state.baselines["LM"]), 175)
        self.assertEqual(self.poll("LM", [song(i) for i in range(175)] + [song(201)]), 1)
        self.assertEqual([row["original_id"] for row in self.state.due()], [song(201)["videoId"]])

    def test_explicit_short_baseline_stays_incomplete_after_successful_poll(self):
        self.assertEqual(self.state.snapshot("LM", [song(1)], backfill=False, complete=False), 0)
        initial = self.state.summary(("LM",))["playlists"]["LM"]
        self.assertFalse(initial["baseline_complete"])
        self.assertIsNone(initial["last_success_at"])
        self.assertEqual(self.poll("LM", [song(1), song(2)]), 1)
        later = self.state.summary(("LM",))["playlists"]["LM"]
        self.assertFalse(later["baseline_complete"])
        self.assertIsNotNone(later["last_success_at"])
        self.assertEqual([row["original_id"] for row in self.state.due()], [song(2)["videoId"]])

    def test_legacy_database_is_left_untouched_and_requires_explicit_cutover(self):
        path = self.path / "state.db"
        path.write_bytes(b"legacy database fixture")
        with self.assertRaisesRegex(Failure, "archive_legacy_state_db_before_starting"):
            State(self.path)
        self.assertEqual(path.read_bytes(), b"legacy database fixture")
        self.assertEqual(list(self.path.iterdir()), [path])

    def test_manual_downloaded_ids_and_comments_survive_updates(self):
        path = self.path / "processed.state"
        path.write_text("# retained comment\n00000000001 # manual entry")
        self.state = State(self.path)
        self.assertEqual(self.poll("LM", [song(1), song(2)], backfill=True), 1)
        self.state.complete(song(2)["videoId"], song(2)["videoId"], "Artist - Track\nMore")
        self.assertEqual(path.read_text(),
                         "# retained comment\n00000000001 # manual entry\n00000000002 # Artist - Track More\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_first_launch_records_readable_playlist_baseline(self):
        self.poll("LM", [song(1) | {"title": "Initial like"}])
        self.assertEqual((self.path / "processed.state").read_text(), "00000000001 # baseline=LM | Initial like\n")
        self.assertEqual(State(self.path).counts()["baseline"], 1)
        self.assertEqual(State(self.path).counts()["delivered"], 0)

    def test_migrates_legacy_downloads_baselines_and_keeps_pending_jobs(self):
        legacy = self.path / "downloaded.state"
        legacy.write_text("00000000003 # Artist - Past track\n")
        pending = self.path / "pending.state"
        self.state.enqueue(song(2))
        queued = self.state.jobs["00000000002"]
        record = {"id": "LM", "baseline": ["00000000001"], "initialized_at": 1,
                  "last_success_at": 1, "baseline_complete": True}
        pending.write_text("# playlist " + json.dumps(record) + "\n" + json.dumps(queued) + "\n")
        migrated = State(self.path)
        self.assertEqual(migrated.downloaded, {"00000000003"})
        self.assertEqual(migrated.baselines["LM"], {"00000000001"})
        self.assertEqual(list(migrated.jobs), ["00000000002"])
        self.assertFalse((self.path / "processed.state").exists())
        migrated.health("UP", "sent")
        self.assertEqual(legacy.read_text(), "00000000003 # Artist - Past track\n")
        self.assertEqual((self.path / "processed.state").read_text(),
                         "00000000003 # Artist - Past track\n00000000001 # baseline=LM\n")
        reopened = State(self.path)
        self.assertEqual(reopened.counts()["baseline"], 1)
        self.assertEqual(list(reopened.jobs), ["00000000002"])
        self.assertTrue((self.path / "playlists/LM.json").is_file())
        self.assertNotIn("# playlist", (self.path / "queue.state").read_text())
        reopened.complete("00000000002", "00000000002", "New delivery")
        self.assertEqual(State(self.path).jobs, {})
        self.assertTrue(pending.is_file())

    def test_job_survives_if_saving_playlist_cache_is_interrupted(self):
        row = song(1)
        scan = PlaylistScan([row], [row["videoId"]], 1, True)

        def interrupt_cache(path, content):
            if path.name == "LM.json":
                raise OSError("fixture")
            replace_state(path, content)

        with patch("state.replace_state", side_effect=interrupt_cache), self.assertRaises(OSError):
            self.state.snapshot("LM", [row], backfill=True, scan=scan)
        restarted = State(self.path)
        self.assertFalse(restarted.initialized("LM"))
        self.assertEqual(list(restarted.jobs), [row["videoId"]])
        self.assertEqual(restarted.snapshot("LM", [row], backfill=True, scan=scan), 0)
        self.assertEqual(State(self.path).playlists["LM"]["full_scan_ids"], [row["videoId"]])

    def test_liked_backfill_preserves_baseline_and_prior_delivery(self):
        old = [song(i) for i in range(150)]
        self.poll("LM", old)
        self.poll("LM", [song(999)])
        delivered = song(999)["videoId"]
        self.state.complete(delivered, delivered, "Artist - Track")
        original = set(self.state.baselines["LM"])

        self.assertEqual(self.state.backfill_liked([song(999), *old], 100), (100, 100))
        self.assertEqual(self.state.backfill_liked([song(999), *old], 100), (100, 0))
        self.assertIn(delivered, self.state.downloaded)
        self.assertEqual([row["original_id"] for row in self.state.due()], [row["videoId"] for row in old[:100]])
        self.assertEqual(set(self.state.baselines["LM"]), original)

    def test_only_explicitly_approved_video_is_requeued(self):
        first, second = (song(i) for i in (1, 2))
        self.poll("LM", [first, second], backfill=True)
        self.state.transition(first["videoId"], "blocked", code="omv_no_confident_match")
        self.state.transition(second["videoId"], "blocked", code="unsupported_catalog_type")
        with self.assertRaisesRegex(Failure, "video_not_eligible_for_approval"):
            self.state.review([first["videoId"], song(3)["videoId"]], approve=True)
        self.assertFalse(self.state.jobs[first["videoId"]]["approved"])
        self.assertEqual(self.state.review([first["videoId"]], approve=True), 1)
        self.assertEqual(self.state.review([first["videoId"]], approve=True), 0)
        self.assertEqual(self.state.jobs.get(first["videoId"])["status"], "pending")
        self.assertTrue(self.state.jobs[first["videoId"]]["approved"])
        self.assertEqual(self.state.jobs.get(second["videoId"])["status"], "blocked")

    def test_skip_catalog_blocks_retains_history_and_prevents_retry(self):
        first, second = (song(i) for i in (1, 2))
        self.poll("LM", [first])
        self.poll("LM", [first, second])
        self.assertNotIn(first["videoId"], self.state.jobs)
        self.state.transition(second["videoId"], "blocked", attempts=1, code="unsupported_catalog_type")
        with self.assertRaisesRegex(Failure, "video_not_eligible_for_skip"):
            self.state.review([second["videoId"], first["videoId"]], approve=False)
        self.assertEqual(self.state.jobs.get(second["videoId"])["status"], "blocked")
        self.assertEqual(self.state.review([second["videoId"]], approve=False), 1)
        self.assertEqual(self.state.review([second["videoId"]], approve=False), 0)
        self.assertEqual(self.poll("LM", [second]), 0)
        self.assertNotIn(second["videoId"], self.state.jobs)
        self.assertIn(" # skipped | unsupported_catalog_type", (self.path / "processed.state").read_text())
        self.assertEqual(self.state.counts()["blocked"], 0)
        self.assertEqual(self.state.counts()["skipped"], 1)
        self.assertEqual(self.state.due(), [])
        self.assertEqual(State(self.path).counts()["skipped"], 1)

    def test_A02_malformed_pagination_and_transaction_failure(self):
        first = {"contents": [{"musicResponsiveListItemRenderer": song(0)}, {"continuationItemRenderer": {}}]}
        with self.assertRaises(Failure):
            strict_pages(first, lambda _: {}, lambda row: row, lambda _: "token", None)
        self.assertFalse(self.state.initialized("LM"))
        with self.assertRaisesRegex(Failure, "playlist_row_id"):
            self.state.snapshot("LM", [song(1), {}], backfill=False)
        self.assertFalse(self.state.initialized("LM"))
        self.assertFalse((self.path / "queue.state").exists())

    def test_A03_empty_then_addition(self):
        self.assertEqual(self.poll("LM", []), 0)
        self.assertTrue(self.state.initialized("LM"))
        self.assertEqual(self.poll("LM", [song(2)]), 1)

    def test_A04_state_survives_reopen(self):
        self.poll("LM", [song(1)])
        self.poll("LM", [song(2)])
        self.state = State(self.path)
        self.assertEqual(self.poll("LM", [song(2)]), 0)
        self.assertEqual(len(self.state.due()), 1)

    def test_A05_regular_append_past_100_and_reorder(self):
        old = [song(i) for i in range(175)]
        self.poll("regular", old)
        self.assertEqual(self.poll("regular", old[::-1] + [song(200)]), 1)
        self.assertEqual(self.poll("regular", old), 0)

    def test_A06_baseline_is_per_playlist_queue_is_global(self):
        self.poll("A", [song(1)])
        self.poll("B", [])
        self.poll("C", [])
        self.assertEqual(self.poll("B", [song(1)]), 1)
        self.assertEqual(self.poll("C", [song(1)]), 0)
        self.assertEqual(len(self.state.due()), 1)

    def test_A07_backfill_new_playlist_only(self):
        self.poll("A", [song(1)])
        self.assertEqual(self.poll("A", [song(1)], backfill=True), 0)
        self.assertEqual(self.poll("B", [song(2)], backfill=True), 1)

    def test_A08_relike_keeps_baseline_and_pending(self):
        self.poll("LM", [song(1)])
        self.assertEqual(self.poll("LM", [song(2)]), 1)
        self.poll("LM", [])
        self.assertEqual(self.poll("LM", [song(1), song(2)]), 0)
        self.assertEqual(len(self.state.due()), 1)

    def test_A09_retry_after_track_disappears_from_playlist(self):
        self.poll("LM", [song(0)], backfill=True)
        self.state.transition(song(0)["videoId"], "retry", code="fixture_failure")
        self.poll("LM", [song(i) for i in range(1, 110)])
        self.assertEqual(self.state.due()[0]["status"], "retry")

    def test_A31_config_validation_sanitizes_errors(self):
        for env in ({"INCLUDE_UGC": "maybe"}, {"SKIP_BACKFILL": ""}, {"TRANSCODE_CODEC": "flac"},
                    {"TRANSCODE_BITRATE": "1200k"}, {"DATA_DIR": "/data/../tmp"},
                    {"YTMUSIC_PLAYLISTS": "https://evil.example/?list=LM"},
                    {"KUMA_ENABLED": "true", "KUMA_PUSH_URL": "http://secret.example/api/push/TOKEN"},
                    {"RETRY_MAX_SECONDS": "3"}, {"YTDLP_COOKIE_FILE": "/tmp/outside"}):
            with self.subTest(env=tuple(env)), self.assertRaises(ConfigError) as error:
                Config.load(env)
            self.assertNotIn("TOKEN", str(error.exception))
        self.assertEqual(Config.load({"YTMUSIC_PLAYLISTS": "LM,VLLM,https://youtube.com/playlist?list=LM"}).playlists,
                         ("LM",))

    def test_skip_backfill_and_each_type_flag_have_explicit_boolean_defaults(self):
        default = Config.load({})
        self.assertFalse(default.skip_backfill)
        self.assertEqual(default.full_sweep_interval, 86400)
        self.assertEqual(default.include_video_types, frozenset(VIDEO_TYPES))
        self.assertFalse(Config.load({"SKIP_BACKFILL": "false"}).skip_backfill)
        self.assertTrue(Config.load({"SKIP_BACKFILL": "true"}).skip_backfill)
        for category in VIDEO_TYPES:
            with self.subTest(category=category):
                config = Config.load({f"INCLUDE_{category}": "false"})
                self.assertEqual(config.include_video_types, frozenset(VIDEO_TYPES) - {category})
        self.assertFalse(Config.load({f"INCLUDE_{category}": "false" for category in VIDEO_TYPES}).include_video_types)

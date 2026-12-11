import os
import tempfile
import unittest
from pathlib import Path

from common import Failure
from config import Config, ConfigError
from source import snapshot_rows, strict_pages
from state import State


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
        limit = 100 if playlist == "LM" and self.state.initialized(playlist) else None
        tracks, _ = snapshot_rows(rows, limit)
        return self.state.snapshot(playlist, tracks, backfill=backfill)

    def test_A01_full_initial_liked_window(self):
        self.assertEqual(self.poll("LM", [song(i) for i in range(175)]), 0)
        self.assertEqual(len(self.state.playlists["LM"]["baseline"]), 175)
        self.assertEqual(self.poll("LM", [song(200)] + [song(i) for i in range(100)] + [song(201)]), 1)
        self.assertEqual([row["original_id"] for row in self.state.due()], [song(200)["videoId"]])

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
        path = self.path / "downloaded.state"
        path.write_text("# retained comment\n00000000001 # manual entry")
        self.state = State(self.path)
        self.assertEqual(self.poll("LM", [song(1), song(2)], backfill=True), 1)
        self.state.complete(song(2)["videoId"], song(2)["videoId"], "Artist - Track\nMore")
        self.assertEqual(path.read_text(),
                         "# retained comment\n00000000001 # manual entry\n00000000002 # Artist - Track More\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_liked_backfill_preserves_baseline_and_prior_delivery(self):
        old = [song(i) for i in range(150)]
        self.poll("LM", old)
        self.poll("LM", [song(999)])
        delivered = song(999)["videoId"]
        self.state.complete(delivered, delivered, "Artist - Track")
        original = set(self.state.playlists["LM"]["baseline"])

        self.assertEqual(self.state.backfill_liked([song(999), *old], 100), (100, 100))
        self.assertEqual(self.state.backfill_liked([song(999), *old], 100), (100, 0))
        self.assertIn(delivered, self.state.downloaded)
        self.assertEqual([row["original_id"] for row in self.state.due()], [row["videoId"] for row in old[:100]])
        self.assertEqual(set(self.state.playlists["LM"]["baseline"]), original)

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
        self.assertTrue(self.state.jobs[second["videoId"]]["liked"])
        self.state.transition(second["videoId"], "blocked", attempts=1, code="unsupported_catalog_type")
        with self.assertRaisesRegex(Failure, "video_not_eligible_for_skip"):
            self.state.review([second["videoId"], first["videoId"]], approve=False)
        self.assertEqual(self.state.jobs.get(second["videoId"])["status"], "blocked")
        self.assertEqual(self.state.review([second["videoId"]], approve=False), 1)
        self.assertEqual(self.state.review([second["videoId"]], approve=False), 0)
        self.assertEqual(self.poll("LM", [second]), 0)
        skipped = self.state.jobs.get(second["videoId"])
        self.assertEqual((skipped["status"], skipped["attempts"], skipped["last_error_code"]),
                         ("skipped", 1, "unsupported_catalog_type"))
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
        self.assertFalse((self.path / "pending.state").exists())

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

    def test_A09_retry_after_track_ages_out(self):
        self.poll("LM", [song(0)], backfill=True)
        self.state.transition(song(0)["videoId"], "retry", code="fixture_failure")
        self.poll("LM", [song(i) for i in range(1, 110)])
        self.assertEqual(self.state.due()[0]["status"], "retry")

    def test_A31_config_validation_sanitizes_errors(self):
        for env in ({"BACKFILL_EXISTING": "maybe"}, {"DATA_DIR": "/data/../tmp"},
                    {"YTMUSIC_PLAYLISTS": "https://evil.example/?list=LM"},
                    {"KUMA_ENABLED": "true", "KUMA_PUSH_URL": "http://secret.example/api/push/TOKEN"},
                    {"RETRY_MAX_SECONDS": "3"}, {"YTDLP_COOKIE_FILE": "/tmp/outside"}):
            with self.subTest(env=tuple(env)), self.assertRaises(ConfigError) as error:
                Config.load(env)
            self.assertNotIn("TOKEN", str(error.exception))
        self.assertEqual(Config.load({"YTMUSIC_PLAYLISTS": "LM,VLLM,https://youtube.com/playlist?list=LM"}).playlists,
                         ("LM",))

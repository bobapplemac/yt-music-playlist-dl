import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from common import Failure
from config import Config, ConfigError
from source import snapshot_rows, strict_pages
from state import SCHEMA, State


def song(number):
    return {"videoId": f"{number:011d}"}


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.db"
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        self.state = State(self.path)
        self.addCleanup(self.state.db.close)

    def poll(self, playlist, rows, *, backfill=False):
        limit = 100 if playlist == "LM" and self.state.initialized(playlist) else None
        tracks, _ = snapshot_rows(rows, limit)
        return self.state.snapshot(playlist, tracks, backfill=backfill)

    def test_A01_full_initial_liked_window(self):
        self.assertEqual(self.poll("LM", [song(i) for i in range(175)]), 0)
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM observations").fetchone()[0], 175)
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

    def test_v1_state_remains_readable_and_upgrades_on_write(self):
        path = self.path.with_name("v1.db")
        v1 = SCHEMA.replace(",\n    baseline_complete INTEGER NOT NULL DEFAULT 1 CHECK (baseline_complete IN (0, 1))", "")
        v1 = v1.replace(", approved_video_at REAL", "")
        with closing(sqlite3.connect(path)) as old:
            old.executescript(v1 + "PRAGMA user_version=1; INSERT INTO playlists VALUES ('LM',1,2);")
        with State(path, readonly=True) as view:
            self.assertTrue(view.summary(("LM",))["playlists"]["LM"]["baseline_complete"])
        with State(path) as upgraded:
            self.assertEqual(upgraded.db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertTrue(upgraded.summary(("LM",))["playlists"]["LM"]["baseline_complete"])

    def test_liked_backfill_preserves_baseline_and_prior_delivery(self):
        old = [song(i) for i in range(150)]
        self.poll("LM", old)
        self.poll("LM", [song(999)])
        delivered = song(999)["videoId"]
        self.state.associate(delivered, delivered)
        self.state.transition(delivered, "delivered")
        original = self.state.db.execute("SELECT * FROM observations ORDER BY rowid").fetchall()

        self.assertEqual(self.state.backfill_liked([song(999), *old], 100), (100, 100))
        self.assertEqual(self.state.backfill_liked([song(999), *old], 100), (100, 0))
        self.assertEqual(self.state.track(delivered)["status"], "delivered")
        self.assertEqual([row["original_id"] for row in self.state.due()], [row["videoId"] for row in old[:100]])
        self.assertEqual(self.state.db.execute("SELECT * FROM observations ORDER BY rowid").fetchall(), original)

    def test_only_explicitly_approved_video_is_requeued(self):
        first, second = (song(i) for i in (1, 2))
        self.poll("LM", [first, second], backfill=True)
        self.state.transition(first["videoId"], "blocked", code="omv_no_confident_match")
        self.state.transition(second["videoId"], "blocked", code="unsupported_catalog_type")
        with self.assertRaisesRegex(Failure, "video_not_eligible_for_approval"):
            self.state.approve_videos([first["videoId"], song(3)["videoId"]])
        self.assertIsNone(self.state.track(first["videoId"])["approved_video_at"])
        self.assertEqual(self.state.approve_videos([first["videoId"]]), 1)
        self.assertEqual(self.state.approve_videos([first["videoId"]]), 0)
        self.assertEqual(self.state.track(first["videoId"])["status"], "pending")
        self.assertIsNotNone(self.state.track(first["videoId"])["approved_video_at"])
        self.assertEqual(self.state.track(second["videoId"])["status"], "blocked")

    def test_skip_catalog_blocks_retains_history_and_prevents_retry(self):
        first, second = (song(i) for i in (1, 2))
        self.poll("LM", [first])
        self.poll("LM", [first, second])
        self.assertFalse(self.state.liked_as_new(first["videoId"]))
        self.assertTrue(self.state.liked_as_new(second["videoId"]))
        self.state.transition(second["videoId"], "blocked", attempts=1, code="unsupported_catalog_type")
        with self.assertRaisesRegex(Failure, "video_not_eligible_for_skip"):
            self.state.skip_videos([second["videoId"], first["videoId"]])
        self.assertEqual(self.state.track(second["videoId"])["status"], "blocked")
        self.assertEqual(self.state.skip_videos([second["videoId"]]), 1)
        self.assertEqual(self.state.skip_videos([second["videoId"]]), 0)
        self.assertEqual(self.poll("LM", [second]), 0)
        skipped = self.state.track(second["videoId"])
        self.assertEqual((skipped["status"], skipped["attempts"], skipped["last_error_code"]),
                         ("skipped", 1, "unsupported_catalog_type"))
        self.assertEqual(self.state.counts()["blocked"], 0)
        self.assertEqual(self.state.counts()["skipped"], 1)
        self.assertEqual(self.state.due(), [])
        self.assertEqual(self.state.summary(("LM",))["recent_reconciliation"][0]["action"], "skip-video")

    def test_A02_malformed_pagination_and_transaction_failure(self):
        first = {"contents": [{"musicResponsiveListItemRenderer": song(0)}, {"continuationItemRenderer": {}}]}
        with self.assertRaises(Failure):
            strict_pages(first, lambda _: {}, lambda row: row, lambda _: "token", None)
        self.assertFalse(self.state.initialized("LM"))
        with self.assertRaises(KeyError):
            self.state.snapshot("LM", [song(1), {}], backfill=False)
        self.assertFalse(self.state.initialized("LM"))
        self.assertEqual(self.state.db.execute("SELECT count(*) FROM observations").fetchone()[0], 0)

    def test_A03_empty_then_addition(self):
        self.assertEqual(self.poll("LM", []), 0)
        self.assertTrue(self.state.initialized("LM"))
        self.assertEqual(self.poll("LM", [song(2)]), 1)

    def test_A04_state_survives_reopen(self):
        self.poll("LM", [song(1)])
        self.poll("LM", [song(2)])
        self.state.db.close()
        self.state = State(self.path)
        self.addCleanup(self.state.db.close)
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
        self.assertEqual(self.poll("C", [song(1)]), 1)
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

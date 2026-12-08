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

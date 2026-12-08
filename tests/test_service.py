import errno
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from catalog import Track
from common import Failure
from common import __file__ as common_file
from config import Config
from delivery import Delivery, rename_noreplace, validate_output
from health import push_url
from service import cycle
from state import State
from test_discovery import song
from test_media import ART_URL, AUDIO, VIDEO

TESTS = Path(__file__).resolve().parent
SOURCE = Path(common_file).resolve().parent
FINAL = f"Artist - Song [{AUDIO}].m4a"


class FixtureAdapter:
    def __init__(self):
        self.playlists = {"LM": []}
        self.scans = []
        self.downloads = []
        self.pushes = []
        self.push_messages = []
        self.kuma_error = False
        self.resolve_error = {}

    def preflight(self, deadline):
        pass

    def snapshot(self, playlist, limit, deadline):
        self.scans.append((playlist, limit))
        result = self.playlists[playlist]
        if isinstance(result, Exception):
            raise result
        return result

    def resolve(self, row, deadline, *, approved=False, trusted=False):
        identifier = row["videoId"]
        if identifier in self.resolve_error:
            raise self.resolve_error[identifier]
        return Track(AUDIO if identifier == VIDEO else identifier, "Song", ("Artist",), "Compilation",
                     ("Various Artists",), 2, (ART_URL,))

    def acquire(self, track, job, deadline, *, on_wait=None):
        self.downloads.append(track.canonical)
        file = job / "artifact.m4a"
        file.write_bytes(b"offline acquisition adapter fixture")
        return file, "aac", 24000

    def push(self, up, message, elapsed, deadline):
        self.pushes.append(up)
        self.push_messages.append(message)
        if self.kuma_error:
            raise Failure("kuma_push_failed")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.data = root / "data"
        self.data.mkdir(mode=0o700)
        self.output = root / "output"
        (self.output / "import").mkdir(parents=True)
        (self.output / "staging").mkdir()
        self.env = {"DATA_DIR": str(self.data), "OUTPUT_DIR": str(self.output),
                    "BACKFILL_EXISTING": "true", "KUMA_ENABLED": "true",
                    "KUMA_PUSH_URL": "https://fixture.invalid/api/push/OFFLINE_SENTINEL"}
        self.cfg = Config.load(self.env)
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        self.state = State(self.cfg.database)
        self.addCleanup(self.state.db.close)
        self.stop = Event()
        self.adapter = FixtureAdapter()
        self.delivery = Delivery(self.cfg, self.state)
        self.final = self.cfg.incoming / FINAL

    def stage(self, *, prepare=True):
        self.state.snapshot("LM", [{"videoId": AUDIO}], backfill=True)
        self.state.associate(AUDIO, AUDIO)
        folder = Path(tempfile.mkdtemp(prefix=".ytm-job-", dir=self.cfg.staging))
        source = folder / "artifact.m4a"
        source.write_bytes(b"complete offline fixture")
        if prepare:
            self.delivery.prepare(AUDIO, source, FINAL)
        return source

    def run_cycle(self):
        return cycle(self.cfg, self.state, self.adapter, self.stop)

    def test_A04_A11_alias_single_delivery_across_restart(self):
        self.adapter.playlists["LM"] = [{"videoId": VIDEO}, {"videoId": AUDIO}]
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.downloads, [AUDIO])
        self.assertEqual(self.state.counts()["delivered"], 2)
        with State(self.cfg.database) as reopened:
            self.assertEqual(cycle(self.cfg, reopened, self.adapter, self.stop), 0)
        self.assertEqual(self.adapter.downloads, [AUDIO])

    def test_trust_applies_only_to_new_liked_observations(self):
        regular = "PLregular123"
        self.cfg = replace(self.cfg, playlists=("LM", regular), trust_liked=True)
        self.state.snapshot("LM", [song(1)], backfill=False)
        self.state.backfill_liked([song(1)], 1)
        self.adapter.playlists = {"LM": [song(2), song(1)], regular: [song(3)]}
        with patch.object(self.adapter, "resolve", wraps=self.adapter.resolve) as lookup:
            self.assertEqual(self.run_cycle(), 0)
        actual = {args[0]["videoId"]: kwargs["trusted"] for args, kwargs in lookup.call_args_list}
        self.assertEqual(actual, {song(1)["videoId"]: False, song(2)["videoId"]: True,
                                  song(3)["videoId"]: False})

    def test_A15_failed_acquisition_leaves_no_public_artifact(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        with patch.object(self.adapter, "acquire", side_effect=Failure("artwork_invalid_image")):
            with self.assertLogs("service", "ERROR"):
                self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(list(self.cfg.incoming.iterdir()), [])
        self.assertEqual(self.state.track(AUDIO)["status"], "retry")
        self.assertEqual(self.state.track(AUDIO)["last_error_code"], "artwork_invalid_image")

    def test_A17_only_complete_artifact_is_published_with_mode(self):
        source = self.stage()
        self.assertEqual(list(self.cfg.incoming.iterdir()), [])
        self.delivery.publish(self.delivery.row(AUDIO))
        self.assertEqual(self.final.read_bytes(), b"complete offline fixture")
        self.assertEqual(self.final.stat().st_mode & 0o777, 0o640)
        self.assertFalse(source.exists())

    def test_A18_fail_closed_on_mount_or_permission_errors(self):
        for injected, reason in ((errno.EXDEV, "output_cross_device"),
                                 (errno.EACCES, "output_rename_or_sync_unavailable"),
                                 (errno.EOPNOTSUPP, "output_rename_or_sync_unavailable")):
            with self.subTest(injected=injected), patch(
                    "delivery.rename_noreplace", side_effect=OSError(injected, "fixture")):
                with self.assertRaisesRegex(Failure, reason):
                    validate_output(self.cfg)
        self.cfg.incoming.rmdir()
        with self.assertLogs("service", "ERROR"):
            self.assertEqual(self.run_cycle(), 1)
        self.assertFalse(self.cfg.incoming.exists())
        self.assertEqual(self.adapter.downloads, [])

    def test_A19_restart_with_prepared_artifact(self):
        self.stage()
        self.assertEqual(self.run_cycle(), 0)
        self.assertTrue(self.final.exists())
        self.assertEqual(self.state.track(AUDIO)["status"], "delivered")
        self.assertEqual(self.adapter.downloads, [])

    def test_A20_rename_then_crash_before_commit(self):
        staged = self.stage()
        with patch.object(self.delivery, "settle", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.delivery.publish(self.delivery.row(AUDIO))
        self.assertFalse(staged.exists())
        self.assertTrue(self.final.exists())
        self.assertEqual(self.delivery.row(AUDIO)["phase"], "prepared")
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.state.track(AUDIO)["status"], "delivered")
        self.assertEqual(self.adapter.downloads, [])

    def test_A21_watcher_consumed_then_restart(self):
        staged = self.stage()
        rename_noreplace(staged, self.final)
        self.final.unlink()
        with self.assertLogs("delivery", "ERROR"):
            self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.state.track(AUDIO)["status"], "uncertain_delivery")
        self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.adapter.pushes, [False, False])
        self.assertEqual(self.adapter.downloads, [])

    def test_A22_conflict_is_never_overwritten(self):
        staged = self.stage()
        self.final.write_bytes(b"existing fixture")
        with self.assertLogs("delivery", "ERROR"):
            self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.final.read_bytes(), b"existing fixture")
        self.assertTrue(staged.exists())
        self.assertEqual(self.state.track(AUDIO)["status"], "blocked")
        self.assertEqual(self.adapter.downloads, [])

    def test_A24_success_commits_with_one_down_push(self):
        regular = "PLregular123"
        self.cfg = replace(self.cfg, playlists=("LM", regular))
        self.adapter.playlists = {"LM": [{"videoId": AUDIO}], regular: Failure("fixture_bad_page")}
        with self.assertLogs("service", "ERROR"):
            self.assertEqual(self.run_cycle(), 1)
        self.assertTrue(self.final.exists())
        self.assertEqual(self.adapter.pushes, [False])

    def test_A25_auth_or_rate_limit_defers_related_source(self):
        for error in ("playlist_auth_failed", "playlist_rate_limited"):
            self.adapter.playlists["LM"] = Failure(error, defer="playlist")
            with self.assertLogs("service", "ERROR"):
                self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.adapter.scans, [("LM", None), ("LM", None)])
        self.assertEqual(self.adapter.pushes, [False, False])
        self.adapter.playlists["LM"] = [song(1), song(2)]
        self.adapter.resolve_error[song(1)["videoId"]] = Failure("media_rate_limited", defer="media")
        with self.assertLogs("service", "ERROR"):
            self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.state.track(song(2)["videoId"])["status"], "pending")
        self.assertEqual(self.adapter.downloads, [])

    def test_slow_download_sends_progress_then_one_terminal_heartbeat(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        clock = [100.0]
        acquire = self.adapter.acquire

        def slow_download(track, job, deadline, *, on_wait):
            clock[0] += self.cfg.kuma_progress_interval
            on_wait()
            on_wait()
            return acquire(track, job, deadline)

        with patch("service.time.monotonic", side_effect=lambda: clock[0]), patch.object(
                self.adapter, "acquire", side_effect=slow_download):
            self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.pushes, [True, True])
        self.assertTrue(self.adapter.push_messages[0].startswith("in_progress "))
        self.assertFalse(self.adapter.push_messages[1].startswith("in_progress "))
        self.assertEqual(self.state.summary(("LM",))["last_health"]["outcome"], "UP")

    def test_progress_preserves_down_when_a_track_is_blocked(self):
        self.state.snapshot("LM", [song(1)], backfill=True)
        self.state.transition(song(1)["videoId"], "blocked", code="fixture_block")
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        clock = [100.0]
        acquire = self.adapter.acquire

        def slow_download(track, job, deadline, *, on_wait):
            clock[0] += self.cfg.kuma_progress_interval
            on_wait()
            return acquire(track, job, deadline)

        with patch("service.time.monotonic", side_effect=lambda: clock[0]), patch.object(
                self.adapter, "acquire", side_effect=slow_download):
            self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.adapter.pushes, [False, False])
        self.assertTrue(self.adapter.push_messages[0].startswith("in_progress "))
        self.assertEqual(self.state.summary(("LM",))["last_health"]["push"], "sent")

    def test_A26_failed_kuma_retains_outcome_and_sanitizes_logs(self):
        self.adapter.kuma_error = True
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        with self.assertLogs(level=logging.INFO) as logs:
            self.assertEqual(self.run_cycle(), 1)
        self.assertTrue(self.final.exists())
        self.assertEqual(self.state.summary(("LM",))["last_health"]["outcome"], "UP")
        self.assertEqual(self.state.summary(("LM",))["last_health"]["push"], "failed")
        self.assertNotIn("OFFLINE_SENTINEL", "\n".join(logs.output))

    def test_A27_up_and_preserved_kuma_params(self):
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.pushes, [True])
        url = push_url(self.cfg.kuma_url + "?x=1&status=down&msg=old&x=2&ping=999", True,
                       "message\n" + "a" * 210, 12)
        query = parse_qs(urlsplit(url).query)
        self.assertEqual((query["x"], query["status"], query["ping"]), (["1", "2"], ["up"], ["12"]))
        self.assertEqual(len(query["msg"][0]), 180)
        self.assertNotIn("\n", query["msg"][0])

    def test_A32_budget_backlog_and_bounded_retry(self):
        from runtime import BudgetSpent
        self.adapter.playlists["LM"] = [song(1), song(2)]
        with patch.object(self.adapter, "acquire", side_effect=BudgetSpent):
            self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.state.counts()["pending"], 2)
        self.adapter.resolve_error = {song(1)["videoId"]: Failure("fixture_temporary")}
        self.cfg = replace(self.cfg, retry_initial=5, retry_max=8, max_attempts=3)
        for i, delay in enumerate((5, 8, 8), 1):
            self.state.db.execute("UPDATE tracks SET next_attempt_at=0 WHERE original_id=?", (song(1)["videoId"],))
            with self.assertLogs("service", "ERROR"):
                self.assertEqual(self.run_cycle(), 1)
            row = self.state.track(song(1)["videoId"])
            self.assertEqual(row["attempts"], i)
            self.assertAlmostEqual(row["next_attempt_at"] - time.time(), delay, delta=1)
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(self.adapter.pushes, [True, False, False, False])

    def test_A33_conflict_retry_audited_and_explicit_mark(self):
        self.stage()
        self.final.write_bytes(b"conflict")
        self.run_cycle()
        with self.assertRaisesRegex(Failure, "delivery_retry_requires_absent_destination"):
            self.delivery.reconcile(AUDIO, mark=False)
        self.final.unlink()
        self.delivery.reconcile(AUDIO, mark=False)
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.downloads, [])
        self.assertEqual(self.state.db.execute("SELECT action FROM reconciliation").fetchone()[0], "retry")
        with self.assertRaisesRegex(Failure, "delivery_not_reconcilable"):
            self.delivery.reconcile(AUDIO, mark=True)

    def test_A33_mark_uncertain_delivery_without_duplicate(self):
        self.stage().unlink()
        self.run_cycle()
        self.delivery.reconcile(AUDIO, mark=True)
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.state.track(AUDIO)["status"], "delivered")
        self.assertFalse(self.final.exists())
        self.assertEqual(self.adapter.downloads, [])


class CLITests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        data = self.root / "data"
        data.mkdir(mode=0o700)
        output = self.root / "output"
        (output / "staging").mkdir(parents=True)
        (output / "import").mkdir()
        self.env = os.environ | {
            "PYTHONPATH": str(SOURCE), "DATA_DIR": str(data), "OUTPUT_DIR": str(output),
            "KUMA_ENABLED": "true", "KUMA_PUSH_URL": "https://fixture.invalid/api/push/OFFLINE",
            "POLL_INTERVAL": "60", "BACKFILL_EXISTING": "true", "OFFLINE_TEST_ROOT": str(self.root),
        }

    def cli(self, *args, wait=False, env=None):
        process = subprocess.Popen(
            [sys.executable, str(TESTS / "offline_cli.py"), *args],
            env=self.env | (env or {}), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        if wait:
            return process
        out, err = process.communicate(timeout=10)
        return process.returncode, out, err

    def wait_marker(self, path, child):
        limit = time.monotonic() + 8
        while not path.exists() and time.monotonic() < limit and child.poll() is None:
            time.sleep(0.01)
        self.assertTrue(path.exists())

    def finish(self, child):
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)

    def test_A23_two_processes_one_lock_and_no_busy_push(self):
        worker = self.cli("sync", wait=True, env={"OFFLINE_TEST_MODE": "lock"})
        self.addCleanup(self.finish, worker)
        self.wait_marker(self.root / "ready", worker)
        code, _, err = self.cli("sync")
        self.assertEqual(code, 3, err)
        self.assertFalse((self.root / "pushed").exists())
        (self.root / "unblock").touch()
        worker.communicate(timeout=5)
        self.assertEqual(worker.returncode, 0)
        self.assertEqual((self.root / "pushed").read_text(), "up\n")

    def test_A24_unavailable_state_sends_one_down(self):
        path = self.root / "data" / "state.db"
        path.write_bytes(b"corrupt synthetic SQLite fixture")
        path.chmod(0o600)
        code, _, err = self.cli("sync")
        self.assertEqual(code, 1)
        self.assertIn("state_unavailable", err)
        self.assertEqual((self.root / "pushed").read_text(), "down\n")
        self.assertEqual(path.read_bytes(), b"corrupt synthetic SQLite fixture")

    def test_A28_signal_wakes_sleep_and_interrupts_processing(self):
        worker = self.cli("run", wait=True)
        self.addCleanup(self.finish, worker)
        self.wait_marker(self.root / "pushed", worker)
        self.wait_marker(self.root / "cycle_ready_to_sleep", worker)
        worker.send_signal(signal.SIGTERM)
        worker.communicate(timeout=5)
        self.assertEqual(worker.returncode, 0)
        (self.root / "pushed").unlink()
        worker = self.cli("run", wait=True, env={"OFFLINE_TEST_MODE": "processing"})
        self.addCleanup(self.finish, worker)
        self.wait_marker(self.root / "processing", worker)
        worker.send_signal(signal.SIGTERM)
        worker.communicate(timeout=5)
        self.assertEqual(worker.returncode, 0)
        self.assertEqual(list((self.root / "output" / "import").iterdir()), [])
        self.assertEqual((self.root / "pushed").read_text(), "down\n")
        self.assertEqual(self.cli("sync")[0], 0)
        self.assertEqual(list((self.root / "output" / "staging").iterdir()), [])

    def test_A29_readonly_cli_does_not_create_or_update_state(self):
        data = self.root / "data"
        self.assertEqual(self.cli("status")[0], 0)
        code, output, err = self.cli("dry-run", env={"OFFLINE_TEST_MODE": "read"})
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(output)["video_ids"], [AUDIO])
        self.assertEqual(list(data.iterdir()), [])
        self.assertFalse((self.root / "pushed").exists())
        self.assertEqual(self.cli("init", env={"OFFLINE_TEST_MODE": "read"})[0], 0)
        before = (data / "state.db").read_bytes()
        self.assertEqual(self.cli("dry-run")[0], 0)
        code, output, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(output)["tracks"]["pending"], 0)
        self.assertEqual((data / "state.db").read_bytes(), before)
        self.assertFalse((self.root / "pushed").exists())

    def test_opt_in_short_liked_initialization_is_forward_only(self):
        code, _, err = self.cli("init", "--allow-short-liked-baseline")
        self.assertEqual(code, 0, err)
        code, output, err = self.cli("status")
        self.assertEqual(code, 0, err)
        state = json.loads(output)
        self.assertFalse(state["playlists"]["LM"]["baseline_complete"])
        self.assertIsNone(state["playlists"]["LM"]["last_success_at"])
        self.assertEqual(state["tracks"]["pending"], 0)
        self.assertFalse((self.root / "pushed").exists())

    def test_A31_invalid_credentials_are_sanitized_in_real_cli(self):
        path = self.root / "data" / "browser.json"
        path.write_text('{"cookie":"SYNTHETIC_DO_NOT_PRINT"}')
        path.chmod(0o600)
        result = subprocess.run([sys.executable, str(SOURCE / "main.py"), "test-auth"],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1)
        self.assertIn("playlist_credentials_invalid", result.stderr)
        self.assertNotIn("SYNTHETIC_DO_NOT_PRINT", result.stdout + result.stderr)

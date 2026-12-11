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
from delivery import find_existing, rename_noreplace, validate_output
from health import push_url
from media import MediaInfo
from service import cycle, delivery_comment
from source import PlaylistScan, ordered_video_ids
from state import State, replace_state
from tagging import tag
from test_discovery import song
from test_media import ART_URL, AUDIO, VIDEO

TESTS = Path(__file__).resolve().parent
SOURCE = Path(common_file).resolve().parent
FINAL = f"Artist - Song [{AUDIO}].m4a"


class FixtureAdapter:
    def __init__(self, incoming=None):
        self.incoming = incoming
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

    def scan_playlist(self, playlist, deadline, *, cached=None):
        rows = self.snapshot(playlist, None, deadline)
        return PlaylistScan(rows, ordered_video_ids(rows), len(rows), True)

    def resolve(self, row, deadline, *, approved=False):
        identifier = row["videoId"]
        if identifier in self.resolve_error:
            raise self.resolve_error[identifier]
        return Track(AUDIO if identifier == VIDEO else identifier, "Song", ("Artist",), "Compilation",
                     ("Various Artists",), 2, (ART_URL,), 4, 19, "2025"), "ATV"

    def acquire(self, track, job, deadline, *, on_wait=None):
        self.downloads.append(track.canonical)
        file = job / "artifact.m4a"
        file.write_bytes(b"offline acquisition adapter fixture")
        return file, MediaInfo("aac", 24000, 2.125, False, 64, 64)

    def existing(self, identifier, names, deadline):
        return find_existing(self.incoming, identifier, names)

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
                    "KUMA_ENABLED": "true",
                    "KUMA_PUSH_URL": "https://fixture.invalid/api/push/OFFLINE_SENTINEL"}
        self.cfg = Config.load(self.env)
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        self.state = State(self.cfg.data)
        self.state.snapshot("LM", [], backfill=False)
        self.stop = Event()
        self.adapter = FixtureAdapter(self.cfg.incoming)
        self.final = self.cfg.incoming / FINAL

    def run_cycle(self):
        return cycle(self.cfg, self.state, self.adapter, self.stop)

    def test_A04_A11_alias_single_delivery_across_restart(self):
        self.adapter.playlists["LM"] = [{"videoId": VIDEO}, {"videoId": AUDIO}]
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.downloads, [AUDIO])
        self.assertEqual(self.state.counts()["delivered"], 2)
        canonical, alias = (self.data / "processed.state").read_text().splitlines()
        self.assertTrue(canonical.startswith(f"{AUDIO} # Artist - Song | album=Compilation"))
        self.assertEqual(alias, f"{VIDEO} # alias_of={AUDIO}")
        self.assertEqual(cycle(self.cfg, State(self.cfg.data), self.adapter, self.stop), 0)
        self.assertEqual(self.adapter.downloads, [AUDIO])

    def test_policy_exclusion_is_settled_and_can_be_included_on_next_poll(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO, "title": "A regular upload"}]
        with patch.object(self.adapter, "resolve", return_value=(None, "UGC")):
            self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.state.counts()["excluded"], 1)
        self.assertEqual(self.adapter.downloads, [])
        path = self.data / "processed.state"
        self.assertEqual(path.read_text(), f"{AUDIO} # excluded=UGC | A regular upload\n")
        without_ugc = State(self.data, frozenset({"ATV"}))
        self.assertEqual(cycle(self.cfg, without_ugc, self.adapter, self.stop), 0)
        self.assertEqual(self.adapter.downloads, [])
        self.state = State(self.data)
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.downloads, [AUDIO])
        self.assertEqual(self.state.counts()["excluded"], 0)
        self.assertEqual(self.state.counts()["delivered"], 1)

    def test_A15_failed_acquisition_leaves_no_public_artifact(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        with patch.object(self.adapter, "acquire", side_effect=Failure("artwork_invalid_image")):
            with self.assertLogs("service", "ERROR"):
                self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(list(self.cfg.incoming.iterdir()), [])
        self.assertEqual(self.state.jobs.get(AUDIO)["status"], "retry")
        self.assertEqual(self.state.jobs.get(AUDIO)["last_error_code"], "artwork_invalid_image")

    def test_A17_only_complete_artifact_is_published_with_mode(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        acquire = self.adapter.acquire

        def stage(*args, **kwargs):
            result = acquire(*args, **kwargs)
            self.assertEqual(list(self.cfg.incoming.iterdir()), [])
            self.assertEqual((self.data / "processed.state").read_text(), "")
            return result

        with patch.object(self.adapter, "acquire", side_effect=stage), \
                patch("service.time.strftime", return_value="2026-12-11T15:38:28Z"):
            self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.final.read_bytes(), b"offline acquisition adapter fixture")
        self.assertEqual(self.final.stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.data / "processed.state").read_text(),
                         f"{AUDIO} # Artist - Song | album=Compilation | album_artist=Various Artists | "
                         "year=2025 | track=4/19 | duration=2.1s | codec=aac | bitrate≈24 kb/s | "
                         f"audio=preserved | cover=64x64 | delivered_at=2026-12-11T15:38:28Z | file={FINAL}\n")

    def test_delivery_comment_preserves_late_fields_and_omits_unknown_metadata(self):
        track = Track(AUDIO, "Song | " + "a" * 500, ("An artist",), "Local single", ("An artist",),
                      2, (), local_single_album=True)
        comment = delivery_comment(track, MediaInfo("mp3", None, 2, True), FINAL)
        self.state.complete(AUDIO, AUDIO, comment)
        line = (self.data / "processed.state").read_text()
        self.assertIn(r"Song \|", line)
        self.assertIn("album_source=single_title_fallback", line)
        self.assertIn("audio=transcoded | cover=none", line)
        self.assertTrue(line.endswith(f" | file={FINAL}\n"))
        for unused in ("album_artist=", "year=", "track=", "bitrate", "checksum"):
            self.assertNotIn(unused, line)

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

    def test_A19_interruption_before_rename_retries_after_reopen(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        with patch("service.publish", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_cycle()
        self.assertFalse(self.final.exists())
        self.state = State(self.data)
        self.adapter.playlists["LM"] = []
        self.assertEqual(self.run_cycle(), 0)
        self.assertTrue(self.final.exists())
        self.assertIn(AUDIO, self.state.downloaded)
        self.assertEqual(self.adapter.downloads, [AUDIO, AUDIO])

    def test_A20_rename_then_crash_before_recording(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        with patch.object(self.state, "complete", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_cycle()
        original = self.final.stat().st_ino
        self.state = State(self.data)
        self.assertEqual(self.run_cycle(), 0)
        self.assertIn(AUDIO, self.state.downloaded)
        self.assertEqual(self.final.stat().st_ino, original)

    def test_downloaded_record_wins_if_pending_cleanup_is_interrupted(self):
        self.state.snapshot("LM", [{"videoId": AUDIO}], backfill=True)
        def crash_on_pending(path, content):
            if path.name == "queue.state":
                raise RuntimeError("crash")
            replace_state(path, content)

        with patch("state.replace_state", side_effect=crash_on_pending):
            with self.assertRaises(RuntimeError):
                self.state.complete(AUDIO, AUDIO, "Artist - Song")
        self.state = State(self.data)
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        self.assertEqual(self.run_cycle(), 0)
        self.assertIn(AUDIO, self.state.downloaded)
        self.assertEqual(self.state.jobs, {})
        self.assertEqual(self.adapter.downloads, [])

    def test_A21_watcher_consumed_before_recording_may_get_another_handoff(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        with patch.object(self.state, "complete", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_cycle()
        self.final.unlink()
        self.state = State(self.data)
        self.assertEqual(self.run_cycle(), 0)
        self.assertTrue(self.final.exists())
        self.assertEqual(self.adapter.downloads, [AUDIO, AUDIO])

    def test_A22_conflict_is_never_overwritten(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        self.final.write_bytes(b"existing fixture")
        with self.assertLogs("service", "ERROR"):
            self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.final.read_bytes(), b"existing fixture")
        self.assertEqual(self.state.jobs[AUDIO]["status"], "blocked")
        self.assertNotIn(AUDIO, self.state.downloaded)

    def put_tagged_audio(self, path):
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2",
            "-c:a", "aac", str(path),
        ], check=True)
        track, _ = self.adapter.resolve({"videoId": AUDIO}, time.monotonic() + 5)
        tag(path, track, None, (0, 0))

    def test_existing_canonical_file_skips_alias_download(self):
        self.adapter.playlists["LM"] = [{"videoId": VIDEO}]
        existing = self.cfg.incoming / f"Older title [{AUDIO}].m4a"
        self.put_tagged_audio(existing)
        before = existing.read_bytes()
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(existing.read_bytes(), before)
        self.assertFalse(self.final.exists())
        self.assertEqual(self.adapter.downloads, [])
        self.assertEqual((self.data / "processed.state").read_text(),
                         f"{AUDIO} # matched_existing | file={existing.name}\n"
                         f"{VIDEO} # alias_of={AUDIO}\n")
        self.assertEqual(self.adapter.pushes, [True])

    def test_verified_existing_file_clears_prior_conflict_without_reacquiring(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        self.final.write_bytes(b"unverified fixture")
        self.assertEqual(self.run_cycle(), 1)
        self.final.unlink()
        self.put_tagged_audio(self.final)
        worker_state = State(self.data)
        before = self.final.stat().st_mtime_ns
        self.assertEqual(cycle(self.cfg, worker_state, self.adapter, self.stop), 0)
        self.assertEqual(self.final.stat().st_mtime_ns, before)
        self.assertEqual(self.adapter.downloads, [AUDIO])
        self.assertEqual(worker_state.counts()["blocked"], 0)
        self.assertEqual(self.adapter.pushes, [False, True])

    def test_A24_success_commits_with_one_down_push(self):
        regular = "PLregular123"
        self.cfg = replace(self.cfg, playlists=("LM", regular))
        self.adapter.playlists = {"LM": [{"videoId": AUDIO}], regular: Failure("fixture_bad_page")}
        with self.assertLogs("service", "ERROR"):
            self.assertEqual(self.run_cycle(), 1)
        self.assertTrue(self.final.exists())
        self.assertEqual(self.adapter.pushes, [False])

    def test_due_full_sweep_reaches_newly_visible_older_entry(self):
        old = [song(i) for i in range(175)]
        self.state.add_baseline("LM", {row["videoId"]: row for row in old})
        scan = PlaylistScan(old, ordered_video_ids(old[:60]), 175, True)
        self.state.snapshot("LM", old, backfill=False, scan=scan)
        self.cfg = replace(self.cfg, full_sweep_interval=7200)
        self.state.playlists["LM"]["last_full_scan_at"] -= 3601
        self.assertIsNotNone(self.state.scan_checkpoint("LM", self.cfg.full_sweep_interval))
        self.state.playlists["LM"]["last_full_scan_at"] -= 3600
        self.adapter.playlists["LM"] = old + [{"videoId": AUDIO}]
        with patch.object(self.adapter, "scan_playlist", wraps=self.adapter.scan_playlist) as lookup:
            self.assertEqual(self.run_cycle(), 0)
            self.assertIsNone(lookup.call_args.kwargs["cached"])
        self.assertEqual(self.adapter.scans, [("LM", None)])
        self.assertEqual(self.adapter.downloads, [AUDIO])
        cached = State(self.data).playlists["LM"]
        self.assertEqual(cached["full_scan_ids"], ordered_video_ids(old) + [AUDIO])

    def test_quick_poll_queues_new_likes_without_replacing_full_cache(self):
        old, tail = song(5), song(6)
        rows = [old, tail, tail]
        self.state.add_baseline("LM", {row["videoId"]: row for row in rows})
        self.state.snapshot("LM", [old, tail], backfill=False,
                            scan=PlaylistScan(rows, [old["videoId"]], 7, True))
        before = self.state.summary(("LM",))["playlists"]["LM"]
        quick = PlaylistScan([{"videoId": AUDIO}, old], [AUDIO, old["videoId"]], 8, None)
        with patch.object(self.adapter, "scan_playlist", return_value=quick) as lookup:
            self.assertEqual(self.run_cycle(), 0)
            self.assertEqual(lookup.call_args.kwargs["cached"]["full_scan_ids"], ordered_video_ids(rows))
        reopened = State(self.data)
        after = reopened.summary(("LM",))["playlists"]["LM"]
        self.assertEqual(after["last_full_scan_at"], before["last_full_scan_at"])
        self.assertEqual(after["last_success_at"], before["last_success_at"])
        cached = reopened.scan_checkpoint("LM", 86400)
        self.assertEqual(cached["full_scan_ids"], ordered_video_ids(rows))
        self.assertEqual(cached["first_page_ids"], [AUDIO, old["videoId"]])
        self.assertEqual(cached["reported_count"], 8)
        self.assertEqual(cached["added_since_full_scan"], [AUDIO])
        self.assertEqual(self.adapter.downloads, [AUDIO])

    def test_short_routine_liked_poll_delivers_and_keeps_last_complete_timestamp(self):
        before = self.state.summary(("LM",))["playlists"]["LM"]
        self.assertTrue(before["last_full_scan_complete"])
        short = PlaylistScan([{"videoId": AUDIO}], [AUDIO], 2, False)
        with (
            patch.object(self.adapter, "scan_playlist", return_value=short),
            self.assertLogs("service", "WARNING") as logs,
        ):
            self.assertEqual(self.run_cycle(), 0)
        self.assertIn("playlist=LM reason=short_poll_snapshot returned=1 reported=2", logs.output[0])
        playlist = State(self.data).summary(("LM",))["playlists"]["LM"]
        self.assertTrue(playlist["baseline_complete"])
        self.assertFalse(playlist["last_full_scan_complete"])
        self.assertEqual(playlist["last_success_at"], before["last_success_at"])
        self.assertEqual(self.adapter.downloads, [AUDIO])
        self.assertEqual(self.adapter.pushes, [True])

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
        self.assertEqual(self.state.jobs.get(song(2)["videoId"])["status"], "pending")
        self.assertEqual(self.adapter.downloads, [])

    def test_short_liked_poll_sends_up_progress_then_one_terminal_heartbeat(self):
        short = PlaylistScan([{"videoId": AUDIO}], [AUDIO], 2, False)
        clock = [100.0]
        acquire = self.adapter.acquire

        def slow_download(track, job, deadline, *, on_wait):
            clock[0] += self.cfg.kuma_progress_interval
            on_wait()
            on_wait()
            return acquire(track, job, deadline)

        with patch("service.time.monotonic", side_effect=lambda: clock[0]), patch.object(
                self.adapter, "acquire", side_effect=slow_download), patch.object(
                self.adapter, "scan_playlist", return_value=short):
            self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.pushes, [True, True])
        self.assertTrue(self.adapter.push_messages[0].startswith("in_progress "))
        self.assertFalse(self.adapter.push_messages[1].startswith("in_progress "))
        self.assertEqual(self.state.summary(("LM",))["last_health"]["outcome"], "UP")

    def test_progress_preserves_down_when_a_track_is_blocked(self):
        self.state.snapshot("LM", [song(1)], backfill=True)
        self.state.transition(song(1)["videoId"], "blocked", code="fixture_block")
        short = PlaylistScan([{"videoId": AUDIO}], [AUDIO], 2, False)
        clock = [100.0]
        acquire = self.adapter.acquire

        def slow_download(track, job, deadline, *, on_wait):
            clock[0] += self.cfg.kuma_progress_interval
            on_wait()
            return acquire(track, job, deadline)

        with (
            patch("service.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(self.adapter, "acquire", side_effect=slow_download),
            patch.object(self.adapter, "scan_playlist", return_value=short),
        ):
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
            if i > 1:
                self.state.jobs[song(1)["videoId"]]["next_attempt_at"] = 0
            with self.assertLogs("service", "ERROR"):
                self.assertEqual(self.run_cycle(), 1)
            row = self.state.jobs.get(song(1)["videoId"])
            self.assertEqual(row["attempts"], i)
            self.assertAlmostEqual(row["next_attempt_at"] - time.time(), delay, delta=1)
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(self.adapter.pushes, [True, False, False, False])

    def test_A33_retry_conflict_or_mark_delivered(self):
        self.adapter.playlists["LM"] = [{"videoId": AUDIO}]
        self.final.write_bytes(b"conflict")
        self.assertEqual(self.run_cycle(), 1)
        self.state.reconcile(AUDIO, mark=False)
        self.assertEqual(self.run_cycle(), 1)
        self.assertEqual(self.final.read_bytes(), b"conflict")
        self.state.reconcile(AUDIO, mark=True)
        self.assertEqual(self.run_cycle(), 0)
        self.assertEqual(self.adapter.downloads, [AUDIO, AUDIO])
        self.assertIn(AUDIO, State(self.data).downloaded)
        with self.assertRaisesRegex(Failure, "delivery_not_reconcilable"):
            self.state.reconcile(AUDIO, mark=True)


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
            "POLL_INTERVAL": "60", "OFFLINE_TEST_ROOT": str(self.root),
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
        path = self.root / "data" / "queue.state"
        path.write_bytes(b"corrupt synthetic text state fixture")
        path.chmod(0o600)
        code, _, err = self.cli("sync")
        self.assertEqual(code, 1)
        self.assertIn("invalid_text_state", err)
        self.assertEqual((self.root / "pushed").read_text(), "down\n")
        self.assertEqual(path.read_bytes(), b"corrupt synthetic text state fixture")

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
        self.assertEqual(json.loads(output)["action"], "eligible")
        self.assertEqual(list(data.iterdir()), [])
        self.assertFalse((self.root / "pushed").exists())
        self.assertEqual(self.cli("init", env={"OFFLINE_TEST_MODE": "read", "SKIP_BACKFILL": "true"})[0], 0)
        before = (data / "queue.state").read_bytes()
        self.assertEqual(self.cli("dry-run")[0], 0)
        code, output, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(output)["tracks"]["pending"], 0)
        self.assertEqual((data / "queue.state").read_bytes(), before)
        self.assertFalse((self.root / "pushed").exists())

    def test_first_run_with_short_initial_snapshot_reports_shortfall_and_delivers(self):
        code, _, err = self.cli("sync", env={"OFFLINE_TEST_MODE": "short"})
        self.assertEqual(code, 0, err)
        self.assertIn("short_initial_snapshot returned=1 reported=2", err)
        state = State(self.root / "data")
        self.assertEqual(state.downloaded, {AUDIO})
        self.assertEqual(state.counts()["baseline"], 0)
        self.assertEqual(state.counts()["pending"], 0)
        self.assertFalse(state.summary(("LM",))["playlists"]["LM"]["baseline_complete"])
        self.assertEqual((self.root / "pushed").read_text(), "up\n")

    def test_init_queues_full_snapshot_by_default_without_downloading(self):
        code, _, err = self.cli("init", env={"OFFLINE_TEST_MODE": "full"})
        self.assertEqual(code, 0, err)
        state = State(self.root / "data")
        self.assertEqual(state.counts()["pending"], 175)
        self.assertEqual(state.counts()["baseline"], 0)
        self.assertFalse(list((self.root / "output" / "import").iterdir()))

    def test_skip_backfill_baselines_existing_likes_and_delivers_new_ones(self):
        env = {"SKIP_BACKFILL": "true", "OFFLINE_TEST_MODE": "read"}
        code, _, err = self.cli("sync", env=env)
        self.assertEqual(code, 0, err)
        self.assertFalse(list((self.root / "output" / "import").iterdir()))
        self.assertEqual(State(self.root / "data").baselines["LM"], {AUDIO})
        code, _, err = self.cli("sync", env={"OFFLINE_TEST_MODE": "new_like"})
        self.assertEqual(code, 0, err)
        self.assertEqual(State(self.root / "data").downloaded, {song(1)["videoId"]})

    def test_fresh_short_full_backfill_queues_without_downloading(self):
        code, _, err = self.cli("init", "--backfill", "--allow-short-liked-baseline",
                                env={"OFFLINE_TEST_MODE": "full_short", "SKIP_BACKFILL": "true"})
        self.assertEqual(code, 0, err)
        state = State(self.root / "data")
        self.assertEqual(len(state.jobs), 175)
        self.assertEqual(state.jobs[AUDIO]["status"], "pending")
        self.assertFalse(state.summary(("LM",))["playlists"]["LM"]["baseline_complete"])
        self.assertFalse((self.root / "pushed").exists())
        self.assertEqual((self.root / "data" / "processed.state").read_text(), "")
        self.assertFalse(list((self.root / "output" / "import").iterdir()))

    def test_opt_in_short_liked_initialization_is_forward_only(self):
        code, _, err = self.cli("init", "--allow-short-liked-baseline",
                                env={"OFFLINE_TEST_MODE": "short", "SKIP_BACKFILL": "true"})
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

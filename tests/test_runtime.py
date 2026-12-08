import hashlib
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event, Timer
from unittest.mock import patch

from common import Failure, Interrupted
from runtime import BudgetSpent, Runtime
from source import liked_baseline, playlist_snapshot, snapshot_rows
from test_discovery import song


class PlaylistFixture:
    def __init__(self, pages):
        self.pages = pages
        self.requests = []

    def _send_request(self, endpoint, body):
        self.requests.append((endpoint, body.copy()))
        if "browseId" in body:
            return {"contents": {"twoColumnBrowseResultsRenderer": {"secondaryContents": {
                "sectionListRenderer": {"contents": [{"musicPlaylistShelfRenderer": {
                    "contents": self.pages[0],
                }}]},
            }}}}
        token = body["continuation"]
        return {"onResponseReceivedActions": [{"appendContinuationItemsAction": {
            "continuationItems": self.pages[int(token)],
        }}]}


def renderer(number):
    return {"musicResponsiveListItemRenderer": {"flexColumns": [], "overlay": {
        "musicItemThumbnailOverlayRenderer": {"content": {"musicPlayButtonRenderer": {
            "playNavigationEndpoint": {"watchEndpoint": song(number)},
        }}},
    }}}


def cursor(token):
    return {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": str(token)}}}}


class UpstreamShapeTests(unittest.TestCase):
    def test_A01_A02_raw_lm_full_and_limited_with_bad_continuation(self):
        pages = [[renderer(i) for i in range(0, 70)] + [cursor(1)],
                 [renderer(i) for i in range(70, 140)] + [cursor(2)],
                 [renderer(i) for i in range(140, 175)]]
        fixture = PlaylistFixture(pages)
        full, missing = snapshot_rows(playlist_snapshot(fixture, "LM", None), None)
        self.assertEqual((len(full), missing), (175, 0))
        self.assertEqual([item["videoId"] for item in full], [song(i)["videoId"] for i in range(175)])
        self.assertEqual(fixture.requests[0], ("browse", {"browseId": "VLLM"}))
        fixture.requests.clear()
        recent = playlist_snapshot(fixture, "LM", 100)
        self.assertEqual([item["videoId"] for item in recent], [song(i)["videoId"] for i in range(100)])
        self.assertEqual(len(fixture.requests), 2)
        pages[2] = []
        with self.assertRaisesRegex(Failure, "playlist_continuation_incomplete"):
            playlist_snapshot(fixture, "LM", None)

    def test_short_liked_baseline_accepts_only_a_nonempty_count_shortfall(self):
        fixture = PlaylistFixture([[renderer(0)]])
        with patch("source.playlist_rows", return_value=([song(0)], True)):
            with self.assertRaisesRegex(Failure, "playlist_count_short"):
                playlist_snapshot(fixture, "LM", None)
            with self.assertRaisesRegex(Failure, "playlist_count_short"):
                playlist_snapshot(fixture, "PLfixture", None)
            self.assertEqual(liked_baseline(fixture), ([song(0)], False))
        with patch("source.playlist_rows", return_value=([], True)):
            with self.assertRaisesRegex(Failure, "playlist_count_short"):
                liked_baseline(fixture)
        broken = PlaylistFixture([[renderer(0), cursor(1)], []])
        with self.assertRaisesRegex(Failure, "playlist_continuation_incomplete"):
            liked_baseline(broken)

    def test_A03_raw_empty_and_deleted_row(self):
        self.assertEqual(playlist_snapshot(PlaylistFixture([[]]), "LM", None), [])
        deleted = {"musicResponsiveListItemRenderer": {
            "musicItemRendererDisplayPolicy": "MUSIC_ITEM_RENDERER_DISPLAY_POLICY_GREY_OUT",
            "flexColumns": [{"musicResponsiveListItemFlexColumnRenderer": {"text": {
                "runs": [{"text": "Song deleted"}],
            }}}],
        }}
        rows = playlist_snapshot(PlaylistFixture([[deleted]]), "LM", None)
        self.assertEqual(snapshot_rows(rows, None), ([], 1))

    def test_A30_runtime_ejs_wheel_scripts_match_ytdlp_and_load_offline(self):
        from yt_dlp.extractor.youtube.jsc._builtin.vendor import HASHES
        from yt_dlp_ejs.yt.solver import core, lib

        code = core()
        libraries = lib()
        self.assertEqual(hashlib.sha3_512(code.encode()).hexdigest(), HASHES["yt.solver.core.min.js"])
        self.assertEqual(hashlib.sha3_512(libraries.encode()).hexdigest(), HASHES["yt.solver.lib.min.js"])
        loader = "function require(name) { return (lib?.lib ?? lib)[name]; }"
        script = "\n".join([libraries, loader, code, "console.log(typeof jsc.default);"])
        result = subprocess.run(["deno", "run", "--ext=js", "--no-code-cache", "--no-config",
                                 "--no-remote", "--no-npm", "--cached-only", "--no-lock", "--no-prompt", "-"],
                                input=script, text=True, check=True, capture_output=True, timeout=8)
        self.assertEqual(result.stdout.strip(), "function")


class HardDeadlineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.worker = Path(folder.name) / "worker.py"
        self.worker.write_text("import time\ntime.sleep(30)\n")
        self.stop = Event()
        self.runtime = Runtime(self.stop)

    def test_A32_subprocess_hard_budget(self):
        with patch("runtime.__file__", str(self.worker.with_name("runtime.py"))):
            started = time.monotonic()
            with self.assertRaises(BudgetSpent):
                self.runtime.call("fixture", None, started + 0.2)
            self.assertLess(time.monotonic() - started, 2)

    def test_slow_worker_invokes_progress_during_wait(self):
        response = '{"ok": true, "value": 7}'
        self.worker.write_text(f"import time\ntime.sleep(0.4)\nprint({response!r})\n")
        notices = []
        with patch("runtime.__file__", str(self.worker.with_name("runtime.py"))):
            self.assertEqual(self.runtime.call(
                "fixture", None, time.monotonic() + 5, on_wait=lambda: notices.append(True)
            ), 7)
        self.assertTrue(notices)

    def test_A28_stop_interrupts_bounded_worker(self):
        signal = Timer(0.15, self.stop.set)
        self.addCleanup(signal.cancel)
        signal.start()
        with patch("runtime.__file__", str(self.worker.with_name("runtime.py"))):
            started = time.monotonic()
            with self.assertRaises(Interrupted):
                self.runtime.call("fixture", None, started + 10)
            self.assertLess(time.monotonic() - started, 2)

"""Exercise the actual CLI in a separate process without contacting any service."""
import os
import time
from pathlib import Path

import main
from common import Interrupted
from test_discovery import song
from test_service import AUDIO, FixtureAdapter

ROOT = Path(os.environ["OFFLINE_TEST_ROOT"])
MODE = os.environ.get("OFFLINE_TEST_MODE")


class OfflineAdapter(FixtureAdapter):
    def __init__(self, stop):
        super().__init__(ROOT / "output" / "import")
        self.stop = stop
        if MODE in {"read", "processing"}:
            self.playlists["LM"] = [{"videoId": AUDIO}]

    def preflight(self, deadline):
        if MODE == "lock":
            (ROOT / "ready").touch()
            while not (ROOT / "unblock").exists() and time.monotonic() < deadline:
                time.sleep(0.01)

    def liked_baseline(self, deadline):
        if MODE == "full_short":
            return [{"videoId": AUDIO}] + [song(index) for index in range(174)], False
        return [{"videoId": AUDIO}], False

    def acquire(self, track, job, deadline, *, on_wait=None):
        if MODE == "processing":
            (job / "artifact.m4a").write_bytes(b"incomplete fixture")
            (ROOT / "processing").touch()
            self.stop.wait(10)
            raise Interrupted
        return super().acquire(track, job, deadline, on_wait=on_wait)

    def push(self, up, message, elapsed, deadline):
        with (ROOT / "pushed").open("a") as stream:
            stream.write("up\n" if up else "down\n")


original = main.cycle


def cycle(*args):
    result = original(*args)
    (ROOT / "cycle_ready_to_sleep").touch()
    return result


main.cycle = cycle
main.Runtime = OfflineAdapter
raise SystemExit(main.main())

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from threading import Event
from typing import Any

from catalog import Track
from common import Failure, Interrupted
from media import MediaInfo
from source import PlaylistScan, Row


class BudgetSpent(Exception):
    pass


class Runtime:
    """Run blocking upstream calls in one disposable child at a time."""

    def __init__(self, stop: Event, *, media_limit: int = 105) -> None:
        self.stop = stop
        self.media_limit = media_limit

    def call(self, operation: str, payload: Any, deadline: float, limit: float = 105,
             *, terminal: bool = False, on_wait: Callable[[], None] | None = None) -> Any:
        started = time.monotonic()
        end = min(started + limit, deadline)
        if not terminal and self.stop.is_set():
            raise Interrupted
        if end <= started:
            raise BudgetSpent
        worker = Path(__file__).with_name("worker.py")
        with subprocess.Popen(
            [sys.executable, str(worker), operation], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        ) as child:
            request = json.dumps(payload).encode()
            try:
                while True:
                    if not terminal and self.stop.is_set():
                        raise Interrupted
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        if end == deadline:
                            raise BudgetSpent
                        raise Failure(f"{operation}_timeout")
                    try:
                        stdout, _ = child.communicate(request, timeout=min(remaining, 0.2))
                        break
                    except subprocess.TimeoutExpired:
                        request = None
                        if on_wait is not None and not self.stop.is_set():
                            on_wait()
            finally:
                if child.returncode is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.communicate()
        try:
            message = json.loads(stdout)
            if child.returncode != 0 or not isinstance(message, dict):
                raise ValueError
            if not message["ok"]:
                raise Failure(message["code"], blocked=message["blocked"], defer=message["defer"])
            return message["value"]
        except (ValueError, KeyError, TypeError):
            raise Failure(f"{operation}_worker_failed") from None

    def preflight(self, deadline: float) -> None:
        self.call("dependencies", None, deadline, 15)

    def snapshot(self, playlist: str, limit: int | None, deadline: float):
        return self.call("snapshot", [playlist, limit], deadline)

    def scan_playlist(self, playlist: str, deadline: float, *, cached: Row | None = None) -> PlaylistScan:
        return PlaylistScan(**self.call("playlist_scan", [playlist, cached], deadline))

    def resolve(self, row: dict, deadline: float, *, approved: bool = False) -> tuple[Track | None, str]:
        resolved, category = self.call("catalog", [row, approved], deadline, 40)
        return Track(**resolved) if resolved is not None else None, category

    def existing(self, identifier: str, names: list[str], deadline: float) -> str | None:
        return self.call("existing", [identifier, names], deadline)

    def acquire(self, track: Track, job: Path, deadline: float,
                *, on_wait: Callable[[], None] | None = None) -> tuple[Path, MediaInfo]:
        name, audio = self.call("media", [asdict(track), str(job)], deadline, self.media_limit, on_wait=on_wait)
        return job / name, MediaInfo(**audio)

    def push(self, up: bool, message: str, elapsed: int, deadline: float) -> None:
        self.call("health", [up, message, elapsed], deadline, 8, terminal=True)

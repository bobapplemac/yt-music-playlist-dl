import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkdtemp
from threading import Event
from typing import Protocol

import fcntl

from catalog import Track
from common import Busy, Failure, Interrupted
from config import Config, private
from delivery import Delivery, validate_output
from media import filename
from runtime import BudgetSpent
from source import Row, snapshot_rows
from state import State

LOG = logging.getLogger(__name__)


class Adapter(Protocol):
    def preflight(self, deadline: float) -> None: ...
    def snapshot(self, playlist: str, limit: int | None, deadline: float) -> list[Row]: ...
    def liked_baseline(self, deadline: float) -> tuple[list[Row], bool]: ...
    def resolve(self, row: Row, deadline: float, *, approved: bool = False,
                trusted: bool = False) -> Track | None: ...
    def acquire(self, track: Track, job: Path, deadline: float,
                *, on_wait: Callable[[], None] | None = None) -> tuple[Path, str, int | None]: ...
    def push(self, up: bool, message: str, elapsed: int, deadline: float) -> None: ...


@contextmanager
def worker_lock(config: Config) -> Iterator[None]:
    path = config.data / "worker.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        private(path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy from None
        yield
    finally:
        os.close(fd)


def discover(config: Config, state: State, adapter: Adapter, deadline: float, stop: Event,
             *, initialize: bool = False, dry: bool = False, allow_short_liked: bool = False) -> tuple[bool, bool]:
    """Return success and whether catalog requests should be deferred this cycle."""
    success = True
    for playlist in config.playlists:
        initialized = state.initialized(playlist)
        if initialize and initialized:
            continue
        limit = config.liked_limit if initialized and playlist == "LM" else None
        if stop.is_set():
            return False, True
        try:
            complete = True
            if initialize and allow_short_liked and playlist == "LM":
                raw, complete = adapter.liked_baseline(deadline)
            else:
                raw = adapter.snapshot(playlist, limit, deadline)
            rows, unavailable = snapshot_rows(raw, limit)
            if dry:
                action = "eligible" if initialized or config.backfill else "baseline"
                unseen = state.unseen(playlist, rows)
                print(json.dumps({"playlist": playlist, "action": action, "video_ids": [
                    row["videoId"] for row in unseen
                ], "unavailable": unavailable}))
            else:
                count = state.snapshot(playlist, rows, backfill=config.backfill and not initialize,
                                       complete=complete)
                if not complete:
                    LOG.warning("playlist=LM reason=operator_accepted_short_baseline")
                LOG.info("playlist=%s observed=%d unavailable=%d eligible_observations=%d",
                         playlist, len(rows), unavailable, count)
        except Failure as error:
            LOG.error("playlist=%s reason=%s", playlist, error.code)
            success = False
            if error.defer == "playlist":
                return False, True
        except (BudgetSpent, Interrupted):
            LOG.error("playlist=%s reason=snapshot_interrupted_or_cycle_budget", playlist)
            return False, True
    return success, False


def retry(config: Config, state: State, row, error: Failure) -> None:
    attempts = row["attempts"] + 1
    cap = config.max_attempts != 0 and attempts >= config.max_attempts
    status = "blocked" if error.blocked or cap else "retry"
    delay = min(config.retry_max, config.retry_initial * 2 ** min(attempts - 1, 31))
    state.transition(row["original_id"], status, attempts=1, delay=delay, code=error.code)
    LOG.error("track=%s disposition=%s attempt=%d reason=%s", row["original_id"], status, attempts, error.code)


def process_jobs(config: Config, state: State, delivery: Delivery, adapter: Adapter,
                 deadline: float, stop: Event, progress: Callable[[], None] | None) -> bool:
    for queued in state.due():
        if stop.is_set() or time.monotonic() >= deadline:
            break
        if progress is not None:
            progress()
        identifier = queued["original_id"]
        row = state.track(identifier)
        if row["status"] not in {"pending", "retry"}:
            continue
        if row["canonical_id"] and delivery.row(row["canonical_id"]):
            continue  # Any prepared journal was handled by recovery for this cycle.
        try:
            trusted = config.trust_liked and "LM" in config.playlists and state.liked_as_new(identifier)
            track = adapter.resolve(json.loads(row["evidence"]), deadline,
                                    approved=row["approved_video_at"] is not None, trusted=trusted)
            if track is None:
                state.transition(identifier, "ignored_non_music", code="confirmed_nonmusic")
                LOG.info("track=%s disposition=ignored_non_music", identifier)
                continue
            if state.associate(identifier, track.canonical) != "pending":
                continue
            if stop.is_set():
                break
            folder = Path(mkdtemp(prefix=".ytm-job-", dir=config.staging))
            artifact, codec, bitrate = adapter.acquire(track, folder, deadline, on_wait=progress)
            if stop.is_set() or time.monotonic() >= deadline:
                break
            delivery.prepare(track.canonical, artifact, filename(track, artifact.suffix))
            LOG.info("track=%s codec=%s bitrate=%s disposition=prepared",
                     identifier, codec, bitrate if bitrate else "unknown")
            if not stop.is_set() and time.monotonic() < deadline:
                delivery.publish(delivery.row(track.canonical))
        except (BudgetSpent, Interrupted):
            break
        except Failure as error:
            resolved = state.track(identifier)["canonical_id"]
            if resolved and delivery.row(resolved):
                LOG.error("track=%s reason=%s", identifier, error.code)
            else:
                retry(config, state, row, error)
            if error.defer:
                return False
        except OSError:
            resolved = state.track(identifier)["canonical_id"]
            if resolved and delivery.row(resolved):
                LOG.error("track=%s reason=delivery_io_failure", identifier)
            else:
                retry(config, state, row, Failure("artifact_io_failure"))
    return not stop.is_set()


def health_summary(state: State, success: bool) -> tuple[bool, str]:
    try:
        counts = state.counts()
        clear = not any(counts[status] for status in ("retry", "blocked", "uncertain_delivery"))
        return success and clear, " ".join(f"{key}={value}" for key, value in counts.items())
    except sqlite3.Error:
        return False, "state_unavailable"


def terminal(config: Config, adapter: Adapter, success: bool, message: str, start: float, deadline: float) -> str:
    if not config.kuma_enabled:
        return "disabled"
    try:
        adapter.push(success, message, round((time.monotonic() - start) * 1000), deadline)
        return "sent"
    except (Failure, BudgetSpent, Interrupted, OSError):
        LOG.error("kuma_push_failed")
        return "failed"


def cycle(config: Config, state: State, adapter: Adapter, stop: Event) -> int:
    start = time.monotonic()
    deadline = start + config.budget
    work_deadline = deadline - min(9, config.budget * 0.2) if config.kuma_enabled else deadline

    def ready() -> bool:
        return not stop.is_set() and time.monotonic() < work_deadline

    success = False
    next_progress = start + config.kuma_progress_interval
    discovered = recovered = False

    def progress() -> None:
        nonlocal next_progress
        now = time.monotonic()
        if now < next_progress or not ready() or work_deadline - now < 1:
            return
        next_progress = now + config.kuma_progress_interval
        up, counts = health_summary(state, recovered and discovered)
        try:
            adapter.push(up, "in_progress " + counts, round((now - start) * 1000), work_deadline)
        except (Failure, BudgetSpent, Interrupted, OSError):
            LOG.warning("kuma_progress_push_failed")
        else:
            LOG.info("cycle_progress=%s push=sent %s", "UP" if up else "DOWN", counts)

    notify = progress if config.kuma_enabled and config.kuma_progress_interval else None
    try:
        validate_output(config)
        delivery = Delivery(config, state)
        recovered = delivery.recover(ready)
        adapter.preflight(work_deadline)
        discovered, deferred = discover(config, state, adapter, work_deadline, stop)
        processed = not deferred and process_jobs(config, state, delivery, adapter, work_deadline, stop, notify)
        delivery.cleanup(ready)
        success = recovered and discovered and processed
    except Failure as error:
        LOG.error("cycle reason=%s", error.code)
    except (BudgetSpent, Interrupted):
        LOG.error("cycle reason=interrupted_or_cycle_budget")
    except (OSError, sqlite3.Error):
        LOG.error("cycle reason=local_io_error")
    success, message = health_summary(state, success)
    outcome = "UP" if success else "DOWN"
    sent = terminal(config, adapter, success, message, start, deadline)
    LOG.info("cycle=%s push=%s %s", outcome, sent, message)
    try:
        state.health(outcome, sent)
    except sqlite3.Error:
        LOG.error("health_state_write_failed")
        return 1
    return 0 if success and sent != "failed" else 1

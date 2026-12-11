import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import chain
from pathlib import Path
from tempfile import mkdtemp
from threading import Event
from typing import Protocol

import fcntl

from catalog import Track
from common import Busy, Failure, Interrupted
from config import Config, private
from delivery import cleanup, publish, validate_output, watch_files
from media import MediaInfo, filename
from runtime import BudgetSpent
from source import PlaylistScan, Row, snapshot_rows
from state import State
from tagging import ALBUM_SOURCE

LOG = logging.getLogger(__name__)


class Adapter(Protocol):
    def preflight(self, deadline: float) -> None: ...
    def snapshot(self, playlist: str, limit: int | None, deadline: float) -> list[Row]: ...
    def scan_playlist(self, playlist: str, deadline: float, *, cached: Row | None = None) -> PlaylistScan: ...
    def resolve(self, row: Row, deadline: float, *, approved: bool = False) -> tuple[Track | None, str]: ...
    def existing(self, identifier: str, names: list[str], deadline: float) -> str | None: ...
    def acquire(self, track: Track, job: Path, deadline: float,
                *, on_wait: Callable[[], None] | None = None) -> tuple[Path, MediaInfo]: ...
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
             *, initialize: bool = False, dry: bool = False, allow_short_liked: bool = False,
             initialize_backfill: bool = False) -> tuple[bool, bool]:
    """Return success and whether catalog requests should be deferred this cycle."""
    success = True
    backfill = initialize_backfill or not config.skip_backfill
    for playlist in config.playlists:
        initialized = state.initialized(playlist)
        if initialize and initialized:
            continue
        if stop.is_set():
            return False, True
        try:
            cached = None if dry else state.scan_checkpoint(playlist, config.full_sweep_interval)
            scan = adapter.scan_playlist(playlist, deadline, cached=cached)
            complete = scan.complete
            rows, unavailable = snapshot_rows(scan.rows, None)
            if dry:
                action = "eligible" if initialized or backfill else "baseline"
                unseen = state.unseen(playlist, rows)
                print(json.dumps({"playlist": playlist, "action": action, "video_ids": [
                    row["videoId"] for row in unseen
                ], "unavailable": unavailable, "scan_complete": complete}))
            else:
                count = state.snapshot(playlist, rows, backfill=backfill, complete=complete, scan=scan)
                LOG.info("playlist=%s scope=%s observed=%d unavailable=%d eligible_observations=%d",
                         playlist, "first_page" if complete is None else "full", len(rows), unavailable, count)
            if complete is False:
                reason = "short_poll_snapshot" if initialized else "short_initial_snapshot"
                LOG.warning("playlist=%s reason=%s returned=%d reported=%s",
                            playlist, reason, len(scan.rows), scan.reported_count)
                if (initialize or dry) and not allow_short_liked:
                    success = False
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


def delivery_comment(track: Track, audio: MediaInfo, name: str) -> str:
    title = " - ".join(filter(None, (" & ".join(track.artists), track.title)))
    fields = [title]
    if track.album:
        fields.append(f"album={track.album}")
    if track.album_artists and track.album_artists != track.artists:
        fields.append(f"album_artist={' & '.join(track.album_artists)}")
    if track.local_single_album:
        fields.append(f"album_source={ALBUM_SOURCE}")
    if track.date:
        fields.append(f"year={track.date}")
    if track.track:
        number = f"{track.track}/{track.track_total}" if track.track_total else str(track.track)
        fields.append(f"track={number}")
    elif track.track_total:
        fields.append(f"track_total={track.track_total}")

    fields.extend((f"duration={audio.duration:.1f}s", f"codec={audio.codec}"))
    if audio.bitrate:
        fields.append(f"bitrate≈{round(audio.bitrate / 1000)} kb/s")
    fields.append("audio=transcoded" if audio.transcoded else "audio=preserved")
    cover = f"{audio.cover_width}x{audio.cover_height}" if audio.cover_width else "none"
    delivered_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    fields.extend((f"cover={cover}", f"delivered_at={delivered_at}", f"file={name}"))
    return " | ".join(field.replace("\\", "\\\\").replace("|", "\\|") for field in fields)


def process_jobs(config: Config, state: State, adapter: Adapter,
                 deadline: float, stop: Event, progress: Callable[[], None] | None) -> bool:
    files = watch_files(config.incoming)

    def existing_comment(canonical: str) -> str | None:
        if canonical in state.downloaded:
            return ""
        names = files.get(canonical)
        if names and (name := adapter.existing(canonical, names, deadline)):
            return f"matched_existing | file={name}"
        return None

    conflicts = [job for job in state.jobs.values()
                 if job["status"] == "blocked" and job["last_error_code"] == "delivery_destination_conflict"]
    for job in chain(conflicts, state.due()):
        if stop.is_set() or time.monotonic() >= deadline:
            break
        identifier = job["original_id"]
        if identifier not in state.jobs:
            continue
        if progress is not None:
            progress()
        blocked = job["status"] == "blocked"
        canonical = (job["canonical_id"] or identifier) if blocked else identifier
        try:
            if blocked:
                description = existing_comment(canonical)
            else:
                track, category = adapter.resolve(job["evidence"], deadline, approved=job["approved"])
                description = None
                if track is not None:
                    canonical = job["canonical_id"] = track.canonical
                    description = existing_comment(canonical)
                if track is not None and description is None:
                    if stop.is_set():
                        break
                    folder = Path(mkdtemp(prefix=".ytm-job-", dir=config.staging))
                    artifact, audio = adapter.acquire(track, folder, deadline, on_wait=progress)
                    if stop.is_set() or time.monotonic() >= deadline:
                        break
                    name = filename(track, artifact.suffix)
                    publish(config, track.canonical, artifact, name)
                    description = delivery_comment(track, audio, name)
                    LOG.info("track=%s codec=%s bitrate=%s disposition=delivered",
                             identifier, audio.codec, audio.bitrate or "unknown")
        except (BudgetSpent, Interrupted):
            break
        except Failure as error:
            if not blocked:
                retry(config, state, job, error)
            if error.defer:
                return False
            continue
        except OSError:
            if not blocked:
                retry(config, state, job, Failure("artifact_io_failure"))
            continue

        if description is not None:
            state.complete(identifier, canonical, description)
            if description.startswith("matched_existing |"):
                LOG.info("track=%s disposition=matched_existing", identifier)
        elif not blocked:
            state.exclude(identifier, category)
            LOG.info("track=%s disposition=excluded category=%s", identifier, category)
    return not stop.is_set()


def health_summary(state: State, success: bool) -> tuple[bool, str]:
    counts = state.counts()
    clear = not any(counts[status] for status in ("retry", "blocked"))
    return success and clear, " ".join(f"{key}={value}" for key, value in counts.items())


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
    discovered = False

    def progress() -> None:
        nonlocal next_progress
        now = time.monotonic()
        if now < next_progress or not ready() or work_deadline - now < 1:
            return
        next_progress = now + config.kuma_progress_interval
        up, counts = health_summary(state, discovered)
        try:
            adapter.push(up, "in_progress " + counts, round((now - start) * 1000), work_deadline)
        except (Failure, BudgetSpent, Interrupted, OSError):
            LOG.warning("kuma_progress_push_failed")
        else:
            LOG.info("cycle_progress=%s push=sent %s", "UP" if up else "DOWN", counts)

    notify = progress if config.kuma_enabled and config.kuma_progress_interval else None
    try:
        validate_output(config)
        cleanup(config, ready)
        adapter.preflight(work_deadline)
        discovered, deferred = discover(config, state, adapter, work_deadline, stop)
        processed = not deferred and process_jobs(config, state, adapter, work_deadline, stop, notify)
        cleanup(config, ready)
        success = discovered and processed
    except Failure as error:
        LOG.error("cycle reason=%s", error.code)
    except (BudgetSpent, Interrupted):
        LOG.error("cycle reason=interrupted_or_cycle_budget")
    except OSError:
        LOG.error("cycle reason=local_io_error")
    success, message = health_summary(state, success)
    outcome = "UP" if success else "DOWN"
    sent = terminal(config, adapter, success, message, start, deadline)
    LOG.info("cycle=%s push=%s %s", outcome, sent, message)
    try:
        state.health(outcome, sent)
    except OSError:
        LOG.error("health_state_write_failed")
        return 1
    return 0 if success and sent != "failed" else 1

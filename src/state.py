import json
import math
import os
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from catalog import label
from common import Failure, utc, video_id
from config import private
from source import VIDEO_TYPES, PlaylistScan, ordered_video_ids

REVIEWABLE = {"unsupported_catalog_type", "omv_no_confident_match"}
STATUSES = ("pending", "retry", "blocked", "ignored_non_music", "skipped")
ATTENTION = {"retry", "blocked"}
PLAYLIST_FILENAME = re.compile(r"[A-Za-z0-9_-]{1,120}")


def sync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def read_state(path: Path) -> str:
    try:
        path.lstat()
    except FileNotFoundError:
        return ""
    private(path)
    return path.read_text(encoding="utf-8")


def replace_state(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".ytm-state-",
                            delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


class State:
    """Loaded under the worker lock for writes."""

    def __init__(self, data: Path, included: frozenset[str] = frozenset(VIDEO_TYPES)) -> None:
        self.processed_path = data / "processed.state"
        self.queue_path = data / "queue.state"
        self.playlist_dir = data / "playlists"
        self.health_path = data / "health.json"
        self.included = included
        self.downloaded: set[str] = set()
        self.baselines: dict[str, set[str]] = {}
        self.excluded: dict[str, str] = {}
        self.ignored: dict[str, str] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.playlists: dict[str, dict[str, Any]] = {}
        self.dirty_playlists: set[str] = set()
        self.last_health: dict[str, Any] | None = None
        self.health_dirty = False
        if (data / "state.db").exists() or (data / "state.db").is_symlink():
            raise Failure("archive_legacy_state_db_before_starting")
        try:
            legacy = data / "downloaded.state"
            migrated = self.processed_path.exists() or self.processed_path.is_symlink()
            self.processed_text = read_state(self.processed_path if migrated else legacy)
            self.processed_dirty = not migrated and (legacy.exists() or legacy.is_symlink())
            for line in self.processed_text.splitlines():
                key, _, raw_comment = line.partition("#")
                identifier = key.strip()
                if identifier:
                    if not video_id(identifier):
                        raise ValueError
                    action = raw_comment.strip().split(" | ", 1)[0]
                    if action.startswith("baseline="):
                        playlist = action.removeprefix("baseline=")
                        if not playlist or any(character.isspace() for character in playlist):
                            raise ValueError
                        self.baselines.setdefault(playlist, set()).add(identifier)
                    elif action.startswith("excluded="):
                        category = action.removeprefix("excluded=")
                        if category not in VIDEO_TYPES:
                            raise ValueError
                        self.excluded[identifier] = category
                    elif action in {"skipped", "ignored_non_music"}:
                        self.ignored[identifier] = action
                    else:
                        self.downloaded.add(identifier)
            if self.playlist_dir.exists() or self.playlist_dir.is_symlink():
                private(self.playlist_dir, directory=True)
                for path in self.playlist_dir.glob("*.json"):
                    self.load_playlist(path.stem, json.loads(read_state(path)))

            if self.health_path.exists() or self.health_path.is_symlink():
                self.last_health = json.loads(read_state(self.health_path))
            legacy_queue = read_state(data / "pending.state").splitlines()
            for line in legacy_queue:
                if line.startswith("# playlist "):
                    playlist = json.loads(line.removeprefix("# playlist "))
                    identifier = playlist.pop("id")
                    if identifier in self.playlists:
                        continue
                    baseline = playlist.pop("baseline", [])
                    if not isinstance(baseline, list) or not all(map(video_id, baseline)):
                        raise ValueError
                    self.load_playlist(identifier, playlist)
                    self.add_baseline(identifier, {video: {} for video in baseline})
                    self.dirty_playlists.add(identifier)
                elif line.startswith("# health ") and self.last_health is None:
                    self.last_health = json.loads(line.removeprefix("# health "))
                    self.health_dirty = True
            queue = (read_state(self.queue_path).splitlines()
                     if self.queue_path.exists() or self.queue_path.is_symlink() else legacy_queue)
            for line in queue:
                if line.strip() and not line.lstrip().startswith("#"):
                    job = json.loads(line)
                    identifier = job["original_id"]
                    if (not video_id(identifier) or identifier in self.jobs or
                            job["evidence"]["videoId"] != identifier or job["status"] not in STATUSES
                            or type(job["attempts"]) is not int or job["attempts"] < 0
                            or not math.isfinite(job["next_attempt_at"])
                            or (job.get("canonical_id") is not None and not video_id(job["canonical_id"]))):
                        raise ValueError
                    if job["status"] in {"skipped", "ignored_non_music"}:
                        if identifier not in self.downloaded:
                            self.record_ignore(job, job["status"])
                    elif not self.settled(identifier):
                        job.pop("liked", None)
                        self.jobs[identifier] = job
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            raise Failure("invalid_text_state") from None

    def load_playlist(self, identifier: str, playlist: dict[str, Any]) -> None:
        if (not PLAYLIST_FILENAME.fullmatch(identifier) or type(playlist["baseline_complete"]) is not bool
                or not all(math.isfinite(playlist.get(key, 0)) for key in
                           ("initialized_at", "last_success_at", "last_scan_at", "last_full_scan_at"))):
            raise ValueError
        count = playlist.get("reported_count")
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError
        for key in ("first_page_ids", "full_scan_ids", "added_since_full_scan"):
            ids = playlist.get(key, [])
            if not isinstance(ids, list) or not all(map(video_id, ids)):
                raise ValueError
        self.playlists[identifier] = playlist

    def append_processed(self, records: dict[str, str]) -> None:
        if records:
            if self.processed_text and not self.processed_text.endswith("\n"):
                self.processed_text += "\n"
            self.processed_text += "".join(f"{identifier} # {label(comment, limit=len(comment))}\n"
                                           for identifier, comment in records.items())
            self.processed_dirty = True

    def add_baseline(self, playlist: str, rows: dict[str, dict[str, Any]]) -> None:
        baseline = self.baselines.setdefault(playlist, set())
        entries = {}
        for identifier, row in rows.items():
            if identifier not in baseline:
                title = label(row.get("title"))
                entries[identifier] = f"baseline={playlist} | {title}" if title else f"baseline={playlist}"
        baseline.update(entries)
        self.append_processed(entries)

    def settled(self, identifier: str) -> bool:
        return (identifier in self.downloaded or identifier in self.ignored
                or (identifier in self.excluded and self.excluded[identifier] not in self.included))

    def save_queue(self) -> None:
        if self.processed_dirty:
            replace_state(self.processed_path, self.processed_text)
            self.processed_dirty = False
        lines = ["# yt-music-playlist-dl work queue"]
        lines.extend(json.dumps(job) for job in self.jobs.values())
        # The queue and history must reach disk before a scan checkpoint advances.
        replace_state(self.queue_path, "\n".join(lines) + "\n")
        if self.dirty_playlists:
            if not self.playlist_dir.exists():
                self.playlist_dir.mkdir(mode=0o700)
                sync_directory(self.playlist_dir.parent)
            for identifier in sorted(self.dirty_playlists):
                replace_state(self.playlist_dir / (identifier + ".json"),
                              json.dumps(self.playlists[identifier], indent=2) + "\n")
            self.dirty_playlists.clear()
        if self.health_dirty:
            replace_state(self.health_path, json.dumps(self.last_health, indent=2) + "\n")
            self.health_dirty = False

    def initialized(self, playlist: str) -> bool:
        return playlist in self.playlists

    def scan_checkpoint(self, playlist: str, interval: int) -> dict[str, Any] | None:
        record = self.playlists.get(playlist, {})
        age = time.time() - record.get("last_full_scan_at", 0)
        return record if "full_scan_ids" in record and 0 <= age < interval else None

    def unseen(self, playlist: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        baseline = self.baselines.get(playlist, set())
        return [row for row in rows if row["videoId"] not in baseline
                and not self.settled(row["videoId"]) and row["videoId"] not in self.jobs]

    def enqueue(self, row: dict[str, Any]) -> None:
        identifier = row["videoId"]
        self.jobs[identifier] = {
            "original_id": identifier, "canonical_id": None, "status": "pending",
            "attempts": 0, "next_attempt_at": 0, "last_error_code": None,
            "evidence": row, "approved": False,
        }

    def snapshot(self, playlist: str, rows: list[dict[str, Any]], *, backfill: bool,
                 complete: bool | None = True, scan: PlaylistScan | None = None) -> int:
        if not PLAYLIST_FILENAME.fullmatch(playlist):
            raise Failure("invalid_playlist_state_id")
        if not all(video_id(row.get("videoId")) for row in rows):
            raise Failure("playlist_row_id")
        initialized = self.initialized(playlist)
        if (complete is False and (playlist != "LM" or not rows)) or (complete is None and not initialized):
            raise Failure("short_snapshot_not_allowed")
        queue = initialized or backfill
        fresh = self.unseen("" if backfill and not initialized else playlist, rows)
        now = time.time()
        record = self.playlists.setdefault(playlist, {
            "initialized_at": now, "last_success_at": 0, "baseline_complete": complete,
        })
        if not initialized:
            self.processed_dirty = True
            if not queue:
                self.add_baseline(playlist, {row["videoId"]: row for row in rows})
        record["last_scan_at"] = now
        if scan is not None:
            if complete is None:
                old_count = record.get("reported_count")
                if scan.reported_count is None or type(old_count) is not int or scan.reported_count < old_count:
                    raise Failure("playlist_checkpoint_mismatch")
                added = scan.reported_count - old_count
                record.setdefault("added_since_full_scan", []).extend(scan.first_page_ids[:added])
            else:
                record["full_scan_ids"] = ordered_video_ids(scan.rows)
                record["added_since_full_scan"] = []
            record.update(first_page_ids=scan.first_page_ids, reported_count=scan.reported_count)
        if complete is not None:
            record.update(last_full_scan_at=now, last_full_scan_complete=complete)
        if complete is True:
            record["last_success_at"] = now
        if queue:
            for row in fresh:
                self.enqueue(row)
            for row in rows:
                identifier = row["videoId"]
                current = self.jobs.get(identifier)
                if current and current["status"] in {"pending", "retry"}:
                    current["evidence"].update({key: value for key, value in row.items() if value is not None})
        self.dirty_playlists.add(playlist)
        self.save_queue()
        return len(fresh) if queue else 0

    def backfill_liked(self, rows: list[dict[str, Any]], limit: int) -> tuple[int, int]:
        baseline = self.baselines.get("LM", set())
        selected = [row for row in rows if row["videoId"] in baseline][:limit]
        queued = [row for row in selected if not self.settled(row["videoId"])
                  and row["videoId"] not in self.jobs]
        for row in queued:
            self.enqueue(row)
        self.save_queue()
        return len(selected), len(queued)

    def due(self) -> list[dict[str, Any]]:
        now = time.time()
        return [job for job in self.jobs.values()
                if job["status"] in {"pending", "retry"} and job["next_attempt_at"] <= now]

    def transition(self, identifier: str, status: str, *, attempts: int = 0,
                   delay: int = 0, code: str | None = None) -> None:
        job = self.jobs[identifier]
        job.update(status=status, attempts=job["attempts"] + attempts,
                   next_attempt_at=time.time() + delay, last_error_code=code)
        self.save_queue()

    def complete(self, original: str, canonical: str, description: str) -> None:
        # Record the canonical ID and its original alias before removing the queue entry.
        if not video_id(canonical) or not video_id(original):
            raise Failure("invalid_downloaded_id")
        records = {}
        if canonical not in self.downloaded:
            records[canonical] = description
        if original != canonical and original not in self.downloaded:
            records[original] = f"alias_of={canonical}"
        self.append_processed(records)
        self.downloaded.update((original, canonical))
        self.jobs.pop(original, None)
        self.jobs.pop(canonical, None)
        self.save_queue()

    def exclude(self, identifier: str, category: str) -> None:
        job = self.jobs.pop(identifier)
        self.excluded[identifier] = category
        self.append_processed({identifier: f"excluded={category} | {label(job['evidence'].get('title'))}"})
        self.save_queue()

    def record_ignore(self, job: dict[str, Any], status: str) -> None:
        identifier = job["original_id"]
        if identifier not in self.ignored:
            self.ignored[identifier] = status
            details = " | ".join(filter(None, (status, job["last_error_code"], label(job["evidence"].get("title")))))
            self.append_processed({identifier: details})

    def review(self, identifiers: list[str], *, approve: bool) -> int:
        changed = []
        action = "approval" if approve else "skip"
        for identifier in dict.fromkeys(identifiers):
            job = self.jobs.get(identifier)
            if (approve and job and job["approved"]) or (not approve and self.ignored.get(identifier) == "skipped"):
                continue
            if not job or job["status"] != "blocked" or job["last_error_code"] not in REVIEWABLE:
                raise Failure(f"video_not_eligible_for_{action}")
            changed.append(job)
        for job in changed:
            if approve:
                job.update(approved=True, status="pending", next_attempt_at=0, last_error_code=None)
            else:
                self.record_ignore(job, "skipped")
                del self.jobs[job["original_id"]]
        self.save_queue()
        return len(changed)

    def reconcile(self, identifier: str, *, mark: bool) -> None:
        jobs = [job for job in self.jobs.values() if job["status"] in ATTENTION and
                identifier in (job["original_id"], job["canonical_id"])]
        if not jobs:
            raise Failure("delivery_not_reconcilable")
        for job in jobs:
            if mark:
                self.complete(job["original_id"], job["canonical_id"] or job["original_id"],
                              label(job["evidence"].get("title")))
            else:
                job.update(status="pending", attempts=0, next_attempt_at=0, last_error_code=None)
        if not mark:
            self.save_queue()

    def counts(self) -> dict[str, int]:
        result = dict.fromkeys(STATUSES, 0)
        result["delivered"] = len(self.downloaded)
        result["baseline"] = sum(map(len, self.baselines.values()))
        result["excluded"] = sum(identifier not in self.downloaded and identifier not in self.ignored
                                 for identifier in self.excluded)
        for status in self.ignored.values():
            result[status] += 1
        for job in self.jobs.values():
            result[job["status"]] += 1
        return result

    def summary(self, configured: tuple[str, ...]) -> dict[str, Any]:
        playlists = {}
        for identifier in dict.fromkeys((*configured, *self.playlists)):
            info = self.playlists.get(identifier, {})
            playlists[identifier] = {
                "initialized_at": utc(info.get("initialized_at")),
                "last_success_at": utc(info.get("last_success_at") or None),
                "baseline_complete": info.get("baseline_complete"),
                "last_scan_at": utc(info.get("last_scan_at")),
                "last_full_scan_at": utc(info.get("last_full_scan_at")),
                "last_full_scan_complete": info.get("last_full_scan_complete"),
            }
        return {
            "playlists": playlists, "tracks": self.counts(), "last_health": self.last_health,
            "attention": [{key: job[key] for key in ("original_id", "canonical_id", "status", "last_error_code")}
                          for job in self.jobs.values() if job["status"] in ATTENTION][:100],
        }

    def health(self, outcome: str, push: str) -> None:
        self.last_health = {"outcome": outcome, "push": push, "at": utc(time.time())}
        self.health_dirty = True
        self.save_queue()

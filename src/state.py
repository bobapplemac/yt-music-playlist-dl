import json
import math
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from catalog import label
from common import Failure, utc, video_id
from config import private

REVIEWABLE = {"unsupported_catalog_type", "omv_no_confident_match"}
STATUSES = ("pending", "retry", "blocked", "ignored_non_music", "skipped")
ATTENTION = {"retry", "blocked"}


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
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


class State:
    """Loaded under the worker lock for writes. Both files can be read without a lock."""

    def __init__(self, data: Path) -> None:
        self.downloaded_path = data / "downloaded.state"
        self.pending_path = data / "pending.state"
        self.downloaded: set[str] = set()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.playlists: dict[str, dict[str, Any]] = {}
        self.last_health: dict[str, Any] | None = None
        if (data / "state.db").exists() or (data / "state.db").is_symlink():
            raise Failure("archive_legacy_state_db_before_starting")
        try:
            self.downloaded_text = read_state(self.downloaded_path)
            for line in self.downloaded_text.splitlines():
                identifier = line.partition("#")[0].strip()
                if identifier:
                    if not video_id(identifier):
                        raise ValueError
                    self.downloaded.add(identifier)
            for line in read_state(self.pending_path).splitlines():
                if line.startswith("# playlist "):
                    playlist = json.loads(line.removeprefix("# playlist "))
                    identifier = playlist.pop("id")
                    baseline = playlist["baseline"]
                    if (not isinstance(identifier, str) or identifier in self.playlists
                            or not isinstance(baseline, list) or not all(map(video_id, baseline))
                            or type(playlist["baseline_complete"]) is not bool
                            or not math.isfinite(playlist["initialized_at"])
                            or not math.isfinite(playlist["last_success_at"])):
                        raise ValueError
                    playlist["baseline"] = set(baseline)
                    self.playlists[identifier] = playlist
                elif line.startswith("# health "):
                    self.last_health = json.loads(line.removeprefix("# health "))
                elif line.strip() and not line.lstrip().startswith("#"):
                    job = json.loads(line)
                    identifier = job["original_id"]
                    if (not video_id(identifier) or identifier in self.jobs or
                            job["evidence"]["videoId"] != identifier or job["status"] not in STATUSES
                            or type(job["attempts"]) is not int or job["attempts"] < 0
                            or not math.isfinite(job["next_attempt_at"])
                            or (job.get("canonical_id") is not None and not video_id(job["canonical_id"]))):
                        raise ValueError
                    if identifier not in self.downloaded:
                        self.jobs[identifier] = job
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            raise Failure("invalid_text_state") from None

    def save_pending(self) -> None:
        lines = ["# yt-music-playlist-dl pending state"]
        for identifier, playlist in self.playlists.items():
            record = playlist | {"id": identifier, "baseline": sorted(playlist["baseline"])}
            lines.append("# playlist " + json.dumps(record))
        if self.last_health is not None:
            lines.append("# health " + json.dumps(self.last_health))
        lines.extend(json.dumps(job) for job in self.jobs.values())
        replace_state(self.pending_path, "\n".join(lines) + "\n")

    def initialized(self, playlist: str) -> bool:
        return playlist in self.playlists

    def unseen(self, playlist: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        baseline = self.playlists.get(playlist, {}).get("baseline", set())
        return [row for row in rows if row["videoId"] not in baseline
                and row["videoId"] not in self.downloaded and row["videoId"] not in self.jobs]

    def enqueue(self, row: dict[str, Any], *, liked: bool) -> None:
        identifier = row["videoId"]
        self.jobs[identifier] = {
            "original_id": identifier, "canonical_id": None, "status": "pending",
            "attempts": 0, "next_attempt_at": 0, "last_error_code": None,
            "evidence": row, "liked": liked, "approved": False,
        }

    def snapshot(self, playlist: str, rows: list[dict[str, Any]], *, backfill: bool,
                 complete: bool = True) -> int:
        if not all(video_id(row.get("videoId")) for row in rows):
            raise Failure("playlist_row_id")
        initialized = self.initialized(playlist)
        if not complete and (initialized or playlist != "LM" or not rows):
            raise Failure("short_baseline_not_allowed")
        queue = initialized or backfill
        fresh = self.unseen(playlist, rows)
        now = time.time()
        record = self.playlists.setdefault(playlist, {
            "initialized_at": now, "last_success_at": 0, "baseline_complete": complete,
            "baseline": set() if queue else {row["videoId"] for row in rows},
        })
        if complete:
            record["last_success_at"] = now
        if queue:
            for row in fresh:
                self.enqueue(row, liked=playlist == "LM")
            for row in rows:
                identifier = row["videoId"]
                current = self.jobs.get(identifier)
                if current and current["status"] in {"pending", "retry"}:
                    current["evidence"].update({key: value for key, value in row.items() if value is not None})
                    if playlist == "LM" and identifier not in record["baseline"]:
                        current["liked"] = True
        self.save_pending()
        return len(fresh) if queue else 0

    def backfill_liked(self, rows: list[dict[str, Any]], limit: int) -> tuple[int, int]:
        baseline = self.playlists["LM"]["baseline"]
        selected = [row for row in rows if row["videoId"] in baseline][:limit]
        queued = [row for row in selected if row["videoId"] not in self.downloaded
                  and row["videoId"] not in self.jobs]
        for row in queued:
            self.enqueue(row, liked=False)
        self.save_pending()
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
        self.save_pending()

    def complete(self, original: str, canonical: str, description: str) -> None:
        # Record the canonical ID and its original alias before removing the queue entry.
        if not video_id(canonical) or not video_id(original):
            raise Failure("invalid_downloaded_id")
        lines = []
        if canonical not in self.downloaded:
            comment = label(description, limit=len(description))
            lines.append(f"{canonical} # {comment}\n")
        if original != canonical and original not in self.downloaded:
            lines.append(f"{original} # alias_of={canonical}\n")
        if lines:
            content = self.downloaded_text
            if content and not content.endswith("\n"):
                content += "\n"
            content += "".join(lines)
            replace_state(self.downloaded_path, content)
            self.downloaded_text = content
            self.downloaded.update((original, canonical))
        self.jobs.pop(original, None)
        self.jobs.pop(canonical, None)
        self.save_pending()

    def review(self, identifiers: list[str], *, approve: bool) -> int:
        changed = []
        action = "approval" if approve else "skip"
        for identifier in dict.fromkeys(identifiers):
            job = self.jobs.get(identifier)
            if job and (job["approved"] if approve else job["status"] == "skipped"):
                continue
            if not job or job["status"] != "blocked" or job["last_error_code"] not in REVIEWABLE:
                raise Failure(f"video_not_eligible_for_{action}")
            changed.append(job)
        for job in changed:
            if approve:
                job.update(approved=True, status="pending", next_attempt_at=0, last_error_code=None)
            else:
                job["status"] = "skipped"
        self.save_pending()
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
            self.save_pending()

    def counts(self) -> dict[str, int]:
        result = dict.fromkeys(STATUSES, 0)
        result["delivered"] = len(self.downloaded)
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
            }
        return {
            "playlists": playlists, "tracks": self.counts(), "last_health": self.last_health,
            "attention": [{key: job[key] for key in ("original_id", "canonical_id", "status", "last_error_code")}
                          for job in self.jobs.values() if job["status"] in ATTENTION][:100],
        }

    def health(self, outcome: str, push: str) -> None:
        self.last_health = {"outcome": outcome, "push": push, "at": utc(time.time())}
        self.save_pending()

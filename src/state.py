import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Iterator
from typing import Any

from common import Failure, utc
from config import private

SCHEMA = """
CREATE TABLE playlists (
    id TEXT PRIMARY KEY, initialized_at REAL NOT NULL, last_success_at REAL NOT NULL
);
CREATE TABLE observations (
    playlist_id TEXT NOT NULL REFERENCES playlists(id), original_id TEXT NOT NULL,
    first_seen_at REAL NOT NULL, disposition TEXT NOT NULL,
    PRIMARY KEY (playlist_id, original_id)
);
CREATE TABLE canonical_jobs (
    canonical_id TEXT PRIMARY KEY, status TEXT NOT NULL, delivery_id TEXT UNIQUE NOT NULL,
    artifact_hash TEXT, artifact_path TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE tracks (
    original_id TEXT PRIMARY KEY, canonical_id TEXT REFERENCES canonical_jobs(canonical_id),
    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL,
    last_error_code TEXT, first_seen_at REAL NOT NULL, updated_at REAL NOT NULL,
    evidence TEXT NOT NULL
);
CREATE TABLE delivery_journal (
    delivery_id TEXT PRIMARY KEY REFERENCES canonical_jobs(delivery_id), phase TEXT NOT NULL,
    staged_name TEXT NOT NULL, final_name TEXT NOT NULL, digest TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE reconciliation (
    id INTEGER PRIMARY KEY, delivery_id TEXT NOT NULL, action TEXT NOT NULL, at REAL NOT NULL
);
CREATE TABLE health (
    id INTEGER PRIMARY KEY CHECK (id = 1), outcome TEXT NOT NULL, push TEXT NOT NULL, at REAL NOT NULL
);
CREATE INDEX due_tracks ON tracks(status, next_attempt_at, first_seen_at);
"""


class State:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        present = path.exists() or path.is_symlink()
        if present:
            private(path)
        self.db = sqlite3.connect(
            (path.as_uri() + "?mode=ro") if readonly and present else (":memory:" if readonly else path),
            uri=readonly and present, isolation_level=None, timeout=1,
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA trusted_schema=OFF")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if not readonly:
            self.db.execute("PRAGMA journal_mode=DELETE")
            self.db.execute("PRAGMA synchronous=EXTRA")
        if version == 0 and (not readonly or not present):
            self.db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version=1;\nCOMMIT;")
        elif version != 1:
            self.db.close()
            raise Failure("unsupported_state_schema_version", blocked=True)

    def __enter__(self) -> "State":
        return self

    def __exit__(self, *_: object) -> None:
        self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def initialized(self, playlist: str) -> bool:
        return self.db.execute("SELECT 1 FROM playlists WHERE id=?", (playlist,)).fetchone() is not None

    def unseen(self, playlist: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen = {row[0] for row in self.db.execute(
            "SELECT original_id FROM observations WHERE playlist_id=?", (playlist,)
        )}
        return [row for row in rows if row["videoId"] not in seen]

    def snapshot(self, playlist: str, rows: list[dict[str, Any]], *, backfill: bool) -> int:
        now = time.time()
        with self.transaction():
            queue = self.initialized(playlist) or backfill
            new = self.unseen(playlist, rows)
            self.db.execute(
                "INSERT INTO playlists VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET last_success_at=excluded.last_success_at",
                (playlist, now, now),
            )
            for row in new:
                identifier = row["videoId"]
                self.db.execute(
                    "INSERT INTO observations VALUES (?, ?, ?, ?)",
                    (playlist, identifier, now, "eligible" if queue else "baseline"),
                )
                if queue:
                    self.db.execute(
                        """INSERT INTO tracks(original_id,status,next_attempt_at,first_seen_at,updated_at,evidence)
                           VALUES (?,'pending',?,?,?,?) ON CONFLICT(original_id) DO NOTHING""",
                        (identifier, now, now, now, json.dumps(row, ensure_ascii=True)),
                    )
            for row in rows:
                # Later complete polls can fill missing evidence for durable work.
                # NULL values never erase earlier catalog evidence.
                evidence = json.dumps({key: value for key, value in row.items() if value is not None},
                                      ensure_ascii=True)
                self.db.execute(
                    """UPDATE tracks SET evidence=json_patch(evidence, ?)
                       WHERE original_id=? AND status='retry'""", (evidence, row["videoId"]),
                )
            return len(new) if queue else 0

    def due(self) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT * FROM tracks WHERE status IN ('pending','retry') AND next_attempt_at<=?
               ORDER BY first_seen_at, rowid""", (time.time(),),
        ).fetchall()

    def track(self, identifier: str) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM tracks WHERE original_id=?", (identifier,)).fetchone()

    def transition(self, identifier: str, status: str, *, attempts: int = 0,
                   delay: int = 0, code: str | None = None) -> None:
        now = time.time()
        self.db.execute(
            """UPDATE tracks SET status=?, attempts=attempts+?, next_attempt_at=?,
               last_error_code=?, updated_at=? WHERE original_id=?""",
            (status, attempts, now + delay, code, now, identifier),
        )

    def associate(self, original: str, canonical: str) -> str:
        now = time.time()
        with self.transaction():
            self.db.execute(
                """INSERT INTO canonical_jobs(canonical_id,status,delivery_id,created_at,updated_at)
                   VALUES (?,'pending',?,?,?) ON CONFLICT(canonical_id) DO NOTHING""",
                (canonical, canonical, now, now),
            )
            self.db.execute("UPDATE tracks SET canonical_id=? WHERE original_id=?", (canonical, original))
            status = self.db.execute("SELECT status FROM canonical_jobs WHERE canonical_id=?", (canonical,)).fetchone()[0]
            if status != "pending":
                code = None if status == "delivered" else "canonical_state"
                self.transition(original, "retry" if status == "prepared" else status, code=code)
            return status

    def counts(self) -> dict[str, int]:
        statuses = ("pending", "retry", "blocked", "uncertain_delivery", "delivered", "ignored_non_music")
        result = dict.fromkeys(statuses, 0)
        result.update(self.db.execute("SELECT status,count(*) FROM tracks GROUP BY status"))
        return result

    def summary(self, configured: tuple[str, ...]) -> dict[str, Any]:
        playlists = {identifier: {"initialized_at": None, "last_success_at": None} for identifier in configured}
        for row in self.db.execute("SELECT * FROM playlists ORDER BY id"):
            playlists[row["id"]] = {key: utc(row[key]) for key in ("initialized_at", "last_success_at")}
        latest = self.db.execute("SELECT outcome,push,at FROM health").fetchone()
        return {
            "playlists": playlists, "tracks": self.counts(),
            "last_health": dict(latest) | {"at": utc(latest["at"])} if latest else None,
            "unsettled_deliveries": [dict(row) for row in self.db.execute(
                """SELECT delivery_id,phase,staged_name,final_name,digest FROM delivery_journal
                   WHERE phase!='delivered' ORDER BY updated_at LIMIT 100"""
            )],
            "recent_reconciliation": [dict(row) | {"at": utc(row["at"])} for row in self.db.execute(
                "SELECT delivery_id,action,at FROM reconciliation ORDER BY id DESC LIMIT 25"
            )],
            "attention": [dict(row) for row in self.db.execute(
                """SELECT original_id,canonical_id,status,last_error_code FROM tracks
                   WHERE status IN ('retry','blocked','uncertain_delivery') ORDER BY first_seen_at LIMIT 100"""
            )],
        }

    def health(self, outcome: str, push: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO health VALUES (1,?,?,?)", (outcome, push, time.time()))

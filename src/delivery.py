import ctypes
import errno
import hashlib
import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from common import Failure
from config import Config
from state import State

LOG = logging.getLogger(__name__)
WORK = re.compile(r"\.ytm-job-[a-z0-9_]{8}")
FINAL = re.compile(r"[A-Za-z0-9 _-]{1,120} \[([A-Za-z0-9_-]{11})\]\.(m4a|mp3|opus|ogg|flac)")
ARTIFACT = re.compile(r"artifact\.(m4a|mp3|opus|ogg|flac)")


def rename_noreplace(source: Path, destination: Path) -> None:
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise Failure("output_noreplace_unavailable", blocked=True) from None
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def sync_dir(path: Path) -> None:
    with_directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(with_directory)
    finally:
        os.close(with_directory)


def validate_output(config: Config) -> None:
    staging, incoming = config.staging, config.incoming
    try:
        for directory in (config.output, staging, incoming):
            if directory.resolve() != directory or not directory.is_dir():
                raise Failure("output_directory_missing_or_symlink")
        if staging.stat().st_dev != incoming.stat().st_dev:
            raise Failure("output_cross_device")
        # Verify regular-file rename at the actual mount boundary. The watcher
        # cannot read this private, hidden probe directory or see an audio file.
        probe = Path(tempfile.mkdtemp(prefix=".ytm-probe-", dir=staging))
        destination = incoming / probe.name
        moved = False
        try:
            rename_noreplace(probe, destination)
            moved = True
            probe.mkdir(mode=0o700)
            source_file = probe / "source"
            target_file = destination / "target"
            source_file.write_bytes(b"source")
            target_file.write_bytes(b"conflict")
            try:
                rename_noreplace(source_file, target_file)
            except FileExistsError:
                if target_file.read_bytes() != b"conflict":
                    raise Failure("output_rename_overwrites")
            else:
                raise Failure("output_rename_overwrites")
            target_file.unlink()
            rename_noreplace(source_file, target_file)
            if source_file.exists() or target_file.read_bytes() != b"source":
                raise Failure("output_rename_unverified")
        finally:
            if moved:
                (destination / "target").unlink(missing_ok=True)
                destination.rmdir()
            if probe.exists():
                (probe / "source").unlink(missing_ok=True)
                probe.rmdir()
        sync_dir(staging)
        sync_dir(incoming)
    except OSError as error:
        code = "output_cross_device" if error.errno == errno.EXDEV else "output_rename_or_sync_unavailable"
        raise Failure(code) from None


def digest(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 300 * 1024 * 1024:
            raise Failure("delivery_artifact_not_regular", blocked=True)
        return hashlib.file_digest(stream, "sha256").hexdigest()


def presence(path: Path, expected: str) -> str:
    try:
        return "match" if digest(path) == expected else "conflict"
    except FileNotFoundError:
        return "absent"
    except (IsADirectoryError, Failure):
        return "conflict"
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            return "conflict"
        raise


class Delivery:
    def __init__(self, config: Config, state: State) -> None:
        self.config = config
        self.state = state

    def paths(self, row) -> tuple[Path, Path]:
        relative = Path(row["staged_name"])
        final = FINAL.fullmatch(row["final_name"])
        if (len(relative.parts) != 2 or not WORK.fullmatch(relative.parts[0])
                or not ARTIFACT.fullmatch(relative.name) or not final
                or final[1] != row["delivery_id"] or final[2] != relative.suffix[1:]):
            raise Failure("delivery_journal_path_invalid", blocked=True)
        staged = self.config.staging / relative
        if staged.parent.is_symlink():
            raise Failure("delivery_staging_symlink", blocked=True)
        return staged, self.config.incoming / row["final_name"]

    def row(self, identifier: str):
        return self.state.db.execute("SELECT * FROM delivery_journal WHERE delivery_id=?", (identifier,)).fetchone()

    def prepare(self, canonical: str, artifact: Path, name: str) -> None:
        relative = str(artifact.relative_to(self.config.staging))
        self.paths({"staged_name": relative, "final_name": name, "delivery_id": canonical})
        with os.fdopen(os.open(artifact, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
        checksum = digest(artifact)
        sync_dir(artifact.parent)
        sync_dir(self.config.staging)
        now = time.time()
        with self.state.transaction():
            self.state.db.execute(
                "INSERT INTO delivery_journal VALUES (?,'prepared',?,?,?,?)",
                (canonical, relative, name, checksum, now),
            )
            self.state.db.execute(
                """UPDATE canonical_jobs SET status='prepared',artifact_hash=?,artifact_path=?,updated_at=?
                   WHERE delivery_id=?""", (checksum, name, now, canonical),
            )
            self.state.db.execute(
                """UPDATE tracks SET status='retry',last_error_code='delivery_prepared',updated_at=?
                   WHERE canonical_id=?""", (now, canonical),
            )

    def settle(self, identifier: str, status: str, code: str | None = None,
               *, audit: str | None = None) -> None:
        now = time.time()
        with self.state.transaction():
            self.state.db.execute(
                "UPDATE delivery_journal SET phase=?,updated_at=? WHERE delivery_id=?", (status, now, identifier),
            )
            self.state.db.execute(
                "UPDATE canonical_jobs SET status=?,updated_at=? WHERE delivery_id=?", (status, now, identifier),
            )
            self.state.db.execute(
                "UPDATE tracks SET status=?,last_error_code=?,updated_at=? WHERE canonical_id=?",
                (status, code, now, identifier),
            )
            if audit:
                self.state.db.execute("INSERT INTO reconciliation(delivery_id,action,at) VALUES (?,?,?)",
                                      (identifier, audit, now))
        log = LOG.info if status == "delivered" else LOG.error
        log("delivery=%s disposition=%s reason=%s", identifier, status, code or "handoff")

    def publish(self, row) -> None:
        identifier = row["delivery_id"]
        staged, final = self.paths(row)
        expected = row["digest"]
        final_status = presence(final, expected)
        if final_status == "conflict":
            self.settle(identifier, "blocked", "delivery_destination_conflict")
            return
        if final_status == "match":
            if staged.parent.exists():
                sync_dir(staged.parent)
            sync_dir(self.config.staging)
            sync_dir(self.config.incoming)
            self.settle(identifier, "delivered")
            return
        staged_status = presence(staged, expected)
        if staged_status == "absent":
            self.settle(identifier, "uncertain_delivery", "delivery_both_paths_missing")
            return
        if staged_status == "conflict":
            self.settle(identifier, "blocked", "delivery_stage_hash_mismatch")
            return
        try:
            rename_noreplace(staged, final)
        except FileExistsError:
            status = presence(final, expected)
            if status != "match":
                self.settle(identifier, "blocked", "delivery_destination_conflict")
                return
        sync_dir(staged.parent)
        sync_dir(self.config.incoming)
        self.settle(identifier, "delivered")

    def recover(self, ready) -> bool:
        errors = False
        for row in self.state.db.execute("SELECT * FROM delivery_journal WHERE phase='prepared' ORDER BY updated_at"):
            if not ready():
                break
            try:
                self.publish(row)
            except (OSError, Failure):
                LOG.error("delivery=%s reason=delivery_recovery_failed", row["delivery_id"])
                errors = True
        return not errors

    def cleanup(self, ready) -> None:
        protected = {Path(row[0]).parts[0] for row in self.state.db.execute(
            "SELECT staged_name FROM delivery_journal WHERE phase!='delivered'"
        )}
        for folder in self.config.staging.iterdir():
            if not ready():
                break
            if WORK.fullmatch(folder.name) and folder.name not in protected:
                try:
                    info = folder.lstat()
                    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                        continue
                    for file in folder.iterdir():
                        if not file.is_dir() or file.is_symlink():
                            file.unlink()
                    folder.rmdir()
                except OSError:
                    LOG.warning("staging_cleanup_failed")

    def reconcile(self, identifier: str, *, mark: bool) -> None:
        row = self.row(identifier)
        if mark:
            if not row or row["phase"] not in {"prepared", "blocked", "uncertain_delivery"}:
                raise Failure("delivery_not_reconcilable")
            self.settle(identifier, "delivered", audit="mark-delivered")
            return
        if row:
            if row["phase"] not in {"blocked", "uncertain_delivery"}:
                raise Failure("delivery_not_retryable")
            staged, final = self.paths(row)
            if presence(final, row["digest"]) != "absent":
                raise Failure("delivery_retry_requires_absent_destination")
            artifact = presence(staged, row["digest"])
            if artifact == "conflict":
                raise Failure("delivery_retry_requires_valid_or_absent_stage")
        now = time.time()
        with self.state.transaction():
            if row and artifact == "match":
                self.state.db.execute(
                    "UPDATE delivery_journal SET phase='prepared',updated_at=? WHERE delivery_id=?", (now, identifier),
                )
                self.state.db.execute(
                    "UPDATE canonical_jobs SET status='prepared',updated_at=? WHERE delivery_id=?", (now, identifier),
                )
            elif row:
                self.state.db.execute("DELETE FROM delivery_journal WHERE delivery_id=?", (identifier,))
                self.state.db.execute(
                    """UPDATE canonical_jobs SET status='pending',artifact_hash=NULL,artifact_path=NULL,updated_at=?
                       WHERE delivery_id=?""", (now, identifier),
                )
            changed = self.state.db.execute(
                """UPDATE tracks SET status=?,attempts=0,next_attempt_at=?,last_error_code=?,updated_at=?
                   WHERE (canonical_id=? OR original_id=?) AND status IN ('retry','blocked','uncertain_delivery')""",
                ("retry" if row and artifact == "match" else "pending", now,
                 "operator_retry_prepared" if row and artifact == "match" else None, now, identifier, identifier),
            ).rowcount
            if not changed:
                raise Failure("delivery_not_retryable")
            self.state.db.execute("INSERT INTO reconciliation(delivery_id,action,at) VALUES (?,'retry',?)",
                                  (identifier, now))

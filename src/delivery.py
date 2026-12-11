import ctypes
import errno
import hashlib
import logging
import os
import re
import stat
import tempfile
from pathlib import Path

from mutagen import MutagenError

from common import Failure
from config import Config
from tagging import matches_source

LOG = logging.getLogger(__name__)
WORK = re.compile(r"\.ytm-job-[a-z0-9_]{8}")
FINAL = re.compile(r"[A-Za-z0-9 _-]{1,120} \[([A-Za-z0-9_-]{11})\]\.(m4a|mp3|opus|ogg|flac)")
ARTIFACT = re.compile(r"artifact\.(m4a|mp3|opus|ogg|flac)")


def watch_files(directory: Path) -> dict[str, list[str]]:
    matches: dict[str, list[str]] = {}
    for path in sorted(directory.iterdir()):
        if match := FINAL.fullmatch(path.name):
            matches.setdefault(match[1], []).append(path.name)
    return matches


def find_existing(directory: Path, identifier: str, names: list[str]) -> str | None:
    for name in names:
        match = FINAL.fullmatch(name)
        if not match or match[1] != identifier:
            continue
        path = directory / name
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 300 * 1024 * 1024
                        and matches_source(stream, path.suffix, identifier)):
                    return name
        except (OSError, MutagenError, ValueError):
            continue
    return None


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


def publish(config: Config, canonical: str, artifact: Path, name: str) -> None:
    folder = artifact.parent
    final = FINAL.fullmatch(name)
    if (folder.parent != config.staging or folder.resolve() != folder or not WORK.fullmatch(folder.name)
            or not ARTIFACT.fullmatch(artifact.name) or not final
            or final[1] != canonical or final[2] != artifact.suffix[1:]):
        raise Failure("delivery_path_invalid", blocked=True)
    destination = config.incoming / name
    with os.fdopen(os.open(artifact, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 300 * 1024 * 1024:
            raise Failure("delivery_artifact_not_regular", blocked=True)
        os.fchmod(stream.fileno(), 0o640)
        os.fsync(stream.fileno())
    try:
        rename_noreplace(artifact, destination)
    except FileExistsError:
        if presence(destination, digest(artifact)) != "match":
            raise Failure("delivery_destination_conflict", blocked=True) from None
    sync_dir(config.incoming)
    sync_dir(folder)


def cleanup(config: Config, ready) -> None:
    for folder in config.staging.iterdir():
        if not ready():
            break
        if WORK.fullmatch(folder.name):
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

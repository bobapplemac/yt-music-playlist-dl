import json
import os
import re
import subprocess
import sys
from dataclasses import asdict
from importlib import metadata
from pathlib import Path
from typing import Any

from common import ConfigError, Failure
from config import Config

def dependencies() -> None:
    for package in ("ytmusicapi", "yt-dlp", "mutagen", "requests", "Pillow"):
        metadata.version(package)
    required = next((match[1] for requirement in metadata.requires("yt-dlp") or ()
                     if (match := re.match(r"yt-dlp-ejs==([^; ]+)", requirement))), None)
    if required is None or metadata.version("yt-dlp-ejs") != required:
        raise Failure("ejs_version_mismatch")
    for program, option in (("ffmpeg", "-version"), ("ffprobe", "-version"), ("deno", "--version")):
        try:
            output = subprocess.run([program, option], check=True, timeout=3,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        except (OSError, subprocess.SubprocessError):
            raise Failure(f"dependency_{program}_unavailable") from None
        if program == "deno":
            match = re.match(rb"deno ([0-9]+)\.([0-9]+)\.", output)
            if not match or tuple(map(int, match.groups())) < (2, 6):
                raise Failure("dependency_deno_too_old")


def dispatch(operation: str, config: Config, payload: Any) -> Any:
    if operation == "dependencies":
        return dependencies()
    if operation == "existing":
        from delivery import find_existing
        identifier, names = payload
        return find_existing(config.incoming, identifier, names)
    if operation in {"snapshot", "liked_baseline", "catalog"}:
        from source import liked_baseline, music_client, playlist_snapshot
        client = music_client(config)
        with client:
            if operation == "liked_baseline":
                return liked_baseline(client)
            if operation == "snapshot":
                return playlist_snapshot(client, *payload)
            from catalog import resolve
            row, approved, trusted = payload
            track = resolve(client, row, resolve_videos=config.resolve_videos, approved=approved, trusted=trusted)
            return asdict(track) if track else None
    if operation == "media":
        from acquisition import download
        from artwork import fetch
        from catalog import Track
        from media import process
        details, directory = payload
        track = Track(**details)
        job = Path(directory)
        if job.parent != config.staging or job.resolve() != job or not job.is_dir():
            raise Failure("media_work_dir_invalid")
        cover, dimensions = None, (0, 0)
        if track.artwork:
            try:
                cover, dimensions = fetch(track.artwork, video_id=track.canonical if track.original_video else None)
            except Failure as error:
                if not track.original_video or error.defer:
                    raise
        source = download(config, track.canonical, job, allow_video=track.original_video)
        path, audio = process(source, job, track, cover, dimensions, mode=config.audio_mode,
                              bitrate=config.mp3_bitrate)
        return [path.name, asdict(audio)]
    if operation == "health":
        from health import push
        return push(config.kuma_url, *payload)
    raise Failure("worker_unknown_operation")


def main() -> None:
    os.umask(0o077)
    operation = sys.argv[1]
    try:
        result = {"ok": True, "value": dispatch(operation, Config.load(), json.load(sys.stdin))}
    except ConfigError:
        result = {"ok": False, "code": "credential_or_worker_configuration_invalid", "blocked": False,
                  "defer": "media" if operation == "media" else "playlist"}
    except Failure as error:
        result = {"ok": False, "code": error.code, "blocked": error.blocked, "defer": error.defer}
    except Exception:
        result = {"ok": False, "code": f"{operation}_upstream_or_dependency_error", "blocked": False, "defer": ""}
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()

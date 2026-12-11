import json
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from catalog import Track, seconds, within_duration
from common import Failure
from tagging import tag

NATIVE = {
    "aac": (".m4a", "mov"), "alac": (".m4a", "mov"), "mp3": (".mp3", "mp3"),
    "opus": (".opus", "ogg"), "vorbis": (".ogg", "ogg"), "flac": (".flac", "flac"),
}


@dataclass(frozen=True)
class MediaInfo:
    codec: str
    bitrate: int | None
    duration: float
    transcoded: bool
    cover_width: int = 0
    cover_height: int = 0


def command(args: list[str], timeout: int = 30) -> bytes:
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        raise Failure("media_tool_failed") from None


def probe(path: Path, *, allow_video: bool = False) -> tuple[str, set[str], float, int | None]:
    raw = command([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-show_entries", "format=format_name,duration,bit_rate:stream=codec_type,codec_name:stream_disposition=attached_pic",
        "-of", "json", str(path),
    ])
    try:
        data = json.loads(raw)
        streams = data["streams"]
        audio = [stream for stream in streams if stream["codec_type"] == "audio"]
        if len(audio) != 1 or any(stream["codec_type"] != "audio" and
                                  (stream["codec_type"] != "video" or
                                   (not allow_video and stream.get("disposition", {}).get("attached_pic") != 1))
                                  for stream in streams):
            raise Failure("media_unexpected_stream")
        container = data["format"]
        duration = seconds(float(container["duration"]))
        bitrate = container.get("bit_rate")
        if not duration:
            raise Failure("media_duration_invalid")
        return audio[0]["codec_name"], set(container["format_name"].split(",")), duration, int(bitrate) if bitrate else None
    except (ValueError, TypeError, KeyError):
        raise Failure("media_probe_schema") from None


def filename(track: Track, suffix: str) -> str:
    raw = unicodedata.normalize("NFKD", f"{' & '.join(track.artists)} - {track.title}")
    stem = re.sub(r"[^A-Za-z0-9 _-]+", "", raw)
    stem = re.sub(r"\s+", " ", stem).strip(" _-")[:120].rstrip()
    return f"{stem or 'track'} [{track.canonical}]{suffix}"


def check_aac_encoder() -> None:
    features = command(["ffmpeg", "-hide_banner", "-h", "encoder=aac"], timeout=5)
    if not all(name in features for name in (b"aac_nmr_speed", b"aac_rc", b" nmr ")):
        raise Failure("dependency_ffmpeg_aac_nmr_unavailable")


def process(source: Path, folder: Path, track: Track, cover: bytes | None,
            dimensions: tuple[int, int], *, codec: str, bitrate: str, timeout: int = 30) -> tuple[Path, MediaInfo]:
    original_codec, _, duration, _ = probe(source, allow_video=True)
    if not within_duration(duration, track.duration):
        raise Failure("media_catalog_duration_mismatch")
    transcoded = codec != "none"
    if not transcoded:
        codec = original_codec
    if codec not in NATIVE:
        raise Failure("media_native_codec_unsupported", blocked=True)
    suffix, container = NATIVE[codec]
    destination = folder / ("artifact" + suffix)
    if not transcoded:
        encode = ["-c:a", "copy"]
    elif codec == "aac":
        encode = ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", bitrate,
                  "-aac_coder", "nmr", "-aac_nmr_speed", "0", "-aac_rc", "cbr"]
    else:
        encode = ["-c:a", "libmp3lame", "-b:a", bitrate]
    command([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n", "-protocol_whitelist", "file,pipe",
        "-i", str(source), "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1",
        *encode, str(destination),
    ], timeout=timeout)
    try:
        tag(destination, track, cover, dimensions)
    except Failure:
        raise
    except Exception:
        raise Failure("tag_write_or_read_failed") from None
    actual, formats, duration, measured_bitrate = probe(destination)
    if actual != codec or container not in formats or not within_duration(duration, track.duration):
        raise Failure("media_final_validation")
    command([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
        "-i", str(destination), "-map", "0:a:0", "-f", "null", "-",
    ], timeout=timeout)
    width, height = dimensions if cover is not None else (0, 0)
    return destination, MediaInfo(codec, measured_bitrate, duration, transcoded, width, height)

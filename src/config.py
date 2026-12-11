import ipaddress
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from common import ConfigError
from source import VIDEO_TYPES

PLAYLIST = re.compile(r"(?:PL|OLAK5uy_|RDCLAK5uy_|UU|FL|LL)[A-Za-z0-9_-]{8,100}")
YOUTUBE = {"music.youtube.com", "youtube.com", "www.youtube.com"}


def playlist_ids(value: str) -> tuple[str, ...]:
    result = {}
    for value in value.split(","):
        item = value.strip()
        if item.startswith("https://"):
            url = split_url(item, "YTMUSIC_PLAYLISTS")
            values = parse_qs(url.query, keep_blank_values=True).get("list", [])
            if url.hostname not in YOUTUBE or url.port not in (None, 443) or len(values) != 1:
                raise ConfigError("invalid playlist URL")
            item = values[0]
        item = item.removeprefix("VL")
        if item != "LM" and not PLAYLIST.fullmatch(item):
            raise ConfigError("invalid playlist identifier")
        result[item] = None
    return tuple(result)


def split_url(value: str, name: str):
    try:
        if not value or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value:
            raise ValueError
        url = urlsplit(value)
        if not url.hostname or url.username is not None or url.password is not None or url.fragment:
            raise ValueError
        _ = url.port
        return url
    except ValueError:
        raise ConfigError(f"invalid {name} URL") from None


def path_value(value: str, name: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ConfigError(f"{name} requires an absolute path without traversal")
    try:
        if path.resolve() != path:
            raise ConfigError(f"{name} must not traverse symlinks")
    except (OSError, RuntimeError):
        raise ConfigError(f"cannot resolve {name}") from None
    return path


def private(path: Path, *, directory: bool = False) -> None:
    try:
        info = path.lstat()
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        mode = stat.S_IMODE(info.st_mode)
        if not expected(info.st_mode) or info.st_uid != os.geteuid() or mode != (0o700 if directory else 0o600):
            raise ValueError
    except (OSError, ValueError):
        kind = "data directory (0700)" if directory else "private file (0600)"
        raise ConfigError(f"provision the {kind} owned by the service UID") from None


def local_data(path: Path) -> None:
    """Allow known local filesystems, including Docker and test tmpfs/overlay."""
    best = ("", "")
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
            for line in mounts:
                left, right = line.split(" - ", 1)
                mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left.split()[4])
                if path.is_relative_to(mount) and len(mount) >= len(best[0]):
                    best = (mount, right.split()[0])
    except OSError:
        raise ConfigError("cannot verify local state filesystem") from None
    if best[1] not in {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "tmpfs", "overlay"}:
        raise ConfigError("state must be provisioned on a supported local filesystem")


@dataclass(frozen=True)
class Config:
    playlists: tuple[str, ...]
    data: Path
    output: Path
    auth_file: Path
    cookies: Path
    poll: int
    full_sweep_interval: int
    skip_backfill: bool
    include_video_types: frozenset[str]
    transcode_codec: str
    transcode_bitrate: str
    kuma_enabled: bool
    kuma_url: str = field(repr=False)
    kuma_progress_interval: int
    budget: int
    retry_initial: int
    retry_max: int
    max_attempts: int
    log_level: str

    @property
    def staging(self) -> Path:
        return self.output / "staging"

    @property
    def incoming(self) -> Path:
        return self.output / "import"

    @classmethod
    def load(cls, env: Mapping[str, str] = os.environ) -> "Config":
        def boolean(name: str, default: str) -> bool:
            value = env.get(name, default)
            if value not in {"true", "false"}:
                raise ConfigError(f"{name} must be true or false")
            return value == "true"

        def integer(name: str, default: int, minimum: int = 1, maximum: int = 2**31 - 1) -> int:
            value = env.get(name, str(default))
            if not re.fullmatch(r"[0-9]{1,10}", value) or not minimum <= int(value) <= maximum:
                raise ConfigError(f"{name} must be an integer from {minimum} to {maximum}")
            return int(value)

        data = path_value(env.get("DATA_DIR", "/data"), "DATA_DIR")
        output = path_value(env.get("OUTPUT_DIR", "/output"), "OUTPUT_DIR")
        if data.is_relative_to(output) or output.is_relative_to(data):
            raise ConfigError("DATA_DIR and OUTPUT_DIR must be separate")
        auth = path_value(env.get("YTMUSIC_AUTH_FILE", str(data / "browser.json")), "YTMUSIC_AUTH_FILE")
        cookies = path_value(env.get("YTDLP_COOKIE_FILE", str(data / "cookies.txt")), "YTDLP_COOKIE_FILE")
        reserved = {data, data / "state.db", data / "state.db-journal", data / "worker.lock",
                    data / "downloaded.state", data / "processed.state", data / "pending.state",
                    data / "queue.state", data / "playlists", data / "health.json"}
        if (not auth.is_relative_to(data) or not cookies.is_relative_to(data)
                or any(path.is_relative_to(name) for path in (auth, cookies) for name in reserved - {data})
                or auth in reserved or cookies in reserved or auth == cookies
                or auth.is_relative_to(cookies) or cookies.is_relative_to(auth)):
            raise ConfigError("credential files must use distinct private paths under DATA_DIR")
        types = frozenset(category for category in VIDEO_TYPES if boolean(f"INCLUDE_{category}", "true"))
        codec = env.get("TRANSCODE_CODEC", "none")
        if codec not in {"none", "aac", "mp3"}:
            raise ConfigError("TRANSCODE_CODEC must be none, aac or mp3")
        rate = env.get("TRANSCODE_BITRATE", "320k" if codec == "mp3" else "256k")
        if not re.fullmatch(r"[0-9]{2,3}k", rate) or not 32 <= int(rate[:-1]) <= (320 if codec == "mp3" else 512):
            raise ConfigError("TRANSCODE_BITRATE must be 32k–320k for MP3 or 32k–512k for AAC")
        enabled = boolean("KUMA_ENABLED", "false")
        allow_http = boolean("KUMA_ALLOW_HTTP", "false")
        url = env.get("KUMA_PUSH_URL", "")
        if enabled or url:
            parsed = split_url(url, "KUMA_PUSH_URL")
            try:
                local = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                local = parsed.hostname == "localhost"
            if parsed.scheme != "https" and not (allow_http and local and parsed.scheme == "http"):
                raise ConfigError("Kuma requires HTTPS or explicitly enabled loopback HTTP")
            if not re.fullmatch(r"/(?:[^/]+/)*api/push/[A-Za-z0-9_-]+/?", parsed.path):
                raise ConfigError("KUMA_PUSH_URL requires a push monitor path")
        low = integer("RETRY_INITIAL_SECONDS", 300)
        high = integer("RETRY_MAX_SECONDS", 3600)
        if low > high:
            raise ConfigError("retry initial must not exceed retry max")
        level = env.get("LOG_LEVEL", "INFO")
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigError("invalid LOG_LEVEL")
        return cls(
            playlist_ids(env.get("YTMUSIC_PLAYLISTS", "LM")), data, output, auth, cookies,
            integer("POLL_INTERVAL", 300), integer("FULL_SWEEP_INTERVAL_SECONDS", 86400),
            boolean("SKIP_BACKFILL", "false"), types, codec, rate,
            enabled, url, integer("KUMA_PROGRESS_INTERVAL_SECONDS", 120, 0),
            integer("CYCLE_BUDGET_SECONDS", 900),
            low, high, integer("MAX_ATTEMPTS", 0, 0), level,
        )

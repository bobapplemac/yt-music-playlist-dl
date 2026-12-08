import re
from datetime import UTC, datetime

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


class Failure(Exception):
    def __init__(self, code: str, *, blocked: bool = False, defer: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.blocked = blocked
        self.defer = defer


class ConfigError(Exception):
    pass


class Busy(Exception):
    pass


class Interrupted(Exception):
    pass


def video_id(value: object) -> bool:
    return isinstance(value, str) and VIDEO_ID.fullmatch(value) is not None


def watch_url(identifier: str) -> str:
    if not video_id(identifier):
        raise Failure("invalid_video_id", blocked=True)
    return f"https://www.youtube.com/watch?v={identifier}"


def utc(value: float | None) -> str | None:
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None

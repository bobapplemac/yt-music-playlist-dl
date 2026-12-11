import shutil
from pathlib import Path

from common import Failure, watch_url
from config import Config, private


class Quiet:
    def debug(self, _: str) -> None:
        pass

    def warning(self, _: str) -> None:
        pass

    def error(self, _: str) -> None:
        pass


def download(config: Config, canonical: str, job: Path, *, allow_video: bool = False) -> Path:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    max_bytes = 256 * 1024 * 1024

    def check_identity(info, *, incomplete=False):
        if info.get("id") != canonical or info.get("is_live"):
            return "unexpected media identity"
        return None

    def check_size(status):
        if status.get("downloaded_bytes", 0) > max_bytes:
            raise Failure("media_size_limit", blocked=True)

    options = {
        "format": "bestaudio/b" if allow_video else "bestaudio",
        "noplaylist": True, "outtmpl": str(job / "source.%(ext)s"),
        "socket_timeout": 8, "retries": 0, "fragment_retries": 0, "extractor_retries": 0,
        "file_access_retries": 0, "cachedir": False, "remote_components": [],
        "js_runtimes": {"deno": {}}, "allowed_extractors": ["youtube"], "logger": Quiet(),
        "quiet": True, "noprogress": True, "max_filesize": max_bytes,
        "match_filter": check_identity, "progress_hooks": [check_size],
    }
    if config.cookies.exists():
        private(config.cookies)
        local = job / "cookies.txt"
        shutil.copyfile(config.cookies, local)
        options["cookiefile"] = str(local)
    try:
        with YoutubeDL(options) as downloader:
            info = downloader.extract_info(watch_url(canonical), download=True)
            if (not info or info.get("id") != canonical or info.get("acodec") in (None, "none")
                    or (not allow_video and info.get("vcodec") != "none") or info.get("is_live")):
                raise Failure("media_source_identity_or_format")
            path = Path(downloader.prepare_filename(info))
    except DownloadError as error:
        diagnostic = str(error).casefold()
        if "429" in diagnostic or "rate limit" in diagnostic or "too many requests" in diagnostic:
            raise Failure("media_rate_limited", defer="media") from None
        if any(message in diagnostic for message in ("sign in", "login", "cookies", "403", "401")):
            raise Failure("media_auth_or_access", defer="media") from None
        raise Failure("media_extract_failed") from None
    if (path.parent != job or not path.is_file() or path.is_symlink()
            or not 0 < path.stat().st_size <= max_bytes):
        raise Failure("media_download_missing_or_invalid")
    return path

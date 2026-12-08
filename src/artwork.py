import io
import re
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, UnidentifiedImageError

from common import Failure

HOSTS = {"lh3.googleusercontent.com", "lh4.googleusercontent.com", "lh5.googleusercontent.com",
         "lh6.googleusercontent.com", "yt3.ggpht.com", "yt3.googleusercontent.com"}
MAX_BYTES = 8 * 1024 * 1024
MAX_EDGE = 3072


def safe_url(value: str, *, video_id: str | None = None) -> str:
    try:
        parsed = urlsplit(value)
        hosted = parsed.hostname in HOSTS if video_id is None else (
            parsed.hostname == "i.ytimg.com" and re.fullmatch(
                rf"/(?:vi|vi_webp)/{re.escape(video_id)}/[A-Za-z0-9_-]+\.(?:jpg|jpeg|webp)", parsed.path
            )
        )
        if (len(value) > 4096 or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value
                or parsed.scheme != "https" or not hosted
                or parsed.port not in (None, 443) or parsed.username is not None
                or parsed.password is not None or not parsed.path.startswith("/") or parsed.fragment):
            raise ValueError
    except ValueError:
        raise Failure("artwork_url_rejected") from None
    return value


def normalize(data: bytes, *, square: bool = True) -> tuple[bytes, tuple[int, int]]:
    if not data or len(data) > MAX_BYTES:
        raise Failure("artwork_size")
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            width, height = image.size
            if ((square and width != height) or not 1 <= min(width, height)
                    or max(width, height) > MAX_EDGE or getattr(image, "is_animated", False)):
                raise Failure("artwork_not_square_or_too_large")
            image.load()
            file = io.BytesIO()
            rgb = image.convert("RGB")
            rgb.save(file, format="JPEG", quality=93)
            return file.getvalue(), (width, height)
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        raise Failure("artwork_invalid_image") from None


def fetch_one(session: requests.Session, raw: str, *, video_id: str | None = None
              ) -> tuple[bytes, tuple[int, int]]:
    url = safe_url(raw, video_id=video_id)
    for _ in range(4):
        with session.get(url, stream=True, allow_redirects=False, timeout=(5, 8)) as response:
            if response.is_redirect:
                url = safe_url(urljoin(url, response.headers["Location"]), video_id=video_id)
                continue
            if response.status_code == 429:
                raise Failure("artwork_rate_limited", defer="artwork")
            if response.status_code != 200:
                raise Failure("artwork_http_error")
            if response.headers.get("Content-Type", "").split(";")[0].lower() not in {
                "image/jpeg", "image/png", "image/webp",
            }:
                raise Failure("artwork_content_type")
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise Failure("artwork_size")
            return normalize(data, square=video_id is None)
    raise Failure("artwork_redirect_limit")


def fetch(urls: tuple[str, ...], *, video_id: str | None = None) -> tuple[bytes, tuple[int, int]]:
    error = Failure("artwork_missing")
    with requests.Session() as session:
        session.trust_env = False
        for url in urls:
            try:
                return fetch_one(session, url, video_id=video_id)
            except requests.RequestException:
                error = Failure("artwork_network")
            except Failure as failed:
                if failed.defer:
                    raise
                error = failed
    raise error

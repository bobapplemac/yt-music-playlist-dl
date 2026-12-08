import io
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, UnidentifiedImageError

from common import Failure

HOSTS = {"lh3.googleusercontent.com", "lh4.googleusercontent.com", "lh5.googleusercontent.com",
         "lh6.googleusercontent.com", "yt3.ggpht.com", "yt3.googleusercontent.com"}
MAX_BYTES = 8 * 1024 * 1024
MAX_EDGE = 3072


def safe_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if (len(value) > 4096 or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value
                or parsed.scheme != "https" or parsed.hostname not in HOSTS
                or parsed.port not in (None, 443) or parsed.username is not None
                or parsed.password is not None or not parsed.path.startswith("/") or parsed.fragment):
            raise ValueError
    except ValueError:
        raise Failure("artwork_url_rejected") from None
    return value


def normalize(data: bytes) -> tuple[bytes, int]:
    if not data or len(data) > MAX_BYTES:
        raise Failure("artwork_size")
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            width, height = image.size
            if width != height or not 1 <= width <= MAX_EDGE or getattr(image, "is_animated", False):
                raise Failure("artwork_not_square_or_too_large")
            image.load()
            file = io.BytesIO()
            rgb = image.convert("RGB")
            rgb.save(file, format="JPEG", quality=93)
            return file.getvalue(), width
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        raise Failure("artwork_invalid_image") from None


def fetch_one(session: requests.Session, raw: str) -> tuple[bytes, int]:
    url = safe_url(raw)
    for _ in range(4):
        with session.get(url, stream=True, allow_redirects=False, timeout=(5, 8)) as response:
            if response.is_redirect:
                url = safe_url(urljoin(url, response.headers["Location"]))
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
            return normalize(data)
    raise Failure("artwork_redirect_limit")


def fetch(urls: tuple[str, ...]) -> tuple[bytes, int]:
    error = Failure("artwork_missing")
    with requests.Session() as session:
        session.trust_env = False
        for url in urls:
            try:
                return fetch_one(session, url)
            except requests.RequestException:
                error = Failure("artwork_network")
            except Failure as failed:
                if failed.defer:
                    raise
                error = failed
    raise error

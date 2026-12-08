import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from common import Failure


def push_url(base: str, up: bool, message: str, elapsed_ms: int) -> str:
    url = urlsplit(base)
    existing = [(key, value) for key, value in parse_qsl(url.query, keep_blank_values=True)
                if key not in {"status", "msg", "ping"}]
    safe = re.sub(r"[^A-Za-z0-9 _=.,-]", " ", message)[:180]
    query = urlencode(existing + [("status", "up" if up else "down"), ("msg", safe), ("ping", str(elapsed_ms))])
    return urlunsplit(url._replace(query=query))


def push(base: str, up: bool, message: str, elapsed_ms: int) -> None:
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(push_url(base, up, message, elapsed_ms), timeout=(3, 5),
                             allow_redirects=False, stream=True) as response:
                if response.status_code == 200:
                    data = bytearray()
                    for chunk in response.iter_content(4096):
                        data.extend(chunk)
                        if len(data) > 16384:
                            break
                    if len(data) <= 16384 and json.loads(data).get("ok") is True:
                        return
    except (requests.RequestException, ValueError, AttributeError):
        pass
    raise Failure("kuma_push_failed")

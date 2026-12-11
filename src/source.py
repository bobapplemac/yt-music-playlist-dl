import logging
from collections.abc import Callable
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from config import Config
    from ytmusicapi import YTMusic

from common import Failure, video_id

Row = dict[str, Any]
LOG = logging.getLogger(__name__)
NON_MUSIC_PAGE = "MUSIC_PAGE_TYPE_NON_MUSIC_AUDIO_TRACK_PAGE"


def mapping(value: Any) -> Row:
    return value if isinstance(value, dict) else {}


def snapshot_rows(rows: Any, limit: int | None) -> tuple[list[Row], int]:
    if not isinstance(rows, list):
        raise Failure("playlist_schema")
    unique = {}
    unavailable = 0
    for row in rows[:limit]:
        if not isinstance(row, dict) or "videoId" not in row:
            raise Failure("playlist_row_schema")
        identifier = row["videoId"]
        if identifier is None and row.get("isAvailable") is False:
            unavailable += 1
        elif not video_id(identifier):
            raise Failure("playlist_row_id")
        elif identifier not in unique:
            unique[identifier] = {
                key: row[key] for key in (
                    "videoId", "videoType", "title", "artists", "album", "duration_seconds",
                    "isAvailable", "non_music", "thumbnails",
                ) if key in row
            }
    return list(unique.values()), unavailable


def strict_pages(
    initial: Row, follow: Callable[[str], Row], parse: Callable[[Row], Row],
    cursor: Callable[[list[Row]], str | None], limit: int | None,
) -> list[Row]:
    from ytmusicapi.continuations import CONTINUATION_ITEMS
    from ytmusicapi.navigation import MRLIR, nav

    page = initial.get("contents")
    seen = set()
    rows = []
    while True:
        if not isinstance(page, list):
            raise Failure("playlist_page_schema")
        for index, item in enumerate(page):
            if not isinstance(item, dict):
                raise Failure("playlist_page_schema")
            if MRLIR in item and "continuationItemRenderer" not in item:
                rows.append(parse(item[MRLIR]))
            elif "continuationItemRenderer" not in item or index != len(page) - 1:
                raise Failure("playlist_renderer_unknown")
        token = cursor(page) if page else None
        has_cursor = bool(page and "continuationItemRenderer" in page[-1])
        if (has_cursor != bool(token) or "continuations" in initial
                or (token is not None and (not isinstance(token, str) or token in seen))):
            raise Failure("playlist_cursor_invalid")
        if token is None or (limit is not None and len(rows) >= limit):
            return rows[:limit]
        seen.add(token)
        page = nav(follow(token), CONTINUATION_ITEMS, True)
        if not isinstance(page, list) or not page:
            raise Failure("playlist_continuation_incomplete")


def browser_auth(config: "Config") -> str:
    """Use only manually maintained browser headers. No token refresh is performed."""
    import json

    from config import private

    private(config.auth_file)
    try:
        document = json.loads(config.auth_file.read_text(encoding="utf-8"))
        if (not isinstance(document, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                     for k, v in document.items())):
            raise ValueError
        headers = {key.lower(): value for key, value in document.items()}
        if ("__Secure-3PAPISID=" not in headers.get("cookie", "")
                or not headers.get("authorization", "").startswith("SAPISIDHASH ")
                or any("\r" in header or "\n" in header for header in headers.values())):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise Failure("playlist_credentials_invalid", defer="playlist") from None
    return str(config.auth_file)


def music_client(config: "Config") -> "YTMusic":
    import requests
    from ytmusicapi import YTMusic

    auth = browser_auth(config)

    class Session(requests.Session):
        def request(self, method, url, **kwargs):
            kwargs.update(timeout=(5, 10), allow_redirects=False)
            response = super().request(method, url, **kwargs)
            if response.status_code == 429:
                raise Failure("playlist_rate_limited", defer="playlist")
            if response.status_code in (401, 403):
                raise Failure("playlist_auth_failed", defer="playlist")
            if 300 <= response.status_code < 400:
                raise Failure("playlist_redirect")
            response.raise_for_status()
            return response

    session = Session()
    session.trust_env = False
    try:
        return YTMusic(auth, requests_session=session, language="en")
    except Failure:
        raise
    except Exception:
        raise Failure("playlist_credentials_invalid", defer="playlist") from None


def playlist_rows(client: "YTMusic", playlist: str, limit: int | None) -> tuple[list[Row], bool]:
    from ytmusicapi.continuations import get_continuation_token
    from ytmusicapi.navigation import (
        CONTENT, EDITABLE_PLAYLIST_DETAIL_HEADER, HEADER, PAGE_TYPE, PLAYLIST_ID,
        RESPONSIVE_HEADER, SECTION, SECTION_LIST_ITEM, TAB_CONTENT, TWO_COLUMN_RENDERER,
        WATCH_PLAYLIST_ID, find_object_by_key, nav,
    )
    from ytmusicapi.parsers.playlists import parse_playlist_header_meta, parse_playlist_item

    def browse(body: Row) -> Row:
        return client._send_request("browse", body)

    response = browse({"browseId": "VL" + playlist})
    shelf_path = [*TWO_COLUMN_RENDERER, "secondaryContents", *SECTION, *CONTENT,
                  "musicPlaylistShelfRenderer"]
    shelf = nav(response, shelf_path)
    header_data = nav(response, [*TWO_COLUMN_RENDERER, *TAB_CONTENT, *SECTION_LIST_ITEM], True)
    editable = bool(header_data and EDITABLE_PLAYLIST_DETAIL_HEADER[0] in header_data)
    header_path = [*EDITABLE_PLAYLIST_DETAIL_HEADER, *HEADER, *RESPONSIVE_HEADER] if editable else RESPONSIVE_HEADER
    header = nav(header_data, header_path, True) if header_data else None
    if editable:
        found = nav(header_data, [*EDITABLE_PLAYLIST_DETAIL_HEADER, *PLAYLIST_ID], True)
        if not isinstance(found, str) or found.removeprefix("VL") != playlist:
            raise Failure("playlist_identity_mismatch")
    elif header:
        button = find_object_by_key(header.get("buttons") or [], "musicPlayButtonRenderer")
        found = nav(button, ["musicPlayButtonRenderer", "playNavigationEndpoint", *WATCH_PLAYLIST_ID], True)
        if found and (not isinstance(found, str) or found.removeprefix("VL") != playlist):
            raise Failure("playlist_identity_mismatch")
    meta = parse_playlist_header_meta(header) if header else {}
    if not isinstance(shelf, dict):
        raise Failure("playlist_schema")
    if "contents" not in shelf and meta.get("trackCount") == 0:
        shelf = shelf | {"contents": []}

    def parse(item: Row) -> Row:
        row = parse_playlist_item(item, is_collaborative="collaborators" in meta)
        if row is None:  # Pinned parser explicitly drops the deleted-song placeholder.
            return {"videoId": None, "isAvailable": False}
        for column in item["flexColumns"]:
            endpoint = nav(column, ["musicResponsiveListItemFlexColumnRenderer", "text", "runs", 0,
                                    "navigationEndpoint", "browseEndpoint", *PAGE_TYPE], True)
            if endpoint == NON_MUSIC_PAGE:
                row["non_music"] = True
        return row

    rows = strict_pages(shelf, lambda token: browse({"continuation": token}), parse,
                        get_continuation_token, limit)
    expected = meta.get("trackCount")
    short = type(expected) is int and expected > len(rows) and (limit is None or len(rows) < limit)
    return rows, short


def playlist_snapshot(client: "YTMusic", playlist: str, limit: int | None) -> list[Row]:
    rows, short = playlist_rows(client, playlist, limit)
    if short:
        raise Failure("playlist_count_short")
    return rows


def liked_baseline(client: "YTMusic") -> tuple[list[Row], bool]:
    rows, short = playlist_rows(client, "LM", None)
    if short and not rows:
        raise Failure("playlist_count_short")
    return rows, not short

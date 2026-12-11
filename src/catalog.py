import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from common import Failure, video_id
from source import Row, mapping

ATV = "MUSIC_VIDEO_TYPE_ATV"
OMV = "MUSIC_VIDEO_TYPE_OMV"


def label(value: Any, *, limit: int = 512) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if unicodedata.category(c)[0] != "C" else " " for c in value).split())[:limit]


def normalized(value: Any) -> str:
    text = unicodedata.normalize("NFKC", label(value)).casefold()
    return " ".join(re.findall(r"[^\W_]+", text))


def artists(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        return ()
    names = tuple(label(mapping(artist).get("name")) for artist in value)
    return names if all(names) else ()


def artist_ids(value: Any) -> frozenset[str]:
    if not isinstance(value, list) or not value:
        return frozenset()
    ids = [mapping(artist).get("id") for artist in value]
    if not all(isinstance(identifier, str) and re.fullmatch(r"UC[A-Za-z0-9_-]{8,64}", identifier)
               for identifier in ids):
        return frozenset()
    return frozenset(ids)


def number(value: Any) -> int | None:
    return value if type(value) is int and 0 < value < 10000 else None


def seconds(value: Any) -> float:
    if type(value) in (float, int) and math.isfinite(value) and 0 < value <= 86400:
        return float(value)
    return 0.0


def within_duration(actual: float, expected: float) -> bool:
    return abs(actual - expected) <= max(5, expected * 0.03)


@dataclass(frozen=True)
class Track:
    canonical: str
    title: str
    artists: tuple[str, ...]
    album: str
    album_artists: tuple[str, ...]
    duration: float
    artwork: tuple[str, ...]
    track: int | None = None
    track_total: int | None = None
    date: str | None = None
    local_single_album: bool = False
    original_video: bool = False


def player(client, identifier: str) -> Row:
    details = mapping(mapping(client.get_song(identifier)).get("videoDetails"))
    if details.get("videoId") != identifier:
        raise Failure("catalog_player_identity")
    return details


def candidates(client, row: Row) -> list[Row]:
    if not label(row.get("title")):
        raise Failure("catalog_title_missing")
    supplied = client.search(label(row["title"]), filter="songs", limit=30)
    if not isinstance(supplied, list) or any(not isinstance(result, dict) for result in supplied):
        raise Failure("catalog_search_schema")
    return [result for result in supplied if result.get("resultType") == "song"]


def resolve_alias(client, row: Row, duration: float) -> Row:
    identity = artist_ids(row.get("artists"))
    if not identity or not duration:
        raise Failure("omv_metadata_missing")
    title = normalized(row.get("title"))
    matches = {}
    incomplete = False
    for candidate in candidates(client, row):
        if normalized(candidate.get("title")) != title:
            continue
        candidate_ids = artist_ids(candidate.get("artists"))
        candidate_duration = seconds(candidate.get("duration_seconds"))
        if candidate_ids and candidate_ids != identity:
            continue
        if candidate_duration and abs(candidate_duration - duration) > max(3, 0.02 * duration):
            continue
        identifier = candidate.get("videoId")
        if not candidate_ids or not candidate_duration or not video_id(identifier):
            incomplete = True
            continue
        kind = candidate.get("videoType") or player(client, identifier).get("musicVideoType")
        if kind == ATV:
            if identifier == row["videoId"]:
                raise Failure("catalog_type_mismatch")
            matches[identifier] = candidate
        elif not kind:
            incomplete = True
    if len(matches) > 1:
        raise Failure("omv_ambiguous", blocked=True)
    if incomplete:
        raise Failure("omv_candidate_metadata_missing")
    if not matches:
        raise Failure("omv_no_confident_match", blocked=True)
    return next(iter(matches.values()))


def video_thumbnails(thumbnails: Any) -> tuple[str, ...]:
    pixels: dict[str, int] = {}
    for item in thumbnails if isinstance(thumbnails, list) else []:
        item = mapping(item)
        width, height = number(item.get("width")), number(item.get("height"))
        url = item.get("url")
        if width and height and isinstance(url, str):
            pixels[url] = max(pixels.get(url, 0), width * height)
    return tuple(sorted(pixels, key=pixels.__getitem__, reverse=True))


def approved_video(client, row: Row) -> Track:
    identifier = row["videoId"]
    details = player(client, identifier)
    title = label(details.get("title")) or label(row.get("title"))
    credit = label(details.get("author"))
    credited_artists = artists(row.get("artists")) or ((credit,) if credit else ())
    length = details.get("lengthSeconds")
    duration = seconds(int(length)) if isinstance(length, str) and re.fullmatch(r"[0-9]{1,5}", length) else 0
    duration = duration or seconds(row.get("duration_seconds"))
    if not title or not duration:
        raise Failure("approved_video_metadata_missing")
    album = label(mapping(row.get("album")).get("name"))
    artwork = tuple(dict.fromkeys(
        video_thumbnails(mapping(details.get("thumbnail")).get("thumbnails"))
        + video_thumbnails(row.get("thumbnails"))
    ))
    return Track(identifier, title, credited_artists, album or title,
                 () if album else credited_artists, duration, artwork,
                 local_single_album=not album, original_video=True)


# Catalog categorization and unavailable release metadata can be overridden
# by the operator's Liked Music signal. Identity, duration and network errors
# still fail through the usual validation and retry paths.
LIKED_ORIGINAL_FALLBACK = {
    "unsupported_catalog_type", "catalog_type_unknown", "omv_no_confident_match",
    "omv_resolution_disabled", "omv_ambiguous", "omv_metadata_missing",
    "omv_candidate_metadata_missing", "catalog_album_id_missing",
    "catalog_title_missing", "catalog_required_metadata_missing", "catalog_square_artwork_missing",
}


def resolve(client, row: Row, *, resolve_videos: bool, approved: bool = False,
            trusted: bool = False) -> Track | None:
    if row.get("non_music") is True:
        return approved_video(client, row) if trusted else None
    if approved:
        return approved_video(client, row)
    try:
        track = resolve_catalog(client, row, resolve_videos=resolve_videos)
    except Failure as error:
        if not trusted or error.code not in LIKED_ORIGINAL_FALLBACK:
            raise
        track = None
    return approved_video(client, row) if trusted and track is None else track


def resolve_catalog(client, row: Row, *, resolve_videos: bool) -> Track | None:
    identifier = row["videoId"]
    kind = row.get("videoType")
    duration = seconds(row.get("duration_seconds"))
    if not kind or (kind in (ATV, OMV) and not duration):
        details = player(client, identifier)
        player_type = details.get("musicVideoType")
        if kind and player_type and kind != player_type:
            raise Failure("catalog_type_mismatch")
        kind = kind or player_type
        length = details.get("lengthSeconds")
        duration = duration or (seconds(int(length)) if isinstance(length, str) and
                                re.fullmatch(r"[0-9]{1,5}", length) else 0)
    if kind == OMV:
        if not resolve_videos:
            raise Failure("omv_resolution_disabled", blocked=True)
        row = resolve_alias(client, row, duration)
        identifier = row["videoId"]
        duration = seconds(row.get("duration_seconds"))
    elif kind != ATV:
        if kind in {"MUSIC_VIDEO_TYPE_UGC", "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK",
                    "MUSIC_VIDEO_TYPE_OFFICIAL_SOURCE_MUSIC"}:
            raise Failure("unsupported_catalog_type", blocked=True)
        raise Failure("catalog_type_unknown")

    album_id = mapping(row.get("album")).get("id")
    if not isinstance(album_id, str) or not re.fullmatch(r"MPRE[A-Za-z0-9_-]{4,80}", album_id):
        same = [result for result in candidates(client, row) if result.get("videoId") == identifier]
        albums = {mapping(result.get("album")).get("id") for result in same
                  if isinstance(mapping(result.get("album")).get("id"), str)}
        if len(albums) != 1:
            raise Failure("catalog_album_id_missing")
        album_id = albums.pop()
        if not re.fullmatch(r"MPRE[A-Za-z0-9_-]{4,80}", album_id):
            raise Failure("catalog_album_id_invalid")
        row = same[0] | {key: value for key, value in row.items() if value is not None}
    album = mapping(client.get_album(album_id))
    listed = album.get("tracks")
    if not isinstance(listed, list) or any(not isinstance(item, dict) for item in listed):
        raise Failure("catalog_album_schema")
    matching = [item for item in listed if item.get("videoId") == identifier]
    if len(matching) != 1:
        raise Failure("catalog_album_track_identity")
    item = matching[0]
    title = label(item.get("title"))
    if normalized(row.get("title")) and normalized(title) != normalized(row["title"]):
        raise Failure("catalog_album_title_mismatch")
    album_artists = artists(album.get("artists"))
    track_artists = artists(row.get("artists"))
    if not track_artists:
        listed_artists = artists(item.get("artists"))
        if listed_artists != album_artists:
            track_artists = listed_artists
        else:
            credits = {
                artists(result.get("artists")) for result in candidates(client, row)
                if result.get("videoId") == identifier and artists(result.get("artists"))
            }
            if len(credits) == 1:
                track_artists = credits.pop()
    album_title = label(album.get("title"))
    listed_duration = seconds(item.get("duration_seconds"))
    if listed_duration and duration and not within_duration(listed_duration, duration):
        raise Failure("catalog_album_duration_mismatch")
    duration = listed_duration or duration
    if not all((title, track_artists, album_title, album_artists, duration)):
        raise Failure("catalog_required_metadata_missing")
    thumbs = album.get("thumbnails")
    square = {}
    for thumb in thumbs if isinstance(thumbs, list) else []:
        thumb = mapping(thumb)
        width = number(thumb.get("width"))
        url = thumb.get("url")
        if width and thumb.get("height") == width and isinstance(url, str):
            square[url] = width
    if not square:
        raise Failure("catalog_square_artwork_missing")
    year = album.get("year")
    date = str(year) if type(year) in (str, int) and re.fullmatch(r"[1-9][0-9]{3}", str(year)) else None
    track_number = number(item.get("trackNumber"))
    track_total = number(album.get("trackCount"))
    if track_total and track_number and track_number > track_total:
        track_total = None
    return Track(identifier, title, track_artists, album_title, album_artists, duration,
                 tuple(sorted(square, key=square.get, reverse=True)), track_number, track_total, date)

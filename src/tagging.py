import base64
from pathlib import Path
from typing import BinaryIO

from mutagen import File
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, TALB, TDRC, TIT2, TLEN, TPE1, TPE2, TRCK, TXXX, WXXX, ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.mp3 import MP3
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from catalog import Track
from common import Failure, watch_url


ALBUM_SOURCE = "single_title_fallback"
MP4_ALBUM_SOURCE = "----:com.apple.iTunes:ALBUM_SOURCE"
VORBIS_TYPES = {".opus": OggOpus, ".ogg": OggVorbis, ".flac": FLAC}


def vorbis_file(path: Path):
    return VORBIS_TYPES[path.suffix](path)


def matches_source(stream: BinaryIO, suffix: str, identifier: str) -> bool:
    if suffix == ".m4a":
        audio = MP4(stream)
        matches = audio.get("----:com.apple.iTunes:SOURCE_VIDEO_ID") == [identifier.encode()]
    elif suffix == ".mp3":
        audio = MP3(stream)
        frame = audio.tags.get("TXXX:SOURCE_VIDEO_ID") if audio.tags is not None else None
        matches = frame is not None and frame.text == [identifier]
    else:
        audio = VORBIS_TYPES[suffix](stream)
        matches = audio.get("source_video_id") == [identifier]
    return matches and audio.info.length > 0


def picture(cover: bytes, dimensions: tuple[int, int]) -> Picture:
    image = Picture()
    image.type, image.mime, image.width, image.height, image.depth, image.data = (
        3, "image/jpeg", *dimensions, 24, cover,
    )
    return image


def mp4_values(track: Track) -> dict:
    values = {
        "\xa9nam": [track.title],
        "----:com.apple.iTunes:SOURCE_VIDEO_ID": [track.canonical.encode()],
        "----:com.apple.iTunes:SOURCE_URL": [watch_url(track.canonical).encode()],
        "----:com.apple.iTunes:DURATION_MS": [str(round(track.duration * 1000)).encode()],
    }
    for key, item in (("\xa9ART", track.artists), ("\xa9alb", (track.album,) if track.album else ()),
                      ("aART", track.album_artists)):
        if item:
            values[key] = list(item)
    if track.local_single_album:
        values[MP4_ALBUM_SOURCE] = [ALBUM_SOURCE.encode()]
    if track.date:
        values["\xa9day"] = [track.date]
    if track.track or track.track_total:
        values["trkn"] = [(track.track or 0, track.track_total or 0)]
    return values


def id3_frames(track: Track) -> list:
    frames = [
        TIT2(encoding=3, text=[track.title]),
        TXXX(encoding=3, desc="SOURCE_VIDEO_ID", text=[track.canonical]),
        WXXX(encoding=3, desc="SOURCE_URL", url=watch_url(track.canonical)),
        TLEN(encoding=3, text=[str(round(track.duration * 1000))]),
    ]
    if track.artists:
        frames.append(TPE1(encoding=3, text=list(track.artists)))
    if track.album:
        frames.append(TALB(encoding=3, text=[track.album]))
    if track.album_artists:
        frames.append(TPE2(encoding=3, text=list(track.album_artists)))
    if track.local_single_album:
        frames.append(TXXX(encoding=3, desc="ALBUM_SOURCE", text=[ALBUM_SOURCE]))
    if track.track:
        value = str(track.track) + (f"/{track.track_total}" if track.track_total else "")
        frames.append(TRCK(encoding=3, text=[value]))
    elif track.track_total:
        frames.append(TXXX(encoding=3, desc="TRACKTOTAL", text=[str(track.track_total)]))
    if track.date:
        frames.append(TDRC(encoding=3, text=[track.date]))
    return frames


def vorbis_values(track: Track) -> dict[str, list[str]]:
    values = {
        "title": [track.title],
        "source_video_id": [track.canonical], "source_url": [watch_url(track.canonical)],
        "duration_ms": [str(round(track.duration * 1000))],
    }
    for key, item in (("artist", track.artists), ("album", (track.album,) if track.album else ()),
                      ("albumartist", track.album_artists)):
        if item:
            values[key] = list(item)
    if track.local_single_album:
        values["album_source"] = [ALBUM_SOURCE]
    for key, value in (("tracknumber", track.track), ("tracktotal", track.track_total), ("date", track.date)):
        if value is not None:
            values[key] = [str(value)]
    return values


def tag(path: Path, track: Track, cover: bytes | None, dimensions: tuple[int, int]) -> None:
    if path.suffix == ".m4a":
        audio = MP4(path)
        values = mp4_values(track)
        audio.update(values)
        if cover is not None:
            audio["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        audio.save()
        read = MP4(path)
        actual = read.get("covr", [])
        valid_cover = not actual if cover is None else (
            len(actual) == 1 and actual[0].imageformat == MP4Cover.FORMAT_JPEG and actual[0] == cover
        )
        valid = valid_cover and all(read.get(key) == item for key, item in values.items())
    elif path.suffix == ".mp3":
        tags = ID3()
        frames = id3_frames(track)
        for frame in frames:
            tags.add(frame)
        if cover is not None:
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
        tags.save(path, v2_version=4)
        read = ID3(path)
        actual = read.getall("APIC")
        valid_cover = not actual if cover is None else (
            len(actual) == 1 and actual[0].data == cover and actual[0].type == 3 and actual[0].mime == "image/jpeg"
        )
        valid = valid_cover and all(read.get(frame.HashKey) == frame for frame in frames)
    else:
        audio = vorbis_file(path)
        values = vorbis_values(track)
        audio.update(values)
        image = picture(cover, dimensions) if cover is not None else None
        if path.suffix == ".flac":
            audio.clear_pictures()
            if image is not None:
                audio.add_picture(image)
        elif image is not None:
            values["metadata_block_picture"] = [base64.b64encode(image.write()).decode("ascii")]
            audio["metadata_block_picture"] = values["metadata_block_picture"]
        audio.save()
        read = vorbis_file(path)
        if path.suffix == ".flac":
            pictures = [item.write() for item in read.pictures]
            valid_cover = pictures == ([image.write()] if image is not None else [])
        else:
            valid_cover = image is not None or "metadata_block_picture" not in read
        valid = valid_cover and all(read.get(key) == item for key, item in values.items())
    if not valid:
        raise Failure("tag_readback_mismatch")


def add_front_cover(path: Path, cover: bytes, dimensions: tuple[int, int]) -> bool:
    """Add a front cover to a staged file without changing existing tags."""
    if path.suffix == ".m4a":
        audio = MP4(path)
        if audio.get("covr"):
            return False
        audio["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        audio.save()
        actual = MP4(path).get("covr", [])
        valid = actual == [cover] and actual[0].imageformat == MP4Cover.FORMAT_JPEG
    elif path.suffix == ".mp3":
        tags = ID3(path)
        if tags.getall("APIC"):
            return False
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
        tags.save(path, v2_version=4)
        actual = ID3(path).getall("APIC")
        valid = len(actual) == 1 and actual[0].data == cover and actual[0].type == 3
    else:
        audio = vorbis_file(path)
        image = picture(cover, dimensions)
        if path.suffix == ".flac":
            if audio.pictures:
                return False
            audio.add_picture(image)
            audio.save()
            valid = [item.write() for item in FLAC(path).pictures] == [image.write()]
        else:
            if audio.get("metadata_block_picture"):
                return False
            encoded = [base64.b64encode(image.write()).decode("ascii")]
            audio["metadata_block_picture"] = encoded
            audio.save()
            valid = vorbis_file(path).get("metadata_block_picture") == encoded
    if not valid:
        raise Failure("artwork_readback_mismatch")
    return True


def add_local_single_album(path: Path) -> bool:
    """Add a local album to an already tagged, staged file without touching its other fields."""
    audio = File(path, easy=True)
    if audio is None:
        raise Failure("single_album_file_type")
    if audio.get("album"):
        return False
    title = audio.get("title", [])
    if not title:
        raise Failure("single_album_title_missing")
    artist = audio.get("artist", [])
    audio["album"] = title
    if artist:
        audio["albumartist"] = artist
    audio.save()
    if path.suffix == ".m4a":
        tagged = MP4(path)
        tagged[MP4_ALBUM_SOURCE] = [ALBUM_SOURCE.encode()]
        tagged.save()
    elif path.suffix == ".mp3":
        tagged = ID3(path)
        tagged.add(TXXX(encoding=3, desc="ALBUM_SOURCE", text=[ALBUM_SOURCE]))
        tagged.save(path, v2_version=4)
    else:
        tagged = vorbis_file(path)
        tagged["album_source"] = [ALBUM_SOURCE]
        tagged.save()
    read = File(path, easy=True)
    if read.get("album") != title or (artist and read.get("albumartist") != artist):
        raise Failure("single_album_readback_mismatch")
    return True

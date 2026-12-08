import base64
from pathlib import Path

from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, TALB, TDRC, TIT2, TLEN, TPE1, TPE2, TRCK, TXXX, WXXX, ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from catalog import Track
from common import Failure, watch_url


def vorbis_file(path: Path):
    return {".opus": OggOpus, ".ogg": OggVorbis, ".flac": FLAC}[path.suffix](path)


def picture(cover: bytes, edge: int) -> Picture:
    image = Picture()
    image.type, image.mime, image.width, image.height, image.depth, image.data = (
        3, "image/jpeg", edge, edge, 24, cover,
    )
    return image


def mp4_values(track: Track) -> dict:
    values = {
        "\xa9nam": [track.title], "\xa9ART": list(track.artists),
        "\xa9alb": [track.album], "aART": list(track.album_artists),
        "----:com.apple.iTunes:SOURCE_VIDEO_ID": [track.canonical.encode()],
        "----:com.apple.iTunes:SOURCE_URL": [watch_url(track.canonical).encode()],
        "----:com.apple.iTunes:DURATION_MS": [str(round(track.duration * 1000)).encode()],
    }
    if track.date:
        values["\xa9day"] = [track.date]
    if track.track or track.track_total:
        values["trkn"] = [(track.track or 0, track.track_total or 0)]
    return values


def id3_frames(track: Track) -> list:
    frames = [
        TIT2(encoding=3, text=[track.title]), TPE1(encoding=3, text=list(track.artists)),
        TALB(encoding=3, text=[track.album]), TPE2(encoding=3, text=list(track.album_artists)),
        TXXX(encoding=3, desc="SOURCE_VIDEO_ID", text=[track.canonical]),
        WXXX(encoding=3, desc="SOURCE_URL", url=watch_url(track.canonical)),
        TLEN(encoding=3, text=[str(round(track.duration * 1000))]),
    ]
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
        "title": [track.title], "artist": list(track.artists),
        "album": [track.album], "albumartist": list(track.album_artists),
        "source_video_id": [track.canonical], "source_url": [watch_url(track.canonical)],
        "duration_ms": [str(round(track.duration * 1000))],
    }
    for key, value in (("tracknumber", track.track), ("tracktotal", track.track_total), ("date", track.date)):
        if value is not None:
            values[key] = [str(value)]
    return values


def tag(path: Path, track: Track, cover: bytes, edge: int) -> None:
    if path.suffix == ".m4a":
        audio = MP4(path)
        values = mp4_values(track)
        image = MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)
        audio.update(values | {"covr": [image]})
        audio.save()
        read = MP4(path)
        actual = read.get("covr", [])
        valid = (len(actual) == 1 and actual[0].imageformat == MP4Cover.FORMAT_JPEG
                 and actual[0] == cover and all(read.get(key) == item for key, item in values.items()))
    elif path.suffix == ".mp3":
        tags = ID3()
        frames = id3_frames(track)
        image = APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover)
        for frame in [*frames, image]:
            tags.add(frame)
        tags.save(path, v2_version=4)
        read = ID3(path)
        actual = read.get(image.HashKey)
        valid = (actual is not None and actual.data == cover and actual.type == 3
                 and actual.mime == "image/jpeg"
                 and all(read.get(frame.HashKey) == frame for frame in frames))
    else:
        audio = vorbis_file(path)
        values = vorbis_values(track)
        image = picture(cover, edge)
        encoded = base64.b64encode(image.write()).decode("ascii")
        audio.update(values)
        if path.suffix == ".flac":
            audio.clear_pictures()
            audio.add_picture(image)
        else:
            audio["metadata_block_picture"] = [encoded]
        audio.save()
        read = vorbis_file(path)
        if path.suffix == ".flac":
            actual = read.pictures
            valid_cover = len(actual) == 1 and actual[0].write() == image.write()
        else:
            valid_cover = read.get("metadata_block_picture") == [encoded]
        valid = valid_cover and all(read.get(key) == item for key, item in values.items())
    if not valid:
        raise Failure("tag_readback_mismatch")

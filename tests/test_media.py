import base64
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from artwork import normalize, safe_url
from catalog import ATV, OMV, Track, resolve, resolve_alias
from common import Failure
from delivery import find_existing
from media import check_aac_encoder, filename, probe, process
from source import VIDEO_TYPES, snapshot_rows
from worker import dispatch

AUDIO = "aaaaaaaaaaa"
VIDEO = "vvvvvvvvvvv"
PERSON = [{"name": "First Artist", "id": "UC11111111"}, {"name": "Second Artist", "id": "UC22222222"}]
ART_URL = "https://lh3.googleusercontent.com/synthetic"
ROW = {"videoId": AUDIO, "videoType": ATV, "title": "Song (Live)", "artists": PERSON, "duration_seconds": 2,
       "album": {"id": "MPREfixture"}}


class CatalogFixture:
    def __init__(self, songs=None):
        self.songs = [ROW | {"resultType": "song"}] if songs is None else songs

    def get_song(self, video_id):
        return {"videoDetails": {"videoId": video_id}}

    def search(self, title, *, filter, limit):
        return self.songs

    def get_album(self, identifier):
        return {"title": "A Compilation", "artists": [{"name": "Various Artists", "id": None}],
                "trackCount": 19, "year": "2025", "tracks": [ROW | {"trackNumber": 4}],
                "thumbnails": [{"width": 64, "height": 64, "url": ART_URL},
                               {"width": 32, "height": 32, "url": ART_URL + "smaller"}]}


class CatalogTests(unittest.TestCase):
    def test_A10_catalog_dispositions(self):
        client = CatalogFixture()
        track, category = resolve(client, ROW, included=frozenset(VIDEO_TYPES))
        self.assertEqual((track.canonical, category), (AUDIO, "ATV"))
        for key in ("ATV", "OMV", "UGC", "OFFICIAL_SOURCE_MUSIC", "FUTURE_TYPE"):
            with self.subTest(key=key):
                row = ROW | {"videoType": "MUSIC_VIDEO_TYPE_" + key}
                self.assertEqual(resolve(client, row, included=frozenset()), (None, key if key in VIDEO_TYPES else "OTHER"))
        with patch.object(client, "get_song", side_effect=Failure("playlist_rate_limited")):
            with self.assertRaisesRegex(Failure, "playlist_rate_limited"):
                resolve(client, ROW | {"videoType": None}, included=frozenset({"OTHER"}))

    def test_approved_video_uses_original_id_and_channel(self):
        client = CatalogFixture()
        with patch.object(client, "get_song", return_value={"videoDetails": {
            "videoId": VIDEO, "title": "Synthetic remix", "lengthSeconds": "2", "author": "Fixture channel",
        }}), patch.object(client, "search", side_effect=AssertionError("unexpected alias search")):
            track, category = resolve(client, {"videoId": VIDEO, "videoType": OMV},
                                      included=frozenset(VIDEO_TYPES), approved=True)
        self.assertEqual(category, "OMV")
        self.assertEqual((track.canonical, track.title, track.artists),
                         (VIDEO, "Synthetic remix", ("Fixture channel",)))
        self.assertEqual((track.album, track.album_artists, track.artwork),
                         ("Synthetic remix", ("Fixture channel",), ()))
        self.assertTrue(track.local_single_album)

    def test_all_types_preserve_alias_and_fall_back_to_original_audio(self):
        original = ROW | {"videoId": VIDEO, "videoType": OMV}
        self.assertEqual(resolve(CatalogFixture(), original, included=frozenset(VIDEO_TYPES))[0].canonical, AUDIO)
        client = CatalogFixture([])
        response = {"videoDetails": {"videoId": VIDEO, "title": "Synthetic video", "lengthSeconds": "2"}}
        with patch.object(client, "get_song", return_value=response):
            for kind in (OMV, "MUSIC_VIDEO_TYPE_UGC", "MUSIC_VIDEO_TYPE_OFFICIAL_SOURCE_MUSIC", None):
                row = original | {"videoType": kind}
                resolved, _ = resolve(client, row, included=frozenset(VIDEO_TYPES))
                self.assertEqual((resolved.canonical, resolved.title), (VIDEO, "Synthetic video"))
        with patch.object(client, "get_song", return_value={"videoDetails": {"videoId": AUDIO}}):
            with self.assertRaisesRegex(Failure, "catalog_player_identity"):
                resolve(client, original, included=frozenset(VIDEO_TYPES))

    def test_original_video_uses_its_ranked_player_thumbnails(self):
        from unittest.mock import patch

        small = f"https://i.ytimg.com/vi/{VIDEO}/sddefault.jpg"
        large = f"https://i.ytimg.com/vi/{VIDEO}/hq720.jpg"
        response = {"videoDetails": {
            "videoId": VIDEO, "title": "Synthetic video", "lengthSeconds": "2",
            "thumbnail": {"thumbnails": [
                {"width": 400, "height": 225, "url": small},
                {"width": 800, "height": 450, "url": large},
                {"width": 853, "height": 480, "url": large},
            ]},
        }}
        client = CatalogFixture([])
        with patch.object(client, "get_song", return_value=response):
            track, _ = resolve(client, {"videoId": VIDEO}, included=frozenset(VIDEO_TYPES), approved=True)
        self.assertTrue(track.original_video)
        self.assertEqual(track.artwork, (large, small))
        self.assertEqual(safe_url(large, video_id=VIDEO), large)
        with self.assertRaisesRegex(Failure, "artwork_url_rejected"):
            safe_url(large, video_id=AUDIO)
        with self.assertRaisesRegex(Failure, "artwork_url_rejected"):
            safe_url(large)

    def test_regular_video_uses_channel_and_playlist_thumbnail(self):
        thumbnail = f"https://i.ytimg.com/vi/{VIDEO}/hqdefault.jpg"
        row = snapshot_rows([{
            "videoId": VIDEO, "non_music": True,
            "thumbnails": [{"url": thumbnail, "width": 480, "height": 360}],
        }], None)[0][0]
        response = {"videoDetails": {
            "videoId": VIDEO, "title": "A regular upload", "author": "Fixture channel", "lengthSeconds": "2",
        }}
        client = CatalogFixture([])
        with patch.object(client, "get_song", return_value=response):
            self.assertEqual(resolve(client, row, included=frozenset({"ATV"})), (None, "OTHER"))
            track, _ = resolve(client, row, included=frozenset(VIDEO_TYPES))
        self.assertEqual((track.canonical, track.title, track.artists, track.artwork),
                         (VIDEO, "A regular upload", ("Fixture channel",), (thumbnail,)))
        self.assertTrue(track.original_video)

    def test_A11_alias_requires_artist_identity_and_version(self):
        original = ROW | {"videoId": VIDEO, "videoType": OMV}
        self.assertEqual(resolve(CatalogFixture(), original, included=frozenset(VIDEO_TYPES))[0].canonical, AUDIO)
        self.assertEqual(resolve(CatalogFixture(), original, included=frozenset({"ATV"})), (None, "OMV"))
        for difference in ({"title": "Song"}, {"artists": [{"id": "UC33333333", "name": "First Artist"}]},
                           {"duration_seconds": 75}):
            with self.assertRaisesRegex(Failure, "omv_no_confident_match"):
                resolve_alias(CatalogFixture([ROW | {"resultType": "song"} | difference]), original, 2)


class MediaTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.track, _ = resolve(CatalogFixture(), ROW, included=frozenset(VIDEO_TYPES))
        art = io.BytesIO()
        Image.new("RGB", (64, 64), "teal").save(art, "PNG")
        self.cover, self.dimensions = normalize(art.getvalue())

    def tone(self, codec, name):
        result = self.folder / name
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=2", "-c:a", codec, str(result)], check=True)
        return result

    def media(self, source, codec="none", bitrate="320k"):
        return process(source, self.folder, self.track, self.cover, self.dimensions, codec=codec, bitrate=bitrate)

    def test_A12_compilation_and_multi_artist_tags(self):
        from mutagen.mp4 import MP4

        self.assertEqual(self.track.album_artists, ("Various Artists",))
        self.assertEqual(self.track.artwork[0], ART_URL)
        path, _ = self.media(self.tone("aac", "source.m4a"))
        tagged = MP4(path)
        self.assertEqual(tagged["\xa9ART"], ["First Artist", "Second Artist"])
        self.assertEqual(tagged["aART"], ["Various Artists"])
        self.assertEqual(tagged["trkn"], [(4, 19)])
        self.assertEqual(tagged["\xa9day"], ["2025"])
        self.assertNotIn("disk", tagged)

    def test_A13_codec_preservation_and_art_roundtrip(self):
        for encoder, name, codec, extension in (
            ("aac", "source.m4a", "aac", ".m4a"),
            ("libopus", "source.webm", "opus", ".opus"),
            ("libmp3lame", "source.mp3", "mp3", ".mp3"),
            ("flac", "source.flac", "flac", ".flac"),
            ("libvorbis", "source.ogg", "vorbis", ".ogg"),
        ):
            with self.subTest(codec=codec):
                source = self.tone(encoder, name)
                tagged, info = self.media(source)
                self.assertEqual((info.codec, tagged.suffix), (codec, extension))
                self.assertFalse(info.transcoded)
                self.assertEqual((info.cover_width, info.cover_height), (64, 64))
                self.assertAlmostEqual(info.duration, 2, delta=0.1)
                self.assertEqual(probe(tagged)[0], codec)
                watched = self.folder / filename(self.track, extension)
                tagged.rename(watched)
                self.assertEqual(dispatch("existing", SimpleNamespace(incoming=self.folder),
                                          [AUDIO, [watched.name]]), watched.name)
                wrongly_named = self.folder / watched.name.replace(AUDIO, VIDEO)
                watched.rename(wrongly_named)
                self.assertIsNone(find_existing(self.folder, VIDEO, [wrongly_named.name]))
                watched.symlink_to(wrongly_named)
                self.assertIsNone(find_existing(self.folder, AUDIO, [watched.name]))

    def test_approved_audio_can_omit_album_and_cover(self):
        from mutagen.oggopus import OggOpus

        track = Track(VIDEO, "Synthetic remix", ("Fixture artist",), "", (), 2, ())
        result, info = process(self.tone("libopus", "approved.webm"), self.folder, track,
                                   None, (0, 0), codec="none", bitrate="320k")
        read = OggOpus(result)
        self.assertEqual(info.codec, "opus")
        self.assertEqual((info.cover_width, info.cover_height), (0, 0))
        self.assertEqual(read["source_video_id"], [VIDEO])
        self.assertEqual(read["artist"], ["Fixture artist"])
        self.assertNotIn("album", read)
        self.assertNotIn("metadata_block_picture", read)

    def test_staged_retag_adds_local_single_album_and_keeps_provenance(self):
        from mutagen.oggopus import OggOpus
        from tagging import add_local_single_album

        track = Track(VIDEO, "Synthetic remix", ("Fixture artist",), "", (), 2, ())
        result, _ = process(self.tone("libopus", "retag.webm"), self.folder, track,
                               None, (0, 0), codec="none", bitrate="320k")
        self.assertTrue(add_local_single_album(result))
        self.assertFalse(add_local_single_album(result))
        read = OggOpus(result)
        self.assertEqual(read["album"], [track.title])
        self.assertEqual(read["albumartist"], list(track.artists))
        self.assertEqual(read["album_source"], ["single_title_fallback"])
        self.assertEqual(read["source_video_id"], [VIDEO])
        self.assertNotIn("metadata_block_picture", read)

    def test_rectangular_video_cover_round_trips_in_native_audio(self):
        from mutagen.flac import Picture
        from mutagen.oggopus import OggOpus
        from tagging import add_front_cover

        art = io.BytesIO()
        Image.new("RGB", (160, 90), "teal").save(art, "PNG")
        image_bytes = art.getvalue()
        with self.assertRaisesRegex(Failure, "artwork_not_square_or_too_large"):
            normalize(image_bytes)
        cover, dimensions = normalize(image_bytes, square=False)
        self.assertEqual(dimensions, (160, 90))
        track = Track(VIDEO, "Synthetic video", ("Fixture artist",), "", (), 2, ())
        original = self.tone("libopus", "video.webm")
        result, _ = process(original, self.folder, track, cover, dimensions, codec="none", bitrate="320k")
        read = OggOpus(result)
        saved = Picture(base64.b64decode(read["metadata_block_picture"][0]))
        self.assertEqual((saved.type, saved.width, saved.height, saved.data), (3, 160, 90, cover))
        result.unlink()
        result, _ = process(original, self.folder, track, None, (0, 0), codec="none", bitrate="320k")
        self.assertTrue(add_front_cover(result, cover, dimensions))
        self.assertFalse(add_front_cover(result, cover, dimensions))
        read = OggOpus(result)
        self.assertEqual(read["source_video_id"], [VIDEO])
        self.assertEqual(Picture(base64.b64decode(read["metadata_block_picture"][0])).write(), saved.write())

    def test_original_video_worker_extracts_audio_with_optional_thumbnail(self):
        from dataclasses import asdict

        from mutagen.mp4 import MP4

        config = SimpleNamespace(staging=self.folder, transcode_codec="none", transcode_bitrate="320k")
        job = self.folder / "job"
        job.mkdir()
        source = job / "source.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=size=32x32:duration=2",
            "-f", "lavfi", "-i", "sine=duration=2", "-c:v", "mpeg4", "-c:a", "aac", str(source),
        ], check=True)
        track = Track(VIDEO, "A regular upload", ("Fixture channel",), "", (), 2,
                      (f"https://i.ytimg.com/vi/{VIDEO}/hqdefault.jpg",), original_video=True)
        with self.assertRaisesRegex(Failure, "media_unexpected_stream"):
            probe(source)
        with patch("artwork.fetch", side_effect=Failure("artwork_http_error")) as fetch, \
                patch("acquisition.download", return_value=source) as download:
            name, info = dispatch("media", config, [asdict(track), str(job)])
        fetch.assert_called_once_with(track.artwork, video_id=VIDEO)
        download.assert_called_once_with(config, VIDEO, job)
        self.assertEqual(info["codec"], "aac")
        self.assertFalse(info["transcoded"])
        self.assertEqual((info["cover_width"], info["cover_height"]), (0, 0))
        self.assertEqual(probe(job / name)[0], "aac")
        audio = MP4(job / name)
        self.assertEqual(audio["\xa9nam"], [track.title])
        self.assertEqual(audio["\xa9ART"], list(track.artists))
        self.assertNotIn("covr", audio)

        image = io.BytesIO()
        Image.new("RGB", (160, 90), "teal").save(image, "PNG")
        cover, dimensions = normalize(image.getvalue(), square=False)
        (job / name).unlink()
        with patch("artwork.fetch", return_value=(cover, dimensions)), \
                patch("acquisition.download", return_value=source):
            name, info = dispatch("media", config, [asdict(track), str(job)])
        self.assertEqual(MP4(job / name)["covr"], [cover])
        self.assertEqual((info["cover_width"], info["cover_height"]), (160, 90))

    def test_A14_conversion_is_opt_in_with_requested_codec_and_bitrate(self):
        source = self.tone("pcm_s16le", "source.wav")
        with self.assertRaisesRegex(Failure, "media_native_codec_unsupported"):
            self.media(source)
        result, info = self.media(source, "mp3", "192k")
        self.assertEqual((result.suffix, info.codec), (".mp3", "mp3"))
        self.assertTrue(info.transcoded)
        stream_bitrate = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=bit_rate",
            "-of", "default=nw=1:nk=1", str(result),
        ], text=True).strip()
        self.assertEqual(int(stream_bitrate), 192000)
        with patch("media.command", return_value=b"older AAC encoder"):
            with self.assertRaisesRegex(Failure, "dependency_ffmpeg_aac_nmr_unavailable"):
                check_aac_encoder()

    def test_aac_nmr_standardizes_even_an_aac_source(self):
        check_aac_encoder()
        source = self.tone("aac", "source.m4a")
        output, info = self.media(source, "aac", "256k")
        self.assertEqual((output.suffix, info.codec), (".m4a", "aac"))
        self.assertTrue(info.transcoded)
        profile = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=profile",
            "-of", "default=nw=1:nk=1", str(output),
        ], text=True).strip()
        self.assertEqual(profile, "LC")

    def test_A15_corruption_bad_art_and_duration(self):
        with self.assertRaisesRegex(Failure, "artwork_invalid_image"):
            normalize(b"not an image")
        stray = self.folder / "corrupt.mp3"
        stray.write_bytes(b"not audio")
        with self.assertRaisesRegex(Failure, "media_tool_failed"):
            self.media(stray)
        source = self.tone("aac", "source.m4a")
        wrong = Track(AUDIO, "Movement", ("Artist",), "Album", ("Artist",), 100, (ART_URL,))
        with self.assertRaisesRegex(Failure, "media_catalog_duration_mismatch"):
            process(source, self.folder, wrong, self.cover, self.dimensions, codec="none", bitrate="320k")
        self.assertEqual(list(self.folder.glob("artifact.*")), [])

    def test_A16_hostile_metadata_and_artwork_url(self):
        track = Track(AUDIO, "../$(:>/tmp/evil)\x00\n" * 100, ("../",), "Album", ("Artist",), 2, ())
        name = filename(track, ".opus")
        self.assertNotIn("/", name)
        self.assertNotIn("$", name)
        self.assertLess(len(name), 150)
        self.assertTrue(name.endswith("[aaaaaaaaaaa].opus"))
        for url in ("http://lh3.googleusercontent.com/x", "https://lh3.googleusercontent.com@host/x",
                    "https://lh3.googleusercontent.com.evil.test/x", "https://127.0.0.1/x"):
            with self.subTest(url=url), self.assertRaisesRegex(Failure, "artwork_url_rejected"):
                safe_url(url)

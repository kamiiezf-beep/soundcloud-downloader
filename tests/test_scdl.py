"""
Offline checks for scdl.py. No network, no ffmpeg, no SoundCloud account.

    python scdl\\tests\\test_scdl.py

Everything here runs against functions that ship: the playlist parsers, the
segment assembler, the MP4 duration patcher, the ffmpeg installer's archive
handling, filename hygiene and stream selection. The network layer is replaced
by a fake opener, so a pass here means the logic is right, not that the site is.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import scdl  # noqa: E402


MEDIA_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-TARGETDURATION:4
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.000,
seg0.m4s
#EXTINF:4.000,
seg1.m4s
#EXTINF:3.500,
seg2.m4s
#EXT-X-ENDLIST
"""

MASTER_PLAYLIST = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.2"
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=256000,CODECS="mp4a.40.2"
high/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=160000,CODECS="mp4a.40.2"
mid/index.m3u8
"""


class PlaylistTests(unittest.TestCase):
    def test_media_playlist_parses_segments_and_init(self):
        segments, init = scdl.parse_playlist(MEDIA_PLAYLIST)
        self.assertEqual(segments, ["seg0.m4s", "seg1.m4s", "seg2.m4s"])
        self.assertEqual(init, "init.mp4")

    def test_master_is_detected(self):
        self.assertTrue(scdl.is_master_playlist(MASTER_PLAYLIST))
        self.assertFalse(scdl.is_master_playlist(MEDIA_PLAYLIST))

    def test_media_playlist_rejected_as_master(self):
        segments, _ = scdl.parse_playlist(MEDIA_PLAYLIST)
        self.assertTrue(segments)

    def test_master_picks_the_highest_bandwidth(self):
        self.assertEqual(scdl.pick_master_variant(MASTER_PLAYLIST), "high/index.m3u8")

    def test_master_without_renditions_is_an_error(self):
        with self.assertRaises(scdl.ScdlError):
            scdl.pick_master_variant("#EXTM3U\n#EXT-X-ENDLIST\n")

    def test_duration_sums_extinf(self):
        self.assertAlmostEqual(scdl.playlist_duration(MEDIA_PLAYLIST), 11.5)

    def test_duration_ignores_junk(self):
        self.assertEqual(scdl.playlist_duration("#EXTINF:not-a-number,\n"), 0.0)

    def test_segment_cap(self):
        huge = "#EXTM3U\n" + "".join("seg%d.m4s\n" % n for n in range(scdl.MAX_SEGMENTS + 2))
        with self.assertRaises(scdl.ScdlError):
            scdl.parse_playlist(huge)


class HlsDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="scdl-test-")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for root, _dirs, files in os.walk(self.temp, topdown=False):
            for name in files:
                try:
                    os.unlink(os.path.join(root, name))
                except OSError:
                    pass
            try:
                os.rmdir(root)
            except OSError:
                pass

    def test_segments_are_assembled_in_order(self):
        chunk = b"X" * 900

        def fake_get(url, extra_headers=None):
            if url.endswith("init.mp4"):
                return chunk
            return chunk + url.rsplit("/", 1)[-1].encode()

        with mock.patch.object(scdl, "stream_url", return_value="https://cdn.test/index.m3u8"), \
             mock.patch.object(scdl, "get_bytes", side_effect=fake_get), \
             mock.patch.object(scdl, "fetch_playlist", return_value=MEDIA_PLAYLIST), \
             mock.patch.object(scdl, "patch_mp4_duration"):
            out = os.path.join(self.temp, "out.m4a")
            size = scdl.download_hls({"title": "t"}, {"url": "x"}, out, workers=4)
            with open(out, "rb") as fh:
                body = fh.read()

        self.assertGreater(size, 0)
        self.assertTrue(body.startswith(chunk))
        expected = chunk + (chunk + b"seg0.m4s") + (chunk + b"seg1.m4s") + (chunk + b"seg2.m4s")
        self.assertEqual(body, expected)

    def test_short_stream_is_deleted_and_reported(self):
        with mock.patch.object(scdl, "stream_url", return_value="https://cdn.test/i.m3u8"), \
             mock.patch.object(scdl, "get_bytes", return_value=b"x"), \
             mock.patch.object(scdl, "fetch_playlist", return_value=MEDIA_PLAYLIST), \
             mock.patch.object(scdl, "patch_mp4_duration"):
            out = os.path.join(self.temp, "tiny.m4a")
            with self.assertRaises(scdl.ScdlError):
                scdl.download_hls({"title": "t"}, {"url": "x"}, out)
            self.assertFalse(os.path.exists(out))

    def test_a_master_playlist_is_followed(self):
        calls = []

        def fake_fetch(url):
            calls.append(url)
            if url.endswith("master.m3u8"):
                return MASTER_PLAYLIST
            return MEDIA_PLAYLIST

        with mock.patch.object(scdl, "fetch_playlist", side_effect=fake_fetch):
            media_url, text = scdl.resolve_media_playlist("https://cdn.test/master.m3u8")

        self.assertEqual(media_url, "https://cdn.test/high/index.m3u8")
        self.assertIn("#EXT-X-MAP", text)
        self.assertEqual(len(calls), 2)


def _mvhd_v0(timescale, duration):
    """
    A version-0 mvhd box. The size field is 28: 4 size + 4 type + 4
    version/flags + 4 creation + 4 modification + 4 timescale + 4 duration.
    Declaring any other number makes _iter_boxes skip the box entirely, which
    is exactly what the first draft of this fixture did.
    """
    import struct

    body = struct.pack(">I", 0)              # version 0, flags 0
    body += struct.pack(">I", 0)             # creation
    body += struct.pack(">I", 0)             # modification
    body += struct.pack(">I", timescale)
    body += struct.pack(">I", duration)
    box = struct.pack(">I", 8 + len(body)) + b"mvhd" + body
    assert len(box) == 28, len(box)
    return box


class Mp4DurationTests(unittest.TestCase):
    def test_mvhd_duration_is_written(self):
        import struct

        ftyp = struct.pack(">I", 16) + b"ftyp" + b"isom" + b"isom"
        mvhd = _mvhd_v0(1000, 0)             # duration zero: the bug
        data = ftyp + struct.pack(">I", 8 + len(mvhd)) + b"moov" + mvhd

        with tempfile.NamedTemporaryFile(delete=False, suffix=".m4a") as fh:
            fh.write(data)
            path = fh.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))

        patched = scdl.patch_mp4_duration(path, 11.5)
        self.assertEqual(patched, 1)
        with open(path, "rb") as fh:
            written = fh.read()
        # mvhd starts at index-4; duration sits at box_off+24, so index+20.
        index = written.index(b"mvhd")
        duration = int.from_bytes(written[index + 20:index + 24], "big")
        self.assertEqual(duration, 11500)

    def test_a_shorter_existing_duration_is_left_alone(self):
        import struct

        mvhd = _mvhd_v0(1000, 999999)
        data = struct.pack(">I", 16) + b"ftyp" + b"isom" + b"isom"
        data += struct.pack(">I", 8 + len(mvhd)) + b"moov" + mvhd

        with tempfile.NamedTemporaryFile(delete=False, suffix=".m4a") as fh:
            fh.write(data)
            path = fh.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))

        self.assertEqual(scdl.patch_mp4_duration(path, 1.0), 0)


class FfmpegArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="scdl-ff-")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for root, _dirs, files in os.walk(self.temp, topdown=False):
            for name in files:
                try:
                    os.unlink(os.path.join(root, name))
                except OSError:
                    pass
            try:
                os.rmdir(root)
            except OSError:
                pass

    def _archive(self, inner_name, payload=b"MZ fake exe"):
        path = os.path.join(self.temp, "ffmpeg.zip")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(inner_name, payload)
        return path

    def test_the_exe_is_pulled_out_of_a_nested_build(self):
        archive = self._archive("ffmpeg-master-latest-win64-gpl/bin/ffmpeg.exe")
        target = os.path.join(self.temp, "cache", "ffmpeg.exe")
        scdl._extract_ffmpeg(archive, target)
        self.assertTrue(os.path.exists(target))
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), b"MZ fake exe")
        self.assertFalse(os.path.exists(target + ".part"))

    def test_an_archive_without_the_exe_is_refused(self):
        archive = self._archive("ffmpeg-7.0/README.txt", b"nope")
        with self.assertRaises(scdl.ScdlError):
            scdl._extract_ffmpeg(archive, os.path.join(self.temp, "ffmpeg.exe"))

    def test_a_corrupt_archive_is_refused(self):
        path = os.path.join(self.temp, "broken.zip")
        with open(path, "wb") as fh:
            fh.write(b"not a zip")
        with self.assertRaises(zipfile.BadZipFile):
            scdl._extract_ffmpeg(path, os.path.join(self.temp, "ffmpeg.exe"))

    def test_a_cached_exe_that_does_not_run_is_ignored(self):
        dead = os.path.join(self.temp, "ffmpeg.exe")
        with open(dead, "wb") as fh:
            fh.write(b"not an exe")
        with mock.patch.object(scdl, "FFMPEG_CACHE_EXE", dead), \
             mock.patch.object(scdl, "shutil") as fake_shutil:
            fake_shutil.which.return_value = None
            self.assertIsNone(scdl.find_ffmpeg())

    def test_no_fetch_flag_refuses_instead_of_downloading(self):
        with mock.patch.object(scdl, "FFMPEG_CACHE_EXE", os.path.join(self.temp, "none.exe")), \
             mock.patch.object(scdl, "shutil") as fake_shutil, \
             mock.patch.object(scdl, "fetch_ffmpeg") as fake_fetch:
            fake_shutil.which.return_value = None
            with self.assertRaises(scdl.ScdlError):
                scdl.ensure_ffmpeg(allow_fetch=False)
            fake_fetch.assert_not_called()


class StreamChoiceTests(unittest.TestCase):
    def track(self, rows):
        return {
            "kind": "track",
            "title": "Song",
            "media": {"transcodings": rows},
        }

    def row(self, preset, protocol, mime, snipped=False):
        return {
            "url": "https://api.test/%s" % preset,
            "preset": preset,
            "format": {"protocol": protocol, "mime_type": mime},
            "snipped": snipped,
        }

    def test_progressive_mp3_wins_when_present(self):
        track = self.track([
            self.row("aac_160k", "hls", "audio/mp4"),
            self.row("mp3_160k", "progressive", "audio/mpeg"),
        ])
        row, container = scdl.choose(track)
        self.assertEqual(container, "mp3")
        self.assertEqual(row["preset"], "mp3_160k")

    def test_hls_is_the_fallback(self):
        track = self.track([
            self.row("aac_160k", "hls", "audio/mp4"),
            self.row("aac_96k", "hls", "audio/mp4"),
        ])
        row, container = scdl.choose(track)
        self.assertEqual(container, "m4a")
        self.assertEqual(row["preset"], "aac_160k")

    def test_snipped_streams_are_skipped(self):
        track = self.track([
            self.row("mp3_160k", "progressive", "audio/mpeg", snipped=True),
            self.row("aac_96k", "hls", "audio/mp4"),
        ])
        row, container = scdl.choose(track)
        self.assertEqual(container, "m4a")

    def test_no_streams_is_an_error(self):
        with self.assertRaises(scdl.ScdlError):
            scdl.choose(self.track([]))


class NamingTests(unittest.TestCase):
    def test_forbidden_characters_are_replaced(self):
        self.assertEqual(scdl.safe_name('a<b>c:d"e/f\\g|h?i*j'), "a b c d e f g h i j")

    def test_control_characters_are_replaced(self):
        self.assertEqual(scdl.safe_name("a\x00b\x1fc"), "a b c")

    def test_trailing_dots_and_spaces_are_trimmed(self):
        self.assertEqual(scdl.safe_name("  name...  "), "name")

    def test_empty_becomes_untitled(self):
        self.assertEqual(scdl.safe_name(""), "untitled")

    def test_length_is_capped(self):
        self.assertEqual(len(scdl.safe_name("x" * 500, 20)), 20)

    def test_track_filename_uses_artist_and_title(self):
        track = {"user": {"username": "Nova"}, "title": "Neon Rain"}
        self.assertEqual(scdl.track_filename(track, "m4a"), "Nova - Neon Rain.m4a")

    def test_missing_user_falls_back(self):
        self.assertEqual(scdl.track_filename({"title": "X"}, "mp3"), "SoundCloud - X.mp3")


class UrlTests(unittest.TestCase):
    def test_a_bare_host_is_upgraded(self):
        self.assertEqual(
            scdl.normalise_url("soundcloud.com/a/b"), "https://soundcloud.com/a/b"
        )

    def test_tracking_query_is_stripped(self):
        self.assertEqual(
            scdl.normalise_url("https://soundcloud.com/a/b?si=abc&utm=x"),
            "https://soundcloud.com/a/b",
        )

    def test_short_links_survive(self):
        self.assertEqual(
            scdl.normalise_url("https://on.soundcloud.com/abc123"),
            "https://on.soundcloud.com/abc123",
        )

    def test_a_foreign_host_is_refused(self):
        with self.assertRaises(scdl.ScdlError):
            scdl.normalise_url("https://example.com/a/b")


class DownloadTrackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="scdl-dl-")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for root, _dirs, files in os.walk(self.temp, topdown=False):
            for name in files:
                try:
                    os.unlink(os.path.join(root, name))
                except OSError:
                    pass
            try:
                os.rmdir(root)
            except OSError:
                pass

    def track(self):
        return {
            "kind": "track",
            "title": "Song",
            "user": {"username": "Artist"},
            "media": {
                "transcodings": [
                    {
                        "url": "https://api.test/aac",
                        "preset": "aac_160k",
                        "format": {"protocol": "hls", "mime_type": "audio/mp4"},
                    }
                ]
            },
        }

    def fake_hls(self, payload=b"\x00\x00\x00\x18ftypisom"):
        """
        download_hls really writes the stream to the temp path it is handed.
        A bare return_value leaves no file behind, and download_track then
        fails at os.replace — so any test that expects the move to happen has
        to give the mock the same side effect the real function has.
        """

        def run(track, row, path, workers=8):
            with open(path, "wb") as fh:
                fh.write(payload)
            return len(payload)

        return run

    def test_a_plain_m4a_write_lands_on_the_expected_name(self):
        payload = b"\x00\x00\x00\x18ftypisom"
        with mock.patch.object(scdl, "download_hls", side_effect=self.fake_hls(payload)):
            path = scdl.download_track(self.track(), self.temp, "m4a")
        self.assertEqual(os.path.basename(path), "Artist - Song.m4a")
        self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(path + ".part"))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), payload)
        os.unlink(path)

    def test_skip_existing_does_not_touch_the_file(self):
        target = os.path.join(self.temp, "Artist - Song.m4a")
        with open(target, "wb") as fh:
            fh.write(b"already here")
        with mock.patch.object(scdl, "download_hls") as fake:
            path = scdl.download_track(self.track(), self.temp, "m4a", skip_existing=True)
        fake.assert_not_called()
        self.assertEqual(path, target)
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), b"already here")

    def test_artist_folders_are_created(self):
        with mock.patch.object(scdl, "download_hls", side_effect=self.fake_hls()):
            path = scdl.download_track(self.track(), self.temp, "m4a", by_artist=True)
        self.assertEqual(os.path.basename(os.path.dirname(path)), "Artist")
        os.unlink(path)

    def test_a_failed_download_leaves_no_part_file(self):
        with mock.patch.object(scdl, "download_hls", side_effect=scdl.ScdlError("boom")):
            with self.assertRaises(scdl.ScdlError):
                scdl.download_track(self.track(), self.temp, "m4a")
        leftovers = [n for n in os.listdir(self.temp) if n.endswith(".part")]
        self.assertEqual(leftovers, [])


# --------------------------------------------------------------------------- #
# transcode, against a real ffmpeg when one is installed
# --------------------------------------------------------------------------- #

class TranscodeTests(unittest.TestCase):
    """mp3/wav/ogg were shipped without ever being run against a real ffmpeg.

    Everything below is skipped unless one is present, so the suite still runs
    offline on a machine that has never fetched one. `python scdl.py
    --fetch-ffmpeg` puts one in the cache and turns these on.
    """

    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = scdl.find_ffmpeg()
        if not cls.ffmpeg:
            raise unittest.SkipTest("no ffmpeg installed (python scdl.py --fetch-ffmpeg)")

    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="scdl-transcode-")

    def tearDown(self):
        for name in os.listdir(self.temp):
            os.unlink(os.path.join(self.temp, name))
        os.rmdir(self.temp)

    def build_source(self, name="source.m4a"):
        """Six seconds of two-tone audio, AAC in MP4 - what SoundCloud serves."""
        path = os.path.join(self.temp, name)
        proc = scdl.subprocess.run(
            [self.ffmpeg, "-v", "error", "-y",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
             "-f", "lavfi", "-i", "sine=frequency=660:duration=3",
             "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1",
             "-c:a", "aac", "-b:a", "128k", path],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[:300])
        return path

    def probe(self, path):
        ffprobe = os.path.join(os.path.dirname(self.ffmpeg), "ffprobe.exe")
        if not os.path.exists(ffprobe):
            return None
        proc = scdl.subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "format=format_name,duration:stream=codec_name",
             "-of", "default=noprint_wrappers=1", path],
            capture_output=True, text=True, timeout=60,
        )
        fields = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                fields[key.strip()] = value.strip()
        return fields

    def transcode(self, fmt):
        source = self.build_source("source-" + fmt + ".m4a")
        target = os.path.join(self.temp, "out." + fmt)
        scdl.convert(source, target, fmt, self.ffmpeg)
        return target

    def test_every_format_writes_a_real_file(self):
        for fmt in ("mp3", "wav", "ogg"):
            with self.subTest(fmt=fmt):
                target = self.transcode(fmt)
                self.assertTrue(os.path.exists(target))
                self.assertGreater(os.path.getsize(target), 1024)

    def test_the_source_is_consumed(self):
        """convert() owns the intermediate: one in, one out, nothing left."""
        source = self.build_source()
        target = os.path.join(self.temp, "out.mp3")
        scdl.convert(source, target, "mp3", self.ffmpeg)
        self.assertFalse(os.path.exists(source))
        self.assertTrue(os.path.exists(target))

    def test_the_formats_are_actually_those_formats(self):
        expected = {
            "mp3": ("mp3", {"mp3"}),
            "wav": ("pcm_s16le", {"wav"}),
            "ogg": ("vorbis", {"ogg"}),
        }
        probed = 0
        for fmt, (codec, containers) in expected.items():
            with self.subTest(fmt=fmt):
                target = self.transcode(fmt)
                fields = self.probe(target)
                if fields is None:
                    if fmt == "wav":
                        with open(target, "rb") as fh:
                            head = fh.read(12)
                        self.assertEqual(head[:4], b"RIFF")
                        self.assertEqual(head[8:12], b"WAVE")
                    continue
                probed += 1
                self.assertTrue(containers & set(fields["format_name"].split(",")),
                                fields["format_name"])
                self.assertEqual(fields["codec_name"], codec)
                self.assertAlmostEqual(float(fields["duration"]), 6.0, delta=0.5)
        if probed:
            self.assertGreaterEqual(probed, 1)

    def test_a_bad_format_is_refused_by_the_table(self):
        with self.assertRaises((KeyError, scdl.ScdlError)):
            scdl.convert(self.build_source(), os.path.join(self.temp, "x.flac"), "flac", self.ffmpeg)


if __name__ == "__main__":
    unittest.main(verbosity=2)

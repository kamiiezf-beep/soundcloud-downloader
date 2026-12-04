#!/usr/bin/env python3
"""
scdl.py - SoundCloud downloader, standard library only.

Resolves a SoundCloud track, set or short link, picks the best stream the
service offers, and writes the audio to disk.

What it can produce without any extra software:

    m4a   The exact stream SoundCloud's own player receives (AAC in a
          fragmented MP4). Byte-for-byte the source, no re-encode. This is
          the default and the only lossless option available offline.

    mp3   Only when the track still carries a progressive MP3 transcoding
          (older uploads). Otherwise an MP3 has to be produced by decoding
          and re-encoding, which needs ffmpeg.

    wav   Needs ffmpeg. Decode + repackage as PCM.
    ogg   Needs ffmpeg. Decode + encode Vorbis.

ffmpeg is used automatically whenever it is on PATH. Without it, mp3/wav/ogg
requests fail loudly before any download starts rather than handing back a
file with the wrong extension.

Usage
-----
    python scdl.py <url> [<url> ...]
    python scdl.py --format mp3 --out D:\\Music <url>
    python scdl.py --info <url>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

API_V2 = "https://api-v2.soundcloud.com"
SITE = "https://soundcloud.com"

CACHE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "scdl"
)
CACHE_FILE = os.path.join(CACHE_DIR, "client_id.json")
CLIENT_ID_TTL_SECONDS = 60 * 60 * 12

CHUNK = 64 * 1024
MAX_SEGMENTS = 50000
HTTP_TIMEOUT = 30
HTTP_ATTEMPTS = 4


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class ScdlError(Exception):
    """Anything the user needs to read and act on."""


class AuthGone(ScdlError):
    """The scraped client_id stopped working."""


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #

def _open(url: str, extra_headers: dict | None = None):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": SITE + "/",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT)


def get_bytes(url: str, extra_headers: dict | None = None) -> bytes:
    with _open(url, extra_headers) as resp:
        return resp.read()


def get_json(url: str, extra_headers: dict | None = None):
    raw = get_bytes(url, extra_headers)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScdlError("expected JSON from %s, got %r" % (url[:90], raw[:120])) from exc


def download_to(url: str, path: str, expected_bytes: int | None = None) -> int:
    """Stream url into path. Returns bytes written."""
    attempt = 0
    while True:
        written = 0
        try:
            with _open(url) as resp, open(path, "wb") as fh:
                while True:
                    block = resp.read(CHUNK)
                    if not block:
                        break
                    fh.write(block)
                    written += len(block)
            if expected_bytes is not None and written != expected_bytes:
                raise ScdlError(
                    "short read: got %d of %d bytes" % (written, expected_bytes)
                )
            return written
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            attempt += 1
            if attempt >= HTTP_ATTEMPTS:
                raise ScdlError("download failed after %d tries: %s" % (attempt, exc)) from exc
            time.sleep(1.5 * attempt)


def is_cdn(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    return host.endswith("sndcdn.com") or host.endswith("soundcloud.cloud")


# --------------------------------------------------------------------------- #
# client_id
# --------------------------------------------------------------------------- #

CLIENT_ID_RE = re.compile(r'client_id\s*[:=]\s*"([A-Za-z0-9]{20,48})"')
SCRIPT_SRC_RE = re.compile(r'<script[^>]+src="(https://a-v2\.sndcdn\.com/[^"]+\.js)"')
HYDRATION_RE = re.compile(r"window\.__sc_hydration\s*=\s*")


def _cached_client_id() -> str | None:
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(blob, dict):
        return None
    cid = blob.get("client_id")
    stamp = blob.get("fetched_at", 0)
    if not isinstance(cid, str) or len(cid) < 20:
        return None
    if not isinstance(stamp, (int, float)):
        return None
    if time.time() - stamp > CLIENT_ID_TTL_SECONDS:
        return None
    return cid


def _store_client_id(cid: str) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"client_id": cid, "fetched_at": time.time()}, fh)
    except OSError:
        pass  # cache is a convenience, never a requirement


def scrape_client_id() -> str:
    """SoundCloud puts its public API key in one of the site's JS bundles."""
    html = get_bytes(SITE + "/").decode("utf-8", "replace")

    match = CLIENT_ID_RE.search(html)
    if match:
        cid = match.group(1)
        _store_client_id(cid)
        return cid

    for src in SCRIPT_SRC_RE.findall(html)[:20]:
        try:
            bundle = get_bytes(src).decode("utf-8", "replace")
        except (urllib.error.URLError, ScdlError):
            continue
        match = CLIENT_ID_RE.search(bundle)
        if match:
            cid = match.group(1)
            _store_client_id(cid)
            return cid

    raise ScdlError(
        "could not find a SoundCloud client_id. The site layout may have changed."
    )


def client_id(refresh: bool = False) -> str:
    if not refresh:
        cached = _cached_client_id()
        if cached:
            return cached
    return scrape_client_id()


# --------------------------------------------------------------------------- #
# api
# --------------------------------------------------------------------------- #

def api(path: str, params: dict | None = None):
    query = dict(params or {})
    query["client_id"] = client_id()
    url = "%s%s?%s" % (API_V2, path, urllib.parse.urlencode(query))
    try:
        return get_json(url)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            query["client_id"] = client_id(refresh=True)
            url = "%s%s?%s" % (API_V2, path, urllib.parse.urlencode(query))
            return get_json(url)
        raise


def normalise_url(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise ScdlError("empty url")
    if "://" not in text:
        text = "https://" + text
    parts = urllib.parse.urlsplit(text)
    if not parts.netloc:
        raise ScdlError("not a url: %r" % raw)
    host = parts.netloc.lower()
    if host.endswith("on.soundcloud.com"):
        return text
    if not host.endswith("soundcloud.com"):
        raise ScdlError("not a SoundCloud link: %r" % raw)
    # strip tracking/query noise and fragments
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "")
    )


def resolve(url: str):
    target = normalise_url(url)
    try:
        return api("/resolve", {"url": target})
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ScdlError("nothing at %s (private, deleted or wrong link)" % target) from exc
        raise


# --------------------------------------------------------------------------- #
# transcoding selection
# --------------------------------------------------------------------------- #

PROGRESSIVE_PREFERENCE = (
    "mp3_160k",
    "mp3_128k",
    "mp3_0_1",
    "mp3",          # may be padded to 8 chars by the API
)
HLS_PREFERENCE = ("aac_160k", "aac_96k", "aac_128k", "abr_sq")


def _pad(preset: str) -> str:
    return preset.strip()


def transcodings(track: dict) -> list[dict]:
    media = track.get("media") or {}
    rows = media.get("transcodings")
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        preset = row.get("preset")
        if not isinstance(url, str) or not isinstance(preset, str):
            continue
        fmt = row.get("format") if isinstance(row.get("format"), dict) else {}
        out.append(
            {
                "url": url,
                "preset": _pad(preset),
                "protocol": str(fmt.get("protocol") or ""),
                "mime": str(fmt.get("mime_type") or ""),
                "snipped": bool(row.get("snipped")),
            }
        )
    return out


def choose(track: dict):
    """Return (transcoding, container) for the best available stream."""
    rows = [r for r in transcodings(track) if not r["snipped"]]
    if not rows:
        raise ScdlError(
            "'%s' has no streams (region locked, removed, or premium only)"
            % track.get("title", "track")
        )

    for want in PROGRESSIVE_PREFERENCE:
        for row in rows:
            if row["protocol"] == "progressive" and row["preset"].startswith(want[:6]):
                return row, "mp3"

    for row in rows:
        if row["protocol"] == "progressive" and "mpeg" in row["mime"]:
            return row, "mp3"

    for want in HLS_PREFERENCE:
        for row in rows:
            if row["protocol"] == "hls" and row["preset"] == want:
                return row, "m4a"

    for row in rows:
        if row["protocol"] == "hls":
            return row, "m4a"

    raise ScdlError(
        "no usable stream for '%s' (only: %s)"
        % (track.get("title", "track"), ", ".join(r["preset"] + "/" + r["protocol"] for r in rows))
    )


def stream_url(track: dict, row: dict) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": client_id(),
            "track_authorization": track.get("track_authorization", ""),
        }
    )
    payload = get_json(row["url"] + "?" + query)
    resolved = payload.get("url")
    if not isinstance(resolved, str) or not resolved:
        raise ScdlError("stream url resolution returned nothing for '%s'" % track.get("title"))
    return resolved


# --------------------------------------------------------------------------- #
# hls
# --------------------------------------------------------------------------- #

def parse_playlist(text: str) -> tuple[list[str], str | None]:
    """Return (segment uris, init uri) from a media playlist."""
    segments: list[str] = []
    init: str | None = None
    base = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MAP:"):
            match = re.search(r'URI="([^"]+)"', line)
            if match:
                init = match.group(1)
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            raise ScdlError("got a master playlist where a media playlist was expected")
        if line.startswith("#"):
            continue
        segments.append(line)
        if len(segments) > MAX_SEGMENTS:
            raise ScdlError("playlist has more than %d segments, refusing" % MAX_SEGMENTS)
    return segments, init


def fetch_playlist(url: str) -> str:
    body = get_bytes(url)
    text = body.decode("utf-8", "replace")
    if not text.lstrip().startswith("#EXTM3U"):
        raise ScdlError("HLS playlist was not served (got %d bytes)" % len(body))
    return text


def playlist_duration(text: str) -> float:
    """Sum the EXTINF entries so the finished file can carry a real length."""
    total = 0.0
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("#EXTINF:"):
            continue
        raw = line[len("#EXTINF:"):].split(",", 1)[0].strip()
        try:
            total += float(raw)
        except ValueError:
            continue
    return total


def _iter_boxes(buf: bytes, start: int, end: int):
    off = start
    while off + 8 <= end:
        size = int.from_bytes(buf[off:off + 4], "big")
        kind = buf[off + 4:off + 8]
        if size == 1:
            if off + 16 > end:
                return
            size = int.from_bytes(buf[off + 8:off + 16], "big")
        if size < 8 or off + size > end:
            return
        yield kind, off, size
        off += size


def _patch_duration_field(buf: bytearray, box_off: int, seconds: float) -> int:
    """Rewrite the duration in an mvhd or mdhd box. Returns 1 on change."""
    version = buf[box_off + 8]
    if version == 0:
        ts_off, dur_off = box_off + 20, box_off + 24
        width = 4
    elif version == 1:
        ts_off, dur_off = box_off + 28, box_off + 32
        width = 8
    else:
        return 0

    timescale = int.from_bytes(buf[ts_off:ts_off + 4], "big")
    if timescale <= 0:
        return 0

    amount = int(round(seconds * timescale))
    ceiling = (1 << (width * 8)) - 2
    if amount > ceiling:
        amount = ceiling
    if amount <= 0:
        return 0

    current = int.from_bytes(buf[dur_off:dur_off + width], "big")
    if current >= amount:
        return 0

    buf[dur_off:dur_off + width] = amount.to_bytes(width, "big")
    return 1


def patch_mp4_duration(path: str, seconds: float) -> int:
    """
    HLS init segments ship mvhd/mdhd durations of zero, so every player
    guesses a length from whatever fragments it has loaded and seeking
    breaks. Write the real length in. Fixed-width fields, so no box sizes
    or offsets move.
    """
    if seconds <= 0:
        return 0

    with open(path, "r+b") as fh:
        size_on_disk = os.path.getsize(path)
        fh.seek(0)
        head = fh.read(size_on_disk)
        if b"ftyp" not in head[:64]:
            return 0

        buf = bytearray(head)
        patched = 0

        for kind, moov_off, moov_size in _iter_boxes(buf, 0, len(buf)):
            if kind != b"moov":
                continue
            for child, child_off, child_size in _iter_boxes(buf, moov_off + 8, moov_off + moov_size):
                if child in (b"mvhd", b"mdhd"):
                    patched += _patch_duration_field(buf, child_off, seconds)
                elif child == b"trak":
                    for sub, sub_off, sub_size in _iter_boxes(buf, child_off + 8, child_off + child_size):
                        if sub != b"mdia":
                            continue
                        for leaf, leaf_off, leaf_size in _iter_boxes(buf, sub_off + 8, sub_off + sub_size):
                            if leaf == b"mdhd":
                                patched += _patch_duration_field(buf, leaf_off, seconds)
            break

        if not patched:
            return 0

        fh.seek(0)
        fh.write(buf)
        fh.flush()
    return patched


def download_hls(track: dict, row: dict, out_path: str) -> int:
    playlist_url = stream_url(track, row)
    text = fetch_playlist(playlist_url)

    seconds = playlist_duration(text)
    segments, init = parse_playlist(text)
    if not segments:
        raise ScdlError("HLS playlist had no segments for '%s'" % track.get("title"))

    total = 0
    with open(out_path, "wb") as fh:
        if init:
            init_url = urllib.parse.urljoin(playlist_url, init)
            fh.write(get_bytes(init_url))
        for index, uri in enumerate(segments, 1):
            absolute = urllib.parse.urljoin(playlist_url, uri)
            fh.write(get_bytes(absolute))
            total += 1
            if sys.stderr.isatty():
                sys.stderr.write("\r  segment %d/%d" % (index, len(segments)))
                sys.stderr.flush()
    if sys.stderr.isatty():
        sys.stderr.write("\r" + " " * 40 + "\r")

    size = os.path.getsize(out_path)
    if size < 2048:
        os.unlink(out_path)
        raise ScdlError("stream came out at %d bytes, nothing usable" % size)

    patch_mp4_duration(out_path, seconds)
    return size


def download_progressive(track: dict, row: dict, out_path: str) -> int:
    return download_to(stream_url(track, row), out_path)


# --------------------------------------------------------------------------- #
# ffmpeg
# --------------------------------------------------------------------------- #

def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


FFMPEG_ARGS = {
    "mp3": ["-vn", "-c:a", "libmp3lame", "-q:a", "2"],
    "wav": ["-vn", "-c:a", "pcm_s16le"],
    "ogg": ["-vn", "-c:a", "libvorbis", "-q:a", "6"],
}


def convert(source: str, target: str, fmt: str) -> None:
    exe = ffmpeg_path()
    if not exe:
        raise ScdlError(
            "ffmpeg is not installed, so %s cannot be produced. "
            "Use --format m4a for the untouched stream." % fmt
        )
    args = [
        exe, "-hide_banner", "-loglevel", "error", "-y",
        "-i", source, *FFMPEG_ARGS[fmt], target,
    ]
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0 or not os.path.exists(target):
        os.path.exists(target) and os.unlink(target)
        raise ScdlError("ffmpeg failed: %s" % (proc.stderr.strip()[:300] or "exit %d" % proc.returncode))
    os.unlink(source)


# --------------------------------------------------------------------------- #
# naming
# --------------------------------------------------------------------------- #

BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(text: str, limit: int = 120) -> str:
    cleaned = BAD_CHARS.sub(" ", str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned or "untitled"


def track_filename(track: dict, ext: str) -> str:
    user = track.get("user") if isinstance(track.get("user"), dict) else {}
    artist = user.get("username") or user.get("full_name") or "SoundCloud"
    title = track.get("title") or ("track %s" % track.get("id", ""))
    return "%s - %s.%s" % (safe_name(artist, 60), safe_name(title, 90), ext)


def unique_path(folder: str, name: str) -> str:
    candidate = os.path.join(folder, name)
    if not os.path.exists(candidate):
        return candidate
    stem, ext = os.path.splitext(name)
    for n in range(2, 1000):
        candidate = os.path.join(folder, "%s (%d)%s" % (stem, n, ext))
        if not os.path.exists(candidate):
            return candidate
    raise ScdlError("too many files named %r in %s" % (name, folder))


# --------------------------------------------------------------------------- #
# track handling
# --------------------------------------------------------------------------- #

def describe(track: dict) -> str:
    user = track.get("user") if isinstance(track.get("user"), dict) else {}
    artist = user.get("username") or "?"
    seconds = int((track.get("full_duration") or track.get("duration") or 0) / 1000)
    return "%s - %s (%d:%02d)" % (artist, track.get("title") or "?", seconds // 60, seconds % 60)


def download_track(track: dict, out_dir: str, fmt: str) -> str:
    row, container = choose(track)

    if fmt == "auto":
        fmt = container

    wanted_ext = fmt
    needs_convert = wanted_ext != container

    if needs_convert and not ffmpeg_path():
        raise ScdlError(
            "track '%s' only offers %s, and %s needs ffmpeg which is not installed."
            % (track.get("title", "?"), container, fmt)
        )

    print("  %s" % describe(track))
    print("  stream: %s (%s)" % (row["preset"], row["protocol"]))

    working_ext = container
    target = unique_path(out_dir, track_filename(track, wanted_ext))
    temp = target + ".part"
    temp = temp[:-len(wanted_ext)] + working_ext + ".part"

    try:
        if row["protocol"] == "hls":
            size = download_hls(track, row, temp)
        else:
            size = download_progressive(track, row, temp)
        print("  wrote: %.1f MB" % (size / 1048576.0))

        if needs_convert:
            final_temp = target + ".src"
            os.replace(temp, final_temp)
            convert(final_temp, target, wanted_ext)
            print("  converted to %s" % wanted_ext)
        else:
            os.replace(temp, target)
        return target
    finally:
        if os.path.exists(temp):
            try:
                os.unlink(temp)
            except OSError:
                pass


def collect_tracks(node) -> list[dict]:
    kind = node.get("kind")
    if kind == "track":
        return [node]
    if kind != "playlist":
        raise ScdlError("link resolved to %r, which is not a track or a set" % kind)

    tracks = node.get("tracks")
    if not isinstance(tracks, list):
        tracks = []

    # a set only embeds the first few tracks, the rest live behind /tracks
    expected = node.get("track_count")
    if isinstance(expected, int) and len(tracks) < expected:
        playlist_id = node.get("id")
        if playlist_id:
            try:
                more = api("/playlists/%s/tracks" % playlist_id, {"limit": 200})
                if isinstance(more, dict) and isinstance(more.get("collection"), list):
                    seen = {t.get("id") for t in tracks if isinstance(t, dict)}
                    for t in more["collection"]:
                        if isinstance(t, dict) and t.get("id") not in seen:
                            tracks.append(t)
            except (ScdlError, urllib.error.HTTPError):
                pass

    return [t for t in tracks if isinstance(t, dict) and t.get("kind") == "track"]


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #

def print_info(url: str) -> None:
    node = resolve(url)
    for track in collect_tracks(node):
        print(describe(track))
        rows = transcodings(track)
        if not rows:
            print("    no streams")
            continue
        for row in rows:
            print(
                "    %-12s %-12s %-32s %s"
                % (
                    row["preset"],
                    row["protocol"],
                    row["mime"],
                    "snipped" if row["snipped"] else "",
                )
            )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="scdl",
        description="Download SoundCloud tracks and sets.",
    )
    parser.add_argument("urls", nargs="*", help="SoundCloud track or set links")
    parser.add_argument(
        "--out", "-o", default=".", help="output folder (default: current)"
    )
    parser.add_argument(
        "--format",
        "-f",
        default="auto",
        choices=("auto", "m4a", "mp3", "wav", "ogg"),
        help="auto keeps the source container (default)",
    )
    parser.add_argument(
        "--info", action="store_true", help="list available streams, download nothing"
    )
    args = parser.parse_args(argv)

    if not args.urls:
        parser.print_help()
        return 2

    out_dir = os.path.abspath(args.out)
    if not args.info:
        os.makedirs(out_dir, exist_ok=True)

    failures = 0
    written = 0

    for url in args.urls:
        print(normalise_url(url) if "soundcloud" in url else url)
        try:
            if args.info:
                print_info(url)
                continue
            node = resolve(url)
            tracks = collect_tracks(node)
            if not tracks:
                print("  no tracks behind that link")
                failures += 1
                continue
            for track in tracks:
                try:
                    path = download_track(track, out_dir, args.format)
                    print("  saved: %s" % path)
                    written += 1
                except ScdlError as exc:
                    print("  skipped: %s" % exc)
                    failures += 1
        except ScdlError as exc:
            print("  failed: %s" % exc)
            failures += 1
        except urllib.error.HTTPError as exc:
            print("  http %d on %s" % (exc.code, url))
            failures += 1

    if args.info:
        return 0 if failures == 0 else 1

    print("\n%d saved, %d failed" % (written, failures))
    return 0 if written else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\nstopped")
        sys.exit(130)
    except ScdlError as exc:
        print("error: %s" % exc, file=sys.stderr)
        sys.exit(1)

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

    wav   Decode + repackage as PCM. Needs ffmpeg.
    ogg   Decode + encode Vorbis. Needs ffmpeg.

ffmpeg is looked for in this order: `--ffmpeg PATH`, the copy this script
downloaded earlier (`%LOCALAPPDATA%/scdl/ffmpeg/ffmpeg.exe`), then PATH. If it
is genuinely absent, the first request for mp3/wav/ogg fetches a static Windows
build once (~80 MB, official BtbN release), verifies that it runs, and caches it.
`--no-fetch-ffmpeg` turns that off; `--fetch-ffmpeg` does it up front.

HLS tracks are fetched in parallel — a 40-minute set is a few hundred
four-second segments, and one connection at a time wastes most of the duration.

Usage
-----
    python scdl.py <url> [<url> ...]
    python scdl.py --format mp3 --out D:\\Music <url>
    python scdl.py --info <url>
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

VERSION = "1.1.0"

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


def is_master_playlist(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text


def pick_master_variant(text: str) -> str:
    """
    A master playlist lists renditions as BANDWIDTH + URI pairs. SoundCloud
    occasionally hands one back for newer uploads; the highest bandwidth is the
    one the player would have chosen anyway.
    """
    best_uri = ""
    best_bandwidth = -1
    pending = -1
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            match = re.search(r"BANDWIDTH=(\d+)", line)
            pending = int(match.group(1)) if match else 0
            continue
        if line.startswith("#"):
            continue
        if pending >= 0 and pending > best_bandwidth:
            best_bandwidth = pending
            best_uri = line
        pending = -1
    if not best_uri:
        raise ScdlError("master playlist had no usable rendition")
    return best_uri


def fetch_playlist(url: str) -> str:
    body = get_bytes(url)
    text = body.decode("utf-8", "replace")
    if not text.lstrip().startswith("#EXTM3U"):
        raise ScdlError("HLS playlist was not served (got %d bytes)" % len(body))
    return text


def resolve_media_playlist(url: str) -> tuple[str, str]:
    """Follow one level of master playlist. Returns (media url, media text)."""
    text = fetch_playlist(url)
    if not is_master_playlist(text):
        return url, text
    variant = urllib.parse.urljoin(url, pick_master_variant(text))
    media = fetch_playlist(variant)
    if is_master_playlist(media):
        raise ScdlError("playlist nesting went deeper than one level")
    return variant, media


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


def download_hls(track: dict, row: dict, out_path: str, workers: int = 8) -> int:
    playlist_url = stream_url(track, row)
    playlist_url, text = resolve_media_playlist(playlist_url)

    seconds = playlist_duration(text)
    segments, init = parse_playlist(text)
    if not segments:
        raise ScdlError("HLS playlist had no segments for '%s'" % track.get("title"))

    urls = [urllib.parse.urljoin(playlist_url, uri) for uri in segments]
    init_url = urllib.parse.urljoin(playlist_url, init) if init else None
    expected = len(urls)

    # A long set is hundreds of four-second segments. Keep a window of requests
    # in flight and write them in playlist order: order matters for the MP4, the
    # network does not care which finishes first.
    window = max(2, min(workers, 32)) * 2
    wrote = 0
    started = time.monotonic()

    with open(out_path, "wb") as fh:
        if init_url:
            fh.write(get_bytes(init_url))

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, min(workers, 32))) as pool:
            pending: list[concurrent.futures.Future] = []
            next_index = 0
            try:
                while next_index < expected or pending:
                    while next_index < expected and len(pending) < window:
                        pending.append(pool.submit(get_bytes, urls[next_index]))
                        next_index += 1

                    fh.write(pending.pop(0).result())
                    wrote += 1
                    if sys.stderr.isatty():
                        done = wrote / expected
                        seconds_done = seconds * done if seconds else 0
                        elapsed = time.monotonic() - started
                        rate = wrote / elapsed if elapsed > 0 else 0
                        eta = (expected - wrote) / rate if rate > 0 else 0
                        sys.stderr.write(
                            "\r  %d/%d segments  %.0f%%  %d:%02d left   "
                            % (wrote, expected, done * 100, int(eta) // 60, int(eta) % 60)
                        )
                        sys.stderr.flush()
            except BaseException:
                for future in pending:
                    future.cancel()
                raise

    if sys.stderr.isatty():
        sys.stderr.write("\r" + " " * 64 + "\r")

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

FFMPEG_CACHE_DIR = os.path.join(CACHE_DIR, "ffmpeg")
FFMPEG_CACHE_EXE = os.path.join(FFMPEG_CACHE_DIR, "ffmpeg.exe")

# BtbN's rolling master build is the smallest thing that always exists; gyan's
# release-essentials is the fallback when GitHub is unreachable.
FFMPEG_BUILDS = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
    "ffmpeg-master-latest-win64-gpl.zip",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
)

FFMPEG_MAX_DOWNLOAD = 400 * 1024 * 1024
FFMPEG_OVERRIDE: str | None = None

FFMPEG_ARGS = {
    "mp3": ["-vn", "-c:a", "libmp3lame", "-q:a", "2"],
    "wav": ["-vn", "-c:a", "pcm_s16le"],
    "ogg": ["-vn", "-c:a", "libvorbis", "-q:a", "6"],
}


def exe_runs(path: str) -> bool:
    try:
        proc = subprocess.run(
            [path, "-version"], capture_output=True, text=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and "ffmpeg version" in proc.stdout


def find_ffmpeg() -> str | None:
    if FFMPEG_OVERRIDE:
        if exe_runs(FFMPEG_OVERRIDE):
            return FFMPEG_OVERRIDE
        raise ScdlError("--ffmpeg %s does not run" % FFMPEG_OVERRIDE)
    if os.path.exists(FFMPEG_CACHE_EXE) and exe_runs(FFMPEG_CACHE_EXE):
        return FFMPEG_CACHE_EXE
    found = shutil.which("ffmpeg")
    if found and exe_runs(found):
        return found
    return None


def _download_ffmpeg_zip(url: str) -> str:
    handle, temp_zip = tempfile.mkstemp(prefix="ffmpeg-", suffix=".zip")
    os.close(handle)
    try:
        with _open(url) as resp, open(temp_zip, "wb") as fh:
            declared = resp.headers.get("Content-Length")
            total = int(declared) if declared and declared.isdigit() else 0
            written = 0
            while True:
                block = resp.read(CHUNK)
                if not block:
                    break
                fh.write(block)
                written += len(block)
                if written > FFMPEG_MAX_DOWNLOAD:
                    raise ScdlError("ffmpeg archive is larger than expected, refusing")
                if total and sys.stderr.isatty():
                    sys.stderr.write(
                        "\r  ffmpeg %.1f / %.1f MB" % (written / 1048576.0, total / 1048576.0)
                    )
                    sys.stderr.flush()
        if sys.stderr.isatty():
            sys.stderr.write("\r" + " " * 44 + "\r")
        return temp_zip
    except BaseException:
        os.unlink(temp_zip)
        raise


def _extract_ffmpeg(zip_path: str, destination: str) -> None:
    with zipfile.ZipFile(zip_path) as archive:
        member = None
        for info in archive.infolist():
            if info.filename.replace("\\", "/").endswith("/bin/ffmpeg.exe"):
                if info.file_size > FFMPEG_MAX_DOWNLOAD:
                    raise ScdlError("ffmpeg.exe inside the archive is implausibly large")
                member = info
                break
        if member is None:
            raise ScdlError("that archive had no bin/ffmpeg.exe in it")
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        temp_target = destination + ".part"
        with archive.open(member) as src, open(temp_target, "wb") as dst:
            shutil.copyfileobj(src, dst, CHUNK)
    os.replace(temp_target, destination)


def fetch_ffmpeg() -> str:
    os.makedirs(FFMPEG_CACHE_DIR, exist_ok=True)
    errors = []
    for url in FFMPEG_BUILDS:
        print("  fetching ffmpeg from %s" % urllib.parse.urlsplit(url).hostname)
        try:
            zip_path = _download_ffmpeg_zip(url)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ScdlError) as exc:
            errors.append("%s: %s" % (urllib.parse.urlsplit(url).hostname, exc))
            continue
        try:
            _extract_ffmpeg(zip_path, FFMPEG_CACHE_EXE)
        except (zipfile.BadZipFile, OSError, ScdlError) as exc:
            errors.append("%s: %s" % (urllib.parse.urlsplit(url).hostname, exc))
            continue
        finally:
            try:
                os.unlink(zip_path)
            except OSError:
                pass
        if not exe_runs(FFMPEG_CACHE_EXE):
            os.unlink(FFMPEG_CACHE_EXE)
            errors.append("%s: extracted exe does not run" % urllib.parse.urlsplit(url).hostname)
            continue
        print("  cached at %s" % FFMPEG_CACHE_EXE)
        return FFMPEG_CACHE_EXE
    raise ScdlError(
        "could not fetch ffmpeg (%s). Use --format m4a for the untouched stream."
        % "; ".join(errors)
    )


def ensure_ffmpeg(allow_fetch: bool = True) -> str:
    found = find_ffmpeg()
    if found:
        return found
    if not allow_fetch:
        raise ScdlError(
            "ffmpeg is not installed and --no-fetch-ffmpeg was passed. "
            "Use --format m4a for the untouched stream."
        )
    return fetch_ffmpeg()


def convert(source: str, target: str, fmt: str, ffmpeg: str | None = None) -> None:
    exe = ffmpeg or find_ffmpeg()
    if not exe:
        raise ScdlError("ffmpeg is not available, so %s cannot be produced" % fmt)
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


def artist_folder(out_dir: str, track: dict) -> str:
    user = track.get("user") if isinstance(track.get("user"), dict) else {}
    artist = user.get("username") or user.get("full_name") or "SoundCloud"
    folder = os.path.join(out_dir, safe_name(artist, 60))
    os.makedirs(folder, exist_ok=True)
    return folder


def existing_target(out_dir: str, track: dict, ext: str) -> str | None:
    """The same track already on disk, if there is one."""
    name = track_filename(track, ext)
    candidate = os.path.join(out_dir, name)
    return candidate if os.path.exists(candidate) else None


def download_track(
    track: dict,
    out_dir: str,
    fmt: str,
    workers: int = 8,
    skip_existing: bool = False,
    by_artist: bool = False,
    ffmpeg: str | None = None,
    fetch_ffmpeg: bool = True,
) -> str:
    row, container = choose(track)

    if fmt == "auto":
        fmt = container

    folder = artist_folder(out_dir, track) if by_artist else out_dir

    if skip_existing:
        already = existing_target(folder, track, fmt)
        if already:
            print("  already have: %s" % already)
            return already

    wanted_ext = fmt
    needs_convert = wanted_ext != container

    exe = None
    if needs_convert:
        exe = ensure_ffmpeg(fetch_ffmpeg)
        if not exe:
            raise ScdlError(
                "track '%s' only offers %s, and %s needs ffmpeg which is not installed."
                % (track.get("title", "?"), container, fmt)
            )

    print("  %s" % describe(track))
    print("  stream: %s (%s)" % (row["preset"], row["protocol"]))

    target = unique_path(folder, track_filename(track, wanted_ext))
    stem = os.path.splitext(target)[0]
    temp = stem + "." + container + ".part"

    try:
        if row["protocol"] == "hls":
            size = download_hls(track, row, temp, workers=workers)
        else:
            size = download_progressive(track, row, temp)
        print("  wrote: %.1f MB" % (size / 1048576.0))

        if needs_convert:
            final_temp = stem + "." + container + ".src"
            os.replace(temp, final_temp)
            try:
                convert(final_temp, target, wanted_ext, exe)
            finally:
                if os.path.exists(final_temp):
                    os.unlink(final_temp)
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
        "--version", action="version", version="scdl " + VERSION
    )
    parser.add_argument(
        "--info", action="store_true", help="list available streams, download nothing"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="parallel segment fetches for HLS tracks (default 8, max 32)",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="leave a track alone when the target file is already there",
    )
    parser.add_argument(
        "--artist-folders",
        action="store_true",
        help="write each track into a folder named after its artist",
    )
    parser.add_argument(
        "--ffmpeg",
        metavar="PATH",
        help="use this ffmpeg.exe instead of looking for one",
    )
    parser.add_argument(
        "--fetch-ffmpeg",
        action="store_true",
        help="download a static ffmpeg now and cache it, then exit",
    )
    parser.add_argument(
        "--no-fetch-ffmpeg",
        action="store_true",
        help="never download ffmpeg; fail instead when a conversion needs it",
    )
    args = parser.parse_args(argv)

    global FFMPEG_OVERRIDE
    if args.ffmpeg:
        FFMPEG_OVERRIDE = os.path.abspath(args.ffmpeg)

    if args.fetch_ffmpeg:
        try:
            path = ensure_ffmpeg(allow_fetch=True)
        except ScdlError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 1
        print("ffmpeg ready: %s" % path)
        return 0

    if not args.urls:
        parser.print_help()
        return 2

    out_dir = os.path.abspath(args.out)
    if not args.info:
        os.makedirs(out_dir, exist_ok=True)

    workers = max(1, min(args.workers, 32))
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
                    path = download_track(
                        track,
                        out_dir,
                        args.format,
                        workers=workers,
                        skip_existing=args.skip_existing,
                        by_artist=args.artist_folders,
                        fetch_ffmpeg=not args.no_fetch_ffmpeg,
                    )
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

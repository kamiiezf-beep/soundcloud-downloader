# scdl — SoundCloud downloader

One file, standard library only. Resolves a track, a set or a short link, picks
the best stream SoundCloud offers, and writes it to disk.

```
python scdl.py <url> [<url> ...]
python scdl.py --format mp3 --out D:\Music <url>
python scdl.py --info <url>
```

## Formats

| Format | Needs | Note |
| --- | --- | --- |
| `m4a` (default) | nothing | The exact AAC stream SoundCloud's own player receives. No re-encode. |
| `mp3` | ffmpeg (only on newer uploads) | Uses a progressive MP3 transcode when the track still has one; otherwise decodes and re-encodes. |
| `wav` | ffmpeg | Decode to PCM. |
| `ogg` | ffmpeg | Decode, encode Vorbis. |

ffmpeg is looked for in this order:

1. `--ffmpeg PATH`
2. the copy this script downloaded earlier, `%LOCALAPPDATA%\scdl\ffmpeg\ffmpeg.exe`
3. `PATH`

If it is genuinely absent, the first request that needs a conversion fetches a
static Windows build once (~80 MB, BtbN's rolling master release, gyan.dev as a
fallback), checks that `ffmpeg -version` actually runs, and caches it. Nothing is
downloaded until a conversion is asked for. `--no-fetch-ffmpeg` turns that off;
`--fetch-ffmpeg` does it up front and exits.

## Flags

| Flag | What it does |
| --- | --- |
| `--format m4a\|mp3\|wav\|ogg` | Target container. `m4a` needs nothing. |
| `--out DIR` / `-o DIR` | Where files land. Default: current folder. |
| `--workers N` | Parallel HLS segment fetches. Default 8, clamped to 1–32. |
| `--skip-existing` | Leave a track alone when its target file is already there. |
| `--artist-folders` | Write each track into a folder named after its artist. |
| `--ffmpeg PATH` | Use this ffmpeg.exe instead of searching. |
| `--fetch-ffmpeg` | Download and cache ffmpeg now, then exit. |
| `--no-fetch-ffmpeg` | Never download ffmpeg; fail when a conversion needs it. |
| `--info` | List every available stream and download nothing. |

## How it gets a client ID

`api-v2.soundcloud.com` refuses anonymous calls without a `client_id`. The
script scrapes the current ID out of the public site's own script bundles, then
caches it for 12 hours in `%LOCALAPPDATA%\scdl\client_id.json`. If the ID stops
working it re-scrapes once before giving up with a readable error.

## HLS tracks are fetched in parallel

Most uploads only offer an HLS stream: an init segment plus a playlist of
four-second fragments. A 40-minute set is a few hundred of them, and one
connection at a time spends almost the whole download waiting.

`download_hls` keeps a window of requests in flight (2× `--workers`, hard cap 64)
and writes them to disk **in playlist order** as each one in turn resolves. Order
matters for the resulting MP4; network order does not. Progress on a terminal
shows segments completed, percent, and an ETA derived from measured throughput.
On failure every pending request is cancelled and the partial file is removed.

If SoundCloud hands back a master playlist instead of a media playlist, the
highest-`BANDWIDTH` rendition is followed, one level deep. Deeper nesting is
refused rather than guessed at.

Playlists are capped at 50,000 segments. A playlist longer than that is treated
as a bad response, not as a challenge.

## Duration is written into the file

HLS init segments ship `mvhd`/`mdhd` durations of zero, so players guess a length
from whatever fragments they have loaded and seeking breaks. The real duration is
summed from the playlist's `EXTINF` entries and written into both boxes. The
fields are fixed width, so no box sizes or offsets move, and an existing larger
duration is never lowered.

## Output

- Track: `<artist> - <title>.<ext>`, sanitised for Windows.
- Set: a folder named after the set, one file per track.
- `--artist-folders`: `<out>/<artist>/<artist> - <title>.<ext>`.
- `--info` prints every stream row — preset, protocol, MIME, snipped — and
  downloads nothing.
- Short links (`on.soundcloud.com/...`) are followed first.

Downloads go to a `.part` file and are moved into place only on success, so an
interrupted run leaves no half-file with a real name.

## Tests

```
python scdl\tests\test_scdl.py
```

41 tests with ffmpeg installed, 37 without. No network either way. They exercise
the shipping functions — playlist parsing, master-playlist selection, in-order
segment assembly, the short-stream guard, the MP4 duration patcher, the ffmpeg
archive extractor, stream choice, filename sanitising, URL normalising,
`--skip-existing`, `--artist-folders`, and the no-`.part`-left-behind guarantee.

Four of them run against a real ffmpeg when one is present, building a six-second
AAC-in-MP4 source and transcoding it to each of `mp3`, `wav` and `ogg`. They are
skipped, not failed, on a machine that has never fetched one — so the suite still
runs offline.

The network layer is replaced by a fake opener, so a pass means the logic is
right — not that the site is.

## Verified

| Check | Result |
| --- | --- |
| Resolve + download a public track | AAC `.m4a`, duration patched in `mvhd`/`mdhd` |
| Resolve a set | track list walked, per-file names |
| `--info` | stream table, no writes |
| Dependencies | Python 3.9+ standard library |
| ffmpeg absent | `mp3`/`wav`/`ogg` fetch it, or refuse under `--no-fetch-ffmpeg` |
| `--fetch-ffmpeg` | 11.8 s end to end, cached at `%LOCALAPPDATA%\scdl\ffmpeg\ffmpeg.exe` |
| `mp3` output | container `mp3`, codec `mp3`, 6.00 s from a 6 s source |
| `wav` output | `RIFF/WAVE`, codec `pcm_s16le`, 6.00 s |
| `ogg` output | container `ogg`, codec `vorbis`, 6.00 s |
| `scdl/tests/test_scdl.py` | 41/41 with ffmpeg, 37/37 + 1 skip without |

Container, codec and duration are read back with `ffprobe`, not assumed from the
command's exit code.

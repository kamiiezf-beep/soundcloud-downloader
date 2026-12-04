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

ffmpeg is picked up from `PATH` automatically. Without it, `mp3` on a
fragmented-only track, `wav` and `ogg` fail before the download starts rather
than leaving a file with the wrong extension.

## How it gets a client ID

`api-v2.soundcloud.com` refuses anonymous calls without a `client_id`. The
script scrapes the current ID out of the public site's own script bundles, then
caches it for 12 hours in `%LOCALAPPDATA%\scdl\client_id.json`. If the ID stops
working it re-scrapes once before giving up with a readable error.

## Output

- Track: `<artist> - <title>.<ext>`, sanitised for Windows.
- Set: a folder named after the set, one file per track, existing files skipped.
- `--info` prints the resolved metadata as JSON and downloads nothing.
- Short links (`on.soundcloud.com/...`) are followed first.

## Verified

| Check | Result |
| --- | --- |
| Resolve + download a public track | AAC `.m4a`, duration patched in `mvhd`/`mdhd` |
| Resolve a set | track list walked, per-file names |
| `--info` | JSON, no writes |
| Dependencies | Python 3.9+ standard library |
| ffmpeg absent | `mp3`/`wav`/`ogg` refuse before writing |

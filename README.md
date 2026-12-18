# ikanbot_dl

A small downloader for play pages on ikanbot
(e.g. `https://www.ikanbot.com/play/974248`), available as both a command-line
tool and a local web UI. It reads the page's line/stream list from the site's
JSON API and downloads the selected HLS (`.m3u8`) streams with `ffmpeg`.

Works for single movies and multi-episode series. Standard-library Python only;
the only external dependency is `ffmpeg`.

## Project layout

```
ikanbot_dl.py       Entry point: CLI (and UI via --ui)
ikanbot_ui.py       Entry point: local web UI only
ikanbot/
  cli.py            Argument parsing and CLI download flow
  ui.py             Local web server + embedded HTML page
  site.py           Play page / API fetching and Line/Stream model
  net.py            HTTP fetch helper
  naming.py         Stream selection and output filename rules
  download.py       ffmpeg invocation, progress reporting, cancellation
  errors.py         Shared exception type
```

## Requirements

- Python 3.9+
- `ffmpeg` on `PATH` (`brew install ffmpeg`), or pass `--ffmpeg /path/to/ffmpeg`

## Usage

```bash
# Download the first line of a movie
python3 ikanbot_dl.py https://www.ikanbot.com/play/974248

# Inspect available lines and streams first
python3 ikanbot_dl.py --list https://www.ikanbot.com/play/974248
python3 ikanbot_dl.py --list --line 5 https://www.ikanbot.com/play/974248

# Pick a different line, a specific stream, and an output folder
python3 ikanbot_dl.py --line 5 --episode 2 -o ~/Downloads https://www.ikanbot.com/play/974248

# A TV series: line 2, episodes 1 through 5
python3 ikanbot_dl.py --line 2 --episode 1-5 -o ~/Downloads https://www.ikanbot.com/play/1045431

# Bare video id and custom filename
python3 ikanbot_dl.py 974248 --episode 1 --name "my movie" --format ts
```

### Web UI

```bash
# Start the local UI (opens http://127.0.0.1:8765 in your browser)
python3 ikanbot_dl.py --ui

# Pre-load a play page, or use the standalone entry point
python3 ikanbot_dl.py --ui https://www.ikanbot.com/play/974248
python3 ikanbot_ui.py 974248 --port 9000 --no-browser
```

The UI binds to `127.0.0.1` only, picks the next free port starting at `8765`,
and stops on Ctrl+C. Paste a play page URL, pick a line, then click a stream to
download it or "Download all" for the whole line. Output folder, format,
overwrite, and the number of concurrent connections ("Connections", default 8;
set 0 to stream directly with ffmpeg) are configurable on the page; progress
and cancel are shown while downloading, and one download runs at a time.

### Options

| Option | Meaning |
| --- | --- |
| `-l, --list` | List lines and streams, then exit (combine with `--line N` to see every stream of a line) |
| `-n, --line N` | Line (source) number to download from; default `1` |
| `-e, --episode SPEC` | Streams within the line: `all` (default), `3`, `1-5`, `1,3,5-7` |
| `-o, --output-dir DIR` | Output directory; default current directory |
| `--name NAME` | Override the output base filename (without extension) |
| `--format {mp4,ts}` | Container format; default `mp4` (`ts` is more tolerant of odd streams) |
| `--overwrite` | Re-download files that already exist (default: skip them) |
| `--ffmpeg PATH` | Path to the ffmpeg binary (default: `$FFMPEG` or `ffmpeg`) |
| `--segments N` | Concurrent HLS segment connections (default `8`; `0` streams directly through ffmpeg) |
| `-q, --quiet` | Hide ffmpeg's progress output |

## How it works

1. Fetches the play page, extracts the video id, `mtype` and title.
2. Calls `/api/getResN?videoId=<id>&mtype=<type>` to get every line and its
   streams (each stream is an `m3u8` URL; multiple streams per line are
   alternate versions or episodes).
3. Downloads the chosen `m3u8` playlist's segments (and AES-128 key, if any)
   with `--segments N` concurrent connections, then runs a local `ffmpeg -c copy`
   to decrypt/remux them. Playlists it can't parse (fMP4, key rotation, live)
   fall back to a single `ffmpeg` pass against the `m3u8` URL (with the site's
   `User-Agent` and `Referer`), writing to a `.part` temp file and renaming on
   success, so interrupted downloads are never mistaken for finished ones.

## Notes

- Streams are remuxed without re-encoding, so downloads are fast and keep the
  original quality.
- Some lines/streams on the site are dead or slow; if one fails, try another
  `--line`.
- Download only content you are authorized to save.
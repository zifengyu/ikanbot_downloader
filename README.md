# ikanbot_dl

A small command-line downloader for play pages on ikanbot
(e.g. `https://www.ikanbot.com/play/974248`). It reads the page's line/stream
list from the site's JSON API and downloads the selected HLS (`.m3u8`) streams
with `ffmpeg`.

Works for single movies and multi-episode series. Standard-library Python only;
the only external dependency is `ffmpeg`.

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
| `-q, --quiet` | Hide ffmpeg's progress output |

## How it works

1. Fetches the play page, extracts the video id, `mtype` and title.
2. Calls `/api/getResN?videoId=<id>&mtype=<type>` to get every line and its
   streams (each stream is an `m3u8` URL; multiple streams per line are
   alternate versions or episodes).
3. Runs `ffmpeg -c copy` against the chosen `m3u8` URL (with the site's `User-Agent`
   and `Referer`), writing to a `.part` temp file and renaming on success, so
   interrupted downloads are never mistaken for finished ones.

## Notes

- Streams are remuxed without re-encoding, so downloads are fast and keep the
  original quality.
- Some lines/streams on the site are dead or slow; if one fails, try another
  `--line`.
- Download only content you are authorized to save.
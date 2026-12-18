# ikanbot downloader

A command-line (and local web UI) downloader for play pages on ikanbot. Fetches a play page's line/stream list from the site's JSON API and downloads the selected HLS streams with ffmpeg.

## Language

**Play page**:
An ikanbot page at `/play/<video_id>` describing one video (a movie or a series), from which the line and stream list is fetched.
_Avoid_: Source, page

**Line**:
One source/mirror listed on a **Play page**, identified by a 1-based number and a flag; it holds one or more **Streams**.
_Avoid_: Source, channel, server

**Stream**:
One downloadable HLS (`.m3u8`) entry within a **Line**; for a series, consecutive **Streams** within a line are episodes.
_Avoid_: Source, file, episode (unless the **Stream** is an episode)
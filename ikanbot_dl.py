#!/usr/bin/env python3
"""Download movies / series from ikanbot play pages (HLS streams via ffmpeg).

Usage:
    python3 ikanbot_dl.py https://www.ikanbot.com/play/974248
    python3 ikanbot_dl.py --list https://www.ikanbot.com/play/974248
    python3 ikanbot_dl.py --line 3 --episode 1-5 https://www.ikanbot.com/play/1045431

Requires: Python 3.9+, ffmpeg on PATH (or set --ffmpeg / $FFMPEG).
Only download content you have the right to save.
"""

from __future__ import annotations

import argparse
import html as html_mod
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
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ORIGIN = "https://www.ikanbot.com"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
HTTP_TIMEOUT = 30
M3U8_RE = re.compile(r"\.m3u8(?:[?#].*)?$", re.IGNORECASE)


class DownloaderError(Exception):
    pass


@dataclass
class Stream:
    index: int  # 1-based position within its line
    name: str
    url: str


@dataclass
class Line:
    number: int  # 1-based, matches --line
    site_id: int
    flag: str
    streams: list[Stream] = field(default_factory=list)


@dataclass
class VideoInfo:
    video_id: str
    mtype: str
    title: str
    page_url: str
    origin: str


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

def fetch_text(
    url: str,
    referer: str | None = None,
    timeout: int = HTTP_TIMEOUT,
    attempts: int = 3,
) -> str:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/json,*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer

    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 and attempt < attempts:
                last_error = exc
                time.sleep(1.5 * attempt)
                continue
            raise DownloaderError(f"HTTP {exc.code} fetching {url}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Includes SSL EOF, connection resets, and socket timeouts.
            last_error = exc
            if attempt < attempts:
                time.sleep(1.5 * attempt)
                continue
    reason = getattr(last_error, "reason", None) or last_error
    raise DownloaderError(f"Network error fetching {url}: {reason}")


def normalize_page_url(raw: str) -> tuple[str, str]:
    """Return (page_url, origin) from a play URL, path, or bare video id."""
    raw = raw.strip()
    if not raw:
        raise DownloaderError("Empty URL")
    if re.fullmatch(r"\d+", raw):
        return f"{DEFAULT_ORIGIN}/play/{raw}", DEFAULT_ORIGIN
    if raw.startswith("/play/"):
        parsed = urllib.parse.urlparse(DEFAULT_ORIGIN)
        return DEFAULT_ORIGIN + raw, f"{parsed.scheme}://{parsed.netloc}"
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise DownloaderError(
            f"Unrecognized URL '{raw}'. Expected something like "
            f"{DEFAULT_ORIGIN}/play/974248"
        )
    match = re.search(r"/play/(\d+)", parsed.path)
    if not match:
        raise DownloaderError(
            f"URL '{raw}' does not look like a play page (expected /play/<id>)"
        )
    origin = f"{parsed.scheme}://{parsed.netloc}"
    page_url = f"{origin}/play/{match.group(1)}"
    return page_url, origin


# --------------------------------------------------------------------------
# Page + API parsing
# --------------------------------------------------------------------------

def _hidden_input_value(html_text: str, elem_id: str) -> str:
    for tag in re.findall(r"<input\b[^>]*>", html_text, flags=re.IGNORECASE):
        attrs = {
            k.lower(): html_mod.unescape(v)
            for k, v in re.findall(r'([\w-]+)\s*=\s*["\']([^"\']*)["\']', tag)
        }
        if attrs.get("id") == elem_id:
            return attrs.get("value", "")
    return ""


def _extract_title(html_text: str) -> str:
    match = re.search(
        r'<h1[^>]*\bid=["\']video_title["\'][^>]*>(.*?)</h1>',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match:
        title = re.sub(r"<[^>]+>", "", match.group(1))
        title = html_mod.unescape(title).strip()
        if title:
            return title
    match = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
    if match:
        title = html_mod.unescape(match.group(1)).strip()
        title = re.sub(r"[-_|].*?(ikanbot|爱看机器人).*$", "", title, flags=re.IGNORECASE).strip()
        if title:
            return title
    return "video"


def get_video_info(page_url: str, origin: str) -> VideoInfo:
    html_text = fetch_text(page_url)
    video_id = _hidden_input_value(html_text, "current_id")
    if not video_id:
        match = re.search(r"/play/(\d+)", page_url)
        video_id = match.group(1) if match else ""
    mtype = _hidden_input_value(html_text, "mtype") or "1"
    title = _extract_title(html_text)
    if not video_id:
        raise DownloaderError(f"Could not find a video id on {page_url}")
    return VideoInfo(
        video_id=video_id,
        mtype=mtype,
        title=title,
        page_url=page_url,
        origin=origin,
    )


def fetch_lines(info: VideoInfo) -> list[Line]:
    api_url = (
        f"{info.origin}/api/getResN?"
        + urllib.parse.urlencode({"videoId": info.video_id, "mtype": info.mtype, "token": ""})
    )
    text = fetch_text(api_url, referer=info.page_url)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DownloaderError(f"API returned non-JSON response: {text[:200]!r}") from exc

    state = payload.get("state")
    if state != 1:
        message = payload.get("message") or ""
        hint = " (the page may have expired; re-open the play page URL)" if state == -401 else ""
        raise DownloaderError(f"API error: state={state} {message}{hint}".strip())

    raw_lines = (payload.get("data") or {}).get("list") or []
    lines: list[Line] = []
    for raw in raw_lines:
        try:
            entries = json.loads(raw.get("resData") or "[]")
        except (json.JSONDecodeError, TypeError):
            continue
        line = Line(
            number=len(lines) + 1,
            site_id=int(raw.get("siteId") or 0),
            flag="",
        )
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            flag = str(entry.get("flag") or "").strip()
            new_name = str(entry.get("newName") or "").strip()
            # The site overrides the displayed name with newName for mtype == 1
            # when newName is non-empty and not purely numeric.
            use_new_name = bool(new_name) and not new_name.isdigit() and str(info.mtype) == "1"
            for part in str(entry.get("url") or "").split("#"):
                if "$" not in part:
                    continue
                name, link = part.split("$", 1)
                name, link = name.strip(), link.strip()
                if not name or not link or not M3U8_RE.search(link):
                    continue
                display_name = new_name if use_new_name else name
                key = (display_name, link)
                if key in seen:
                    continue
                seen.add(key)
                line.streams.append(Stream(index=len(line.streams) + 1, name=display_name, url=link))
                if not line.flag and flag:
                    line.flag = flag
        if line.streams:
            lines.append(line)
            line.number = len(lines)
    if not lines:
        raise DownloaderError("No playable streams were returned for this page.")
    return lines


# --------------------------------------------------------------------------
# Selection + display
# --------------------------------------------------------------------------

def parse_selection(spec: str | None, count: int) -> list[int]:
    """Parse 'all' | '3' | '1-5' | '1,3,5-7' into ordered 1-based indexes."""
    if count <= 0:
        return []
    if spec is None or spec.strip().lower() == "all":
        return list(range(1, count + 1))
    selected: list[int] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            start_s, _, end_s = chunk.partition("-")
            try:
                start, end = int(start_s), int(end_s)
            except ValueError as exc:
                raise DownloaderError(f"Invalid episode selection '{chunk}'") from exc
            if start > end:
                start, end = end, start
            if start < 1 or end > count:
                raise DownloaderError(
                    f"Episode selection '{chunk}' out of range (1-{count})"
                )
            candidates = range(start, end + 1)
        else:
            try:
                num = int(chunk)
            except ValueError as exc:
                raise DownloaderError(f"Invalid episode selection '{chunk}'") from exc
            if num < 1 or num > count:
                raise DownloaderError(f"Episode {num} out of range (1-{count})")
            candidates = [num]
        for num in candidates:
            if num not in selected:
                selected.append(num)
    return selected


def print_lines(info: VideoInfo, lines: list[Line], only_line: int | None, per_line: int) -> None:
    print(f"Title : {info.title}")
    print(f"ID    : {info.video_id}   type: {info.mtype}   lines: {len(lines)}")
    print()
    for line in lines:
        if only_line is not None and line.number != only_line:
            continue
        print(f"Line {line.number}  [{line.flag or '?'}]  ({len(line.streams)} streams)")
        limit = len(line.streams) if only_line is not None else per_line
        for stream in line.streams[:limit]:
            print(f"  {stream.index:>3}. {stream.name}")
        if len(line.streams) > limit:
            print(f"  ... {len(line.streams) - limit} more (use --list --line {line.number})")
        print()
    if only_line is None and any(len(l.streams) > per_line for l in lines):
        print("Use --list --line N to see every stream of a line.")
        print("Pick a line with --line N and streams with --episode SPEC (e.g. 1, 3 or 1-5).")


# --------------------------------------------------------------------------
# Downloading
# --------------------------------------------------------------------------

def sanitize_filename(name: str, max_len: int = 150) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "video"
    if len(name) > max_len:
        name = name[:max_len].rstrip(" .")
    return name


def find_ffmpeg(explicit: str | None) -> str:
    candidate = explicit or os.environ.get("FFMPEG") or "ffmpeg"
    resolved = shutil.which(candidate)
    if not resolved:
        raise DownloaderError(
            f"ffmpeg not found ({candidate!r}). Install it (e.g. `brew install ffmpeg`) "
            "or pass --ffmpeg /path/to/ffmpeg."
        )
    return resolved


def build_output_path(
    out_dir: Path,
    title: str,
    stream: Stream,
    multi: bool,
    ext: str,
    override_name: str | None,
    used_names: set[str],
) -> Path:
    if override_name:
        if not multi:
            base = override_name
        elif stream.name:
            base = f"{override_name} - {stream.name}"
        else:
            base = f"{override_name} - {stream.index:02d}"
    else:
        parts = [title]
        if stream.name:
            parts.append(stream.name)
        elif multi:
            parts.append(f"{stream.index:02d}")
        base = " - ".join(parts)
    base = sanitize_filename(base)
    candidate = f"{base}.{ext}"
    counter = 2
    while candidate.lower() in used_names:
        candidate = f"{base} ({counter}).{ext}"
        counter += 1
    used_names.add(candidate.lower())
    return out_dir / candidate


def download_stream(
    ffmpeg: str,
    info: VideoInfo,
    stream: Stream,
    out_path: Path,
    fmt: str,
    referer: str,
    quiet: bool,
) -> None:
    ext = fmt
    temp_path = out_path.with_name(out_path.stem + ".part" + out_path.suffix)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
    ]
    if quiet:
        cmd += ["-loglevel", "error", "-nostats"]
    cmd += [
        "-rw_timeout", "30000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-user_agent", USER_AGENT,
        "-referer", referer,
        "-i", stream.url,
        "-c", "copy",
    ]
    if ext == "mp4":
        cmd += ["-bsf:a", "aac_adtstoasc"]
    cmd += [str(temp_path)]

    try:
        result = subprocess.run(cmd)
    except FileNotFoundError as exc:
        raise DownloaderError(f"Failed to launch ffmpeg: {exc}") from exc
    except KeyboardInterrupt:
        _unlink_quiet(temp_path)
        raise

    if result.returncode != 0:
        _unlink_quiet(temp_path)
        raise DownloaderError(
            f"ffmpeg exited with status {result.returncode}. "
            f"The stream may be unavailable; try another --line (or --format ts)."
        )
    if not temp_path.exists() or temp_path.stat().st_size == 0:
        _unlink_quiet(temp_path)
        raise DownloaderError("ffmpeg produced no output; the stream may be empty.")
    os.replace(temp_path, out_path)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ikanbot_dl.py",
        description="Download movies / series from ikanbot play pages via ffmpeg.",
        epilog=(
            "Examples:\n"
            "  %(prog)s https://www.ikanbot.com/play/974248\n"
            "  %(prog)s --list https://www.ikanbot.com/play/974248\n"
            "  %(prog)s --line 3 --episode 1-5 -o ~/Downloads https://www.ikanbot.com/play/1045431\n"
            "  %(prog)s 974248 -e 1 --format ts\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("urls", nargs="+", metavar="URL", help="play page URL, /play/<id> path, or bare video id")
    parser.add_argument("-l", "--list", action="store_true", help="list available lines and streams, then exit")
    parser.add_argument("-n", "--line", type=int, default=1, metavar="N", help="line number to download from (default: 1)")
    parser.add_argument("-e", "--episode", default="all", metavar="SPEC",
                        help="streams within the line: 'all' (default), '3', '1-5', or '1,3,5-7'")
    parser.add_argument("-o", "--output-dir", default=".", metavar="DIR", help="directory for downloaded files (default: .)")
    parser.add_argument("--name", default=None, metavar="NAME", help="override output base filename (without extension)")
    parser.add_argument("--format", choices=["mp4", "ts"], default="mp4", help="container format (default: mp4)")
    parser.add_argument("--overwrite", action="store_true", help="overwrite existing files (default: skip them)")
    parser.add_argument("--ffmpeg", default=None, metavar="PATH", help="path to ffmpeg (default: $FFMPEG or 'ffmpeg' on PATH)")
    parser.add_argument("-q", "--quiet", action="store_true", help="hide ffmpeg progress output")
    return parser


def process_url(raw_url: str, args: argparse.Namespace, ffmpeg: str | None) -> int:
    page_url, origin = normalize_page_url(raw_url)
    info = get_video_info(page_url, origin)
    lines = fetch_lines(info)

    if args.list:
        # If the user explicitly passed --line, show that line in full; otherwise summarize all.
        only = args.line if args._line_explicit else None
        if only is not None and (only < 1 or only > len(lines)):
            raise DownloaderError(f"--line must be between 1 and {len(lines)}")
        print_lines(info, lines, only, per_line=8)
        return 0

    if args.line < 1 or args.line > len(lines):
        raise DownloaderError(f"--line must be between 1 and {len(lines)}")
    line = lines[args.line - 1]
    indexes = parse_selection(args.episode, len(line.streams))
    selected = [line.streams[i - 1] for i in indexes]
    if not selected:
        raise DownloaderError("No streams selected.")

    assert ffmpeg is not None
    out_dir = Path(os.path.expanduser(args.output_dir))
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Title : {info.title}")
    print(f"Line  : {args.line} [{line.flag}] - {len(line.streams)} streams, downloading {len(selected)}")
    multi = len(line.streams) > 1
    used_names: set[str] = set()
    failures = 0

    for pos, stream in enumerate(selected, start=1):
        out_path = build_output_path(
            out_dir, info.title, stream, multi, args.format, args.name, used_names
        )
        referer = f"{info.origin}/"
        if out_path.exists() and out_path.stat().st_size > 0 and not args.overwrite:
            print(f"[{pos}/{len(selected)}] skip (exists): {out_path}")
            continue
        print(f"[{pos}/{len(selected)}] {stream.name}", flush=True)
        print(f"    -> {out_path}", flush=True)
        try:
            download_stream(ffmpeg, info, stream, out_path, args.format, referer, args.quiet)
        except DownloaderError as exc:
            failures += 1
            print(f"    FAILED: {exc}", file=sys.stderr)
        except KeyboardInterrupt:
            print("\nInterrupted.", file=sys.stderr)
            return 130

    if failures:
        print(f"Done with {failures} failed download(s).", file=sys.stderr)
        return 1
    print("Done.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Detect whether --line was explicitly supplied (so --list knows to expand it).
    argv_list = sys.argv[1:] if argv is None else argv
    args._line_explicit = any(
        a in ("-n", "--line") or a.startswith("--line=") for a in argv_list
    )

    try:
        ffmpeg = None if args.list else find_ffmpeg(args.ffmpeg)
        exit_code = 0
        for raw_url in args.urls:
            code = process_url(raw_url, args, ffmpeg)
            exit_code = max(exit_code, code)
        return exit_code
    except DownloaderError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
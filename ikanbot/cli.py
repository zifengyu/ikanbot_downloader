from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .download import DEFAULT_SEGMENTS, Progress, download_stream, find_ffmpeg
from .errors import DownloaderError
from .naming import build_output_path, parse_selection
from .site import Line, VideoInfo, fetch_lines, get_video_info, normalize_page_url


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
            "  %(prog)s --ui https://www.ikanbot.com/play/974248\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("urls", nargs="*", metavar="URL", help="play page URL, /play/<id> path, or bare video id")
    parser.add_argument("--ui", action="store_true", help="run the local web UI (an optional URL is pre-loaded)")
    parser.add_argument("-l", "--list", action="store_true", help="list available lines and streams, then exit")
    parser.add_argument("-n", "--line", type=int, default=1, metavar="N", help="line number to download from (default: 1)")
    parser.add_argument("-e", "--episode", default="all", metavar="SPEC",
                        help="streams within the line: 'all' (default), '3', '1-5', or '1,3,5-7'")
    parser.add_argument("-o", "--output-dir", default=".", metavar="DIR", help="directory for downloaded files (default: .)")
    parser.add_argument("--name", default=None, metavar="NAME", help="override output base filename (without extension)")
    parser.add_argument("--format", choices=["mp4", "ts"], default="mp4", help="container format (default: mp4)")
    parser.add_argument("--overwrite", action="store_true", help="overwrite existing files (default: skip them)")
    parser.add_argument("--ffmpeg", default=None, metavar="PATH", help="path to ffmpeg (default: $FFMPEG or 'ffmpeg' on PATH)")
    parser.add_argument("--segments", type=int, default=DEFAULT_SEGMENTS, metavar="N",
                        help=f"concurrent HLS segment connections (default: {DEFAULT_SEGMENTS}; 0 = stream directly with ffmpeg)")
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

        def _progress(p: Progress, _quiet: bool = args.quiet) -> None:
            if _quiet:
                return
            pct = f"{p.percent:5.1f}%" if p.percent is not None else "  ?  "
            speed = f"  {p.speed}" if p.speed else ""
            end = "\n" if p.done else ""
            sys.stderr.write(f"\r    {pct}{speed}{end}")
            sys.stderr.flush()

        try:
            download_stream(
                ffmpeg, info, stream, out_path, args.format, referer, args.quiet,
                on_progress=_progress, segments=args.segments,
            )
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

    argv_list = sys.argv[1:] if argv is None else argv
    args._line_explicit = any(
        a in ("-n", "--line") or a.startswith("--line=") for a in argv_list
    )

    if args.ui:
        if len(args.urls) > 1:
            parser.error("--ui accepts at most one URL")
        from .ui import serve

        return serve(
            initial_url=args.urls[0] if args.urls else "",
            output_dir=args.output_dir,
            fmt=args.format,
            segments=args.segments,
        )

    if not args.urls:
        parser.error("the following arguments are required: URL (or use --ui)")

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
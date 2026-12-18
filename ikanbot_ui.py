#!/usr/bin/env python3
"""Entry point for the ikanbot local web UI.

Usage:
    python3 ikanbot_ui.py [URL] [--output-dir DIR] [--format {mp4,ts}] [--port PORT] [--no-browser]
"""

import argparse
import sys

from ikanbot.download import DEFAULT_SEGMENTS
from ikanbot.ui import DEFAULT_PORT, serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ikanbot_ui.py",
        description="Local web UI for downloading from ikanbot play pages.",
    )
    parser.add_argument("url", nargs="?", default="", metavar="URL",
                        help="play page URL, /play/<id> path, or bare video id to pre-load")
    parser.add_argument("-o", "--output-dir", default=".", metavar="DIR",
                        help="default output directory shown in the UI (default: .)")
    parser.add_argument("--format", choices=["mp4", "ts"], default="mp4",
                        help="default container format (default: mp4)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, metavar="PORT",
                        help=f"first port to try (default: {DEFAULT_PORT})")
    parser.add_argument("--segments", type=int, default=DEFAULT_SEGMENTS, metavar="N",
                        help=f"default concurrent HLS segment connections (default: {DEFAULT_SEGMENTS})")
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser automatically")
    args = parser.parse_args(argv)
    return serve(
        initial_url=args.url,
        output_dir=args.output_dir,
        fmt=args.format,
        port=args.port,
        segments=args.segments,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    sys.exit(main())
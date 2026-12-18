#!/usr/bin/env python3
"""Entry point for the ikanbot CLI (and, with --ui, the local web UI).

Usage:
    python3 ikanbot_dl.py https://www.ikanbot.com/play/974248
    python3 ikanbot_dl.py --list https://www.ikanbot.com/play/974248
    python3 ikanbot_dl.py --line 3 --episode 1-5 https://www.ikanbot.com/play/1045431
    python3 ikanbot_dl.py --ui [URL]

Requires: Python 3.9+, ffmpeg on PATH (or set --ffmpeg / $FFMPEG).
Only download content you have the right to save.
"""

import sys

from ikanbot.cli import main

if __name__ == "__main__":
    sys.exit(main())
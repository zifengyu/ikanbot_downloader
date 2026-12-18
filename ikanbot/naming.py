from __future__ import annotations

import re
from pathlib import Path

from .errors import DownloaderError
from .site import Stream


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


def sanitize_filename(name: str, max_len: int = 150) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "video"
    if len(name) > max_len:
        name = name[:max_len].rstrip(" .")
    return name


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
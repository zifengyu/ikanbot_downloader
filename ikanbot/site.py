from __future__ import annotations

import html as html_mod
import json
import re
import urllib.parse
from dataclasses import dataclass, field

from .errors import DownloaderError
from .net import DEFAULT_ORIGIN, fetch_text

M3U8_RE = re.compile(r"\.m3u8(?:[?#].*)?$", re.IGNORECASE)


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
from __future__ import annotations

import time
import urllib.error
import urllib.request

from .errors import DownloaderError

DEFAULT_ORIGIN = "https://www.ikanbot.com"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
HTTP_TIMEOUT = 30


def _fetch_raw(
    url: str,
    referer: str | None = None,
    timeout: int = HTTP_TIMEOUT,
    attempts: int = 3,
    accept: str = "text/html,application/json,*/*",
) -> tuple[bytes, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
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
            return raw, charset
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


def fetch_text(
    url: str,
    referer: str | None = None,
    timeout: int = HTTP_TIMEOUT,
    attempts: int = 3,
) -> str:
    raw, charset = _fetch_raw(url, referer=referer, timeout=timeout, attempts=attempts)
    return raw.decode(charset, errors="replace")


def fetch_bytes(
    url: str,
    referer: str | None = None,
    timeout: int = HTTP_TIMEOUT,
    attempts: int = 5,
) -> bytes:
    raw, _ = _fetch_raw(
        url, referer=referer, timeout=timeout, attempts=attempts, accept="*/*"
    )
    return raw
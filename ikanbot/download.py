from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

from .errors import DownloaderError
from .net import USER_AGENT, fetch_bytes, fetch_text
from .site import Stream, VideoInfo

DEFAULT_SEGMENTS = 8
MAX_SEGMENTS = 64


class DownloadCancelled(DownloaderError):
    """Raised when a download is cancelled by the caller."""


@dataclass
class Progress:
    percent: float | None  # None until duration is known
    out_time: float  # seconds downloaded so far
    duration: float | None  # seconds, if known
    speed: str  # e.g. "1.23x", or ""
    done: bool = False


class _PlaylistUnsupported(Exception):
    """The playlist uses features the concurrent segment downloader can't handle."""


_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_CLOCK_RE = re.compile(r"(\d+):(\d+):(\d+(?:\.\d+)?)")
_EXTINF_RE = re.compile(r"#EXTINF:([\d.]+)")
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_METHOD_RE = re.compile(r"METHOD=([A-Z0-9-]+)", re.IGNORECASE)
_URI_RE = re.compile(r'URI="([^"]+)"')
_IV_RE = re.compile(r"IV=0x([0-9A-Fa-f]+)")
_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:(\d+)")

# (method, resolved key URI, IV string or None)
KeyInfo = tuple[str, str, str | None]


def _clock_to_seconds(clock: str) -> float | None:
    match = _CLOCK_RE.fullmatch(clock.strip())
    if not match:
        return None
    h, m, s = match.groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def find_ffmpeg(explicit: str | None) -> str:
    candidate = explicit or os.environ.get("FFMPEG") or "ffmpeg"
    resolved = shutil.which(candidate)
    if not resolved:
        raise DownloaderError(
            f"ffmpeg not found ({candidate!r}). Install it (e.g. `brew install ffmpeg`) "
            "or pass --ffmpeg /path/to/ffmpeg."
        )
    return resolved


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _rmtree_quiet(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _progress_once(
    on_progress,
    percent: float | None,
    out_time: float,
    duration: float | None,
    speed: str,
    done: bool = False,
) -> None:
    if on_progress is not None:
        on_progress(Progress(percent=percent, out_time=out_time, duration=duration, speed=speed, done=done))


class _FfmpegRun:
    """Runs an ffmpeg command, parsing -progress output and supporting cancel."""

    def __init__(
        self,
        cmd: list[str],
        on_progress=None,
        cancel: threading.Event | None = None,
        fallback_duration: float | None = None,
    ) -> None:
        self.cmd = cmd
        self.on_progress = on_progress
        self.cancel = cancel
        self.fallback_duration = fallback_duration
        self.returncode: int | None = None
        self.stderr_tail: list[str] = []

    def run(self) -> int:
        try:
            proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise DownloaderError(f"Failed to launch ffmpeg: {exc}") from exc

        lines: queue.Queue[str | None] = queue.Queue()

        def _pump() -> None:
            assert proc.stdout is not None
            try:
                for raw_line in proc.stdout:
                    lines.put(raw_line)
            finally:
                lines.put(None)

        threading.Thread(target=_pump, daemon=True).start()

        duration: float | None = self.fallback_duration
        out_time = 0.0
        speed = ""
        cancelled = False

        def _emit(done: bool = False) -> None:
            percent = None
            if duration and duration > 0:
                percent = max(0.0, min(100.0, out_time / duration * 100.0))
            _progress_once(self.on_progress, percent, out_time, duration, speed, done)

        try:
            finished = False
            while not finished:
                if self.cancel is not None and self.cancel.is_set():
                    cancelled = True
                    break
                try:
                    line = lines.get(timeout=0.2)
                except queue.Empty:
                    continue
                if line is None:
                    finished = True
                    break
                line = line.rstrip("\r\n")
                if not line:
                    continue
                if "Duration:" in line:
                    match = _DURATION_RE.search(line)
                    if match:
                        h, m, s = match.groups()
                        duration = int(h) * 3600 + int(m) * 60 + float(s)
                elif "=" in line and " " not in line.split("=", 1)[0]:
                    key, _, value = line.partition("=")
                    if key == "out_time_us" and value.isdigit():
                        out_time = int(value) / 1_000_000
                        _emit()
                    elif key == "out_time_ms" and value.isdigit():
                        # Older ffmpeg only reports out_time_ms (also in microseconds).
                        out_time = int(value) / 1_000_000
                        _emit()
                    elif key == "out_time":
                        parsed = _clock_to_seconds(value)
                        if parsed is not None and not out_time:
                            out_time = parsed
                            _emit()
                    elif key == "speed":
                        speed = value
                    elif key == "progress" and value == "end":
                        _emit(done=True)
                else:
                    self.stderr_tail.append(line)
                    if len(self.stderr_tail) > 20:
                        self.stderr_tail.pop(0)
            if cancelled:
                self._terminate(proc)
                raise DownloadCancelled("Download cancelled")
            self.returncode = proc.wait()
            return self.returncode
        except KeyboardInterrupt:
            self._terminate(proc)
            raise

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def _ffmpeg_error(status: int, stderr_tail: list[str]) -> str:
    detail = ""
    for line in reversed(stderr_tail):
        if line.strip():
            detail = f": {line.strip()}"
            break
    return (
        f"ffmpeg exited with status {status}. "
        f"The stream may be unavailable; try another --line (or --format ts).{detail}"
    )


def _parse_m3u8(
    text: str, base_url: str
) -> tuple[list[tuple[float, str]], float, list[tuple[int, str]], KeyInfo | None, int]:
    """Return (segments[(duration, url)], total_duration, variants[(bandwidth, url)], key, media_sequence)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("#EXTM3U"):
        raise _PlaylistUnsupported("not an m3u8 playlist")

    segments: list[tuple[float, str]] = []
    variants: list[tuple[int, str]] = []
    pending_duration = 0.0
    pending_bandwidth: int | None = None
    has_endlist = False
    key: KeyInfo | None = None
    saw_none_key = False
    media_sequence = 0

    for line in lines[1:]:
        if line.startswith("#EXT-X-STREAM-INF"):
            match = _BANDWIDTH_RE.search(line)
            pending_bandwidth = int(match.group(1)) if match else 0
        elif line.startswith("#EXT-X-KEY"):
            method_match = _METHOD_RE.search(line)
            method = method_match.group(1).upper() if method_match else ""
            if method == "NONE":
                saw_none_key = True
            elif method == "AES-128":
                uri_match = _URI_RE.search(line)
                if not uri_match:
                    raise _PlaylistUnsupported("AES-128 key without URI")
                iv_match = _IV_RE.search(line)
                new_key: KeyInfo = (
                    method,
                    urllib.parse.urljoin(base_url, uri_match.group(1)),
                    iv_match.group(1) if iv_match else None,
                )
                if key is not None and new_key != key:
                    raise _PlaylistUnsupported("key rotation")
                key = new_key
            else:
                raise _PlaylistUnsupported(f"unsupported encryption method {method}")
        elif line.startswith("#EXT-X-MAP") or line.startswith("#EXT-X-BYTERANGE"):
            raise _PlaylistUnsupported("fMP4 / byte-range segments")
        elif line.startswith("#EXT-X-ENDLIST"):
            has_endlist = True
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq_match = _SEQ_RE.match(line)
            if seq_match:
                media_sequence = int(seq_match.group(1))
        elif line.startswith("#EXTINF:"):
            match = _EXTINF_RE.search(line)
            pending_duration = float(match.group(1)) if match else 0.0
        elif line.startswith("#"):
            continue
        else:
            url = urllib.parse.urljoin(base_url, line)
            if pending_bandwidth is not None:
                variants.append((pending_bandwidth, url))
                pending_bandwidth = None
            else:
                segments.append((pending_duration, url))
                pending_duration = 0.0

    if key is not None and saw_none_key:
        raise _PlaylistUnsupported("mixed encrypted and unencrypted segments")
    total = sum(d for d, _ in segments)
    if variants:
        return [], total, variants, None, media_sequence
    if not has_endlist:
        raise _PlaylistUnsupported("playlist is live or has no ENDLIST")
    if not segments:
        raise _PlaylistUnsupported("playlist has no segments")
    return segments, total, [], key, media_sequence


def _resolve_playlist(
    playlist_url: str, referer: str
) -> tuple[list[tuple[float, str]], float, KeyInfo | None, int]:
    url = playlist_url
    for _ in range(3):
        text = fetch_text(url, referer=referer)
        segments, total, variants, key, media_sequence = _parse_m3u8(text, url)
        if variants:
            # Master playlist: pick the highest-bandwidth variant.
            url = max(variants, key=lambda item: item[0])[1]
            continue
        return segments, total, key, media_sequence
    raise _PlaylistUnsupported("too many nested playlists")


def _write_local_playlist(
    parts_dir: Path,
    segments: list[tuple[float, str]],
    key: KeyInfo | None,
    media_sequence: int,
) -> Path:
    target_duration = max(1, int(max((d for d, _ in segments), default=1) + 0.999))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target_duration}",
        f"#EXT-X-MEDIA-SEQUENCE:{media_sequence}",
    ]
    if key is not None:
        key_line = '#EXT-X-KEY:METHOD=AES-128,URI="key0.key"'
        if key[2]:
            lines_iv = key[2]
            key_line += f",IV=0x{lines_iv}"
        lines.append(key_line)
    for index, (duration, _url) in enumerate(segments):
        lines.append(f"#EXTINF:{duration},")
        lines.append(f"{index:06d}.ts")
    lines.append("#EXT-X-ENDLIST")
    playlist_path = parts_dir / "index.m3u8"
    playlist_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return playlist_path


def _download_segments(
    ffmpeg: str,
    stream: Stream,
    out_path: Path,
    fmt: str,
    referer: str,
    quiet: bool,
    on_progress,
    cancel: threading.Event | None,
    concurrency: int,
) -> None:
    """Concurrent HLS segment download + local decrypt/remux. Falls back via _PlaylistUnsupported."""
    segments, total_duration, key, media_sequence = _resolve_playlist(stream.url, referer)
    concurrency = max(1, min(int(concurrency), MAX_SEGMENTS))

    temp_path = out_path.with_name(out_path.stem + ".part" + out_path.suffix)
    parts_dir = out_path.with_name(out_path.stem + ".parts")
    _rmtree_quiet(parts_dir)
    parts_dir.mkdir(parents=True, exist_ok=True)

    if key is not None:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("Download cancelled")
        key_bytes = fetch_bytes(key[1], referer=referer)
        (parts_dir / "key0.key").write_bytes(key_bytes)

    started = time.monotonic()
    completed_duration = 0.0
    last_emit = 0.0

    def _emit(done: bool = False) -> None:
        elapsed = max(time.monotonic() - started, 0.001)
        speed = f"{completed_duration / elapsed:.2f}x"
        percent = (completed_duration / total_duration * 100.0) if total_duration > 0 else None
        _progress_once(on_progress, percent, completed_duration, total_duration, speed, done)

    def _fetch_one(index: int, url: str) -> None:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("Download cancelled")
        data = fetch_bytes(url, referer=referer)
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("Download cancelled")
        (parts_dir / f"{index:06d}.ts").write_bytes(data)

    try:
        executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="hls-seg")
        try:
            futures = {
                executor.submit(_fetch_one, i, url): (i, dur)
                for i, (dur, url) in enumerate(segments)
            }
            pending = set(futures)
            while pending:
                if cancel is not None and cancel.is_set():
                    for fut in pending:
                        fut.cancel()
                    raise DownloadCancelled("Download cancelled")
                done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                for fut in done:
                    fut.result()  # re-raise worker errors
                    completed_duration += futures[fut][1]
                now = time.monotonic()
                if done and (now - last_emit >= 0.25 or not pending):
                    last_emit = now
                    _emit()
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("Download cancelled")

        playlist_path = _write_local_playlist(parts_dir, segments, key, media_sequence)

        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-y",
            "-stats_period", "0.5",
            "-progress", "pipe:1",
            "-protocol_whitelist", "file,crypto,data",
            "-allowed_extensions", "ALL",
            "-i", str(playlist_path),
            "-c", "copy",
        ]
        if fmt == "mp4":
            cmd += ["-bsf:a", "aac_adtstoasc"]
        cmd += [str(temp_path)]

        runner = _FfmpegRun(cmd, on_progress=None, cancel=cancel, fallback_duration=total_duration)
        try:
            returncode = runner.run()
        except DownloadCancelled:
            _unlink_quiet(temp_path)
            raise
        except KeyboardInterrupt:
            _unlink_quiet(temp_path)
            raise

        if returncode != 0:
            _unlink_quiet(temp_path)
            raise DownloaderError(_ffmpeg_error(returncode, runner.stderr_tail))
        if not temp_path.exists() or temp_path.stat().st_size == 0:
            _unlink_quiet(temp_path)
            raise DownloaderError("ffmpeg produced no output; the stream may be empty.")
        os.replace(temp_path, out_path)
        _emit(done=True)
    finally:
        _rmtree_quiet(parts_dir)


def _download_direct(
    ffmpeg: str,
    info: VideoInfo,
    stream: Stream,
    out_path: Path,
    fmt: str,
    referer: str,
    on_progress,
    cancel: threading.Event | None,
) -> None:
    temp_path = out_path.with_name(out_path.stem + ".part" + out_path.suffix)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-stats_period", "0.5",
        "-progress", "pipe:1",
        "-rw_timeout", "30000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-user_agent", USER_AGENT,
        "-referer", referer,
        "-i", stream.url,
        "-c", "copy",
    ]
    if fmt == "mp4":
        cmd += ["-bsf:a", "aac_adtstoasc"]
    cmd += [str(temp_path)]

    runner = _FfmpegRun(cmd, on_progress=on_progress, cancel=cancel)
    try:
        returncode = runner.run()
    except (DownloadCancelled, KeyboardInterrupt):
        _unlink_quiet(temp_path)
        raise

    if returncode != 0:
        _unlink_quiet(temp_path)
        raise DownloaderError(_ffmpeg_error(returncode, runner.stderr_tail))
    if not temp_path.exists() or temp_path.stat().st_size == 0:
        _unlink_quiet(temp_path)
        raise DownloaderError("ffmpeg produced no output; the stream may be empty.")
    os.replace(temp_path, out_path)


def download_stream(
    ffmpeg: str,
    info: VideoInfo,
    stream: Stream,
    out_path: Path,
    fmt: str,
    referer: str,
    quiet: bool,
    on_progress: "callable[[Progress], None] | None" = None,
    cancel: threading.Event | None = None,
    segments: int = DEFAULT_SEGMENTS,
) -> None:
    """Download one Stream to out_path.

    When ``segments`` > 1, HLS playlists are fetched with that many concurrent
    connections and remuxed locally; unsupported playlists (encrypted, fMP4,
    live) fall back to a single ffmpeg pass. ``segments <= 1`` always uses the
    direct ffmpeg pass.
    """
    if segments is not None and int(segments) > 1:
        try:
            _download_segments(
                ffmpeg, stream, out_path, fmt, referer, quiet,
                on_progress, cancel, int(segments),
            )
            return
        except _PlaylistUnsupported:
            pass
    _download_direct(ffmpeg, info, stream, out_path, fmt, referer, on_progress, cancel)
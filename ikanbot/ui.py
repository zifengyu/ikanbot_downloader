from __future__ import annotations

import json
import os
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .download import (
    DEFAULT_SEGMENTS,
    MAX_SEGMENTS,
    DownloadCancelled,
    Progress,
    download_stream,
    find_ffmpeg,
)
from .errors import DownloaderError
from .naming import build_output_path
from .site import fetch_lines, get_video_info, normalize_page_url

DEFAULT_PORT = 8765
HOST = "127.0.0.1"


# --------------------------------------------------------------------------
# Download job state
# --------------------------------------------------------------------------

class JobManager:
    """Runs at most one download batch at a time and exposes its state."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._job: dict | None = None
        self._thread: threading.Thread | None = None

    def snapshot(self) -> dict | None:
        with self._lock:
            if self._job is None:
                return None
            return json.loads(json.dumps(self._job))

    def is_active(self) -> bool:
        with self._lock:
            return bool(self._job and self._job["state"] == "downloading")

    def start(self, payload: dict) -> dict:
        with self._lock:
            if self._job and self._job["state"] == "downloading":
                raise DownloaderError("A download is already in progress.")
            self._cancel = threading.Event()
            job = {
                "state": "downloading",
                "line": int(payload.get("line", 0)),
                "total": len(payload.get("streams") or []),
                "position": 0,
                "current": None,
                "items": [],
                "progress": {"percent": None, "out_time": 0.0, "duration": None, "speed": ""},
                "error": None,
            }
            self._job = job
        self._thread = threading.Thread(target=self._run, args=(payload, self._cancel), daemon=True)
        self._thread.start()
        return job

    def cancel(self) -> bool:
        with self._lock:
            if not (self._job and self._job["state"] == "downloading"):
                return False
            self._cancel.set()
            return True

    def _update(self, **changes) -> None:
        with self._lock:
            if self._job is not None:
                self._job.update(changes)

    def _run(self, payload: dict, cancel: threading.Event) -> None:
        try:
            raw_url = str(payload.get("url") or "").strip()
            page_url, origin = normalize_page_url(raw_url)
            info = get_video_info(page_url, origin)
            lines = fetch_lines(info)
            line_number = int(payload.get("line") or 0)
            if line_number < 1 or line_number > len(lines):
                raise DownloaderError(f"Line must be between 1 and {len(lines)}")
            line = lines[line_number - 1]
            wanted = [int(i) for i in payload.get("streams") or []]
            selected = [line.streams[i - 1] for i in wanted if 1 <= i <= len(line.streams)]
            if not selected:
                raise DownloaderError("No streams selected.")

            fmt = str(payload.get("format") or "mp4")
            if fmt not in ("mp4", "ts"):
                raise DownloaderError(f"Unsupported format: {fmt}")
            overwrite = bool(payload.get("overwrite"))
            try:
                seg_count = int(payload.get("segments", DEFAULT_SEGMENTS))
            except (TypeError, ValueError):
                seg_count = DEFAULT_SEGMENTS
            seg_count = max(0, min(seg_count, MAX_SEGMENTS))
            out_dir = Path(os.path.expanduser(str(payload.get("output_dir") or "."))).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)

            ffmpeg = find_ffmpeg(payload.get("ffmpeg") or None)

            multi = len(line.streams) > 1
            referer = f"{info.origin}/"
            used_names: set[str] = set()
            items = [{"name": s.name, "status": "pending", "path": None, "error": None} for s in selected]

            with self._lock:
                if self._job is not None:
                    self._job["items"] = items
                    self._job["total"] = len(selected)

            for pos, (stream, item) in enumerate(zip(selected, items), start=1):
                out_path = build_output_path(out_dir, info.title, stream, multi, fmt, None, used_names)
                if out_path.exists() and out_path.stat().st_size > 0 and not overwrite:
                    item["status"] = "skipped"
                    item["path"] = str(out_path)
                    self._update(position=pos - 1, current=stream.name)
                    continue
                item["status"] = "downloading"
                item["path"] = str(out_path)
                self._update(position=pos, current=stream.name)

                def _on_progress(p: Progress, _item=item) -> None:
                    self._update(
                        progress={
                            "percent": p.percent,
                            "out_time": p.out_time,
                            "duration": p.duration,
                            "speed": p.speed,
                        }
                    )

                try:
                    download_stream(
                        ffmpeg, info, stream, out_path, fmt, referer, True,
                        on_progress=_on_progress, cancel=cancel, segments=seg_count,
                    )
                    item["status"] = "done"
                except DownloadCancelled:
                    item["status"] = "cancelled"
                    raise
                except DownloaderError as exc:
                    item["status"] = "failed"
                    item["error"] = str(exc)

            failed = any(i["status"] == "failed" for i in items)
            self._update(state="failed" if failed else "done", current=None)
        except DownloadCancelled:
            with self._lock:
                if self._job is not None:
                    for i in self._job["items"]:
                        if i["status"] in ("pending", "downloading"):
                            i["status"] = "cancelled"
                    self._job.update(state="cancelled", current=None)
        except Exception as exc:  # surface anything to the UI
            self._update(state="failed", current=None, error=str(exc))


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

def _page_payload(raw_url: str) -> dict:
    page_url, origin = normalize_page_url(raw_url)
    info = get_video_info(page_url, origin)
    lines = fetch_lines(info)
    return {
        "title": info.title,
        "video_id": info.video_id,
        "mtype": info.mtype,
        "page_url": page_url,
        "lines": [
            {
                "number": line.number,
                "flag": line.flag,
                "streams": [{"index": s.index, "name": s.name} for s in line.streams],
            }
            for line in lines
        ],
    }


class AppState:
    def __init__(self, initial_url: str, output_dir: str, fmt: str, segments: int) -> None:
        self.initial_url = initial_url
        self.output_dir = str(Path(os.path.expanduser(output_dir)).resolve())
        self.format = fmt
        self.segments = max(0, min(int(segments), MAX_SEGMENTS))
        self.jobs = JobManager()


def make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ikanbot-ui/0.2"

        def log_message(self, fmt: str, *args) -> None:  # keep the terminal quiet
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: dict) -> None:
            self._send(status, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise DownloaderError("Invalid JSON body") from exc
            if not isinstance(data, dict):
                raise DownloaderError("JSON body must be an object")
            return data

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if parsed.path == "/api/config":
                self._json(200, {
                    "cwd": state.output_dir,
                    "format": state.format,
                    "segments": state.segments,
                    "initial_url": state.initial_url,
                })
                return
            if parsed.path == "/api/page":
                query = urllib.parse.parse_qs(parsed.query)
                url = (query.get("url") or [""])[0]
                try:
                    self._json(200, {"ok": True, "page": _page_payload(url)})
                except DownloaderError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return
            if parsed.path == "/api/status":
                self._json(200, {"ok": True, "job": state.jobs.snapshot()})
                return
            self._json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/download":
                try:
                    payload = self._read_json()
                    job = state.jobs.start(payload)
                    self._json(200, {"ok": True, "job": job})
                except DownloaderError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return
            if parsed.path == "/api/cancel":
                cancelled = state.jobs.cancel()
                self._json(200, {"ok": True, "cancelled": cancelled})
                return
            self._json(404, {"ok": False, "error": "Not found"})

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def find_server(handler, start_port: int = DEFAULT_PORT, attempts: int = 50) -> _Server:
    last_error: OSError | None = None
    for port in range(start_port, start_port + attempts):
        try:
            return _Server((HOST, port), handler)
        except OSError as exc:
            last_error = exc
    raise DownloaderError(f"Could not bind a local port near {start_port}: {last_error}")


def serve(
    initial_url: str = "",
    output_dir: str = ".",
    fmt: str = "mp4",
    port: int | None = None,
    open_browser: bool = True,
    segments: int = DEFAULT_SEGMENTS,
) -> int:
    state = AppState(initial_url, output_dir, fmt, segments)
    handler = make_handler(state)
    try:
        server = find_server(handler, port or DEFAULT_PORT)
    except DownloaderError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    url = f"http://{HOST}:{server.server_address[1]}/"
    print(f"ikanbot UI running at {url}  (Ctrl+C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        state.jobs.cancel()
        server.server_close()
    return 0


PAGE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ikanbot downloader</title>
<style>
  :root {
    --bg: #f6f7f9; --panel: #ffffff; --text: #1c2024; --muted: #6b7280;
    --border: #e3e6ea; --accent: #2563eb; --accent-text: #ffffff;
    --ok: #15803d; --err: #b91c1c; --warn: #b45309;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #111418; --panel: #1a1f26; --text: #e6e9ee; --muted: #9aa4b2;
      --border: #2c3440; --accent: #3b82f6; --accent-text: #ffffff;
      --ok: #4ade80; --err: #f87171; --warn: #fbbf24;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px 16px; background: var(--bg); color: var(--text);
    font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  main { max-width: 960px; margin: 0 auto; display: grid; gap: 16px; }
  h1 { font-size: 20px; margin: 0; }
  .panel {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 16px;
  }
  .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  input[type=text], select {
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 10px; font: inherit; min-width: 0;
  }
  input[type=text] { flex: 1 1 320px; }
  input[type=number] { width: 72px; }
  button {
    background: var(--accent); color: var(--accent-text); border: 0; border-radius: 8px;
    padding: 8px 14px; font: inherit; cursor: pointer;
  }
  button.secondary { background: transparent; color: var(--text); border: 1px solid var(--border); }
  button:disabled { opacity: .5; cursor: not-allowed; }
  .muted { color: var(--muted); font-size: 13px; }
  .error { color: var(--err); }
  .ok { color: var(--ok); }
  .warn { color: var(--warn); }
  .grid { display: grid; grid-template-columns: 280px 1fr; gap: 16px; }
  @media (max-width: 720px) { .grid { grid-template-columns: 1fr; } }
  .list { display: grid; gap: 6px; max-height: 420px; overflow: auto; }
  .item {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; cursor: pointer;
    background: transparent; color: var(--text); text-align: left; width: 100%;
  }
  .item.selected { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent) inset; }
  .stream-name { overflow-wrap: anywhere; }
  .progress {
    height: 10px; background: var(--bg); border: 1px solid var(--border);
    border-radius: 999px; overflow: hidden;
  }
  .progress > div { height: 100%; width: 0%; background: var(--accent); transition: width .25s; }
  .hidden { display: none !important; }
  .out-dir { flex: 1 1 260px; }
  label { display: inline-flex; align-items: center; gap: 6px; }
</style>
</head>
<body>
<main>
  <h1>ikanbot downloader</h1>

  <section class="panel">
    <form id="url-form" class="row">
      <input id="url" type="text" placeholder="Play page URL, /play/&lt;id&gt;, or video id" autocomplete="off">
      <button type="submit" id="load-btn">Load</button>
    </form>
    <div id="message" class="muted" style="margin-top:8px"></div>
  </section>

  <section id="page-panel" class="panel hidden">
    <div id="title" style="font-weight:600;margin-bottom:12px"></div>
    <div class="grid">
      <div>
        <div class="muted" style="margin-bottom:6px">Lines</div>
        <div id="lines" class="list"></div>
      </div>
      <div>
        <div class="row" style="justify-content:space-between;margin-bottom:6px">
          <div class="muted">Streams</div>
          <button id="download-all" class="secondary" type="button">Download all</button>
        </div>
        <div id="streams" class="list"></div>
      </div>
    </div>
  </section>

  <section class="panel">
    <div class="muted" style="margin-bottom:8px">Options</div>
    <div class="row">
      <label class="out-dir">Output folder
        <input id="output-dir" type="text" style="flex:1">
      </label>
      <label>Format
        <select id="format"><option value="mp4">mp4</option><option value="ts">ts</option></select>
      </label>
      <label>Connections
        <input id="segments" type="number" min="0" max="64" value="8" title="Concurrent HLS segment connections (0 = direct ffmpeg stream)">
      </label>
      <label><input id="overwrite" type="checkbox"> Overwrite existing</label>
    </div>
  </section>

  <section id="job-panel" class="panel hidden">
    <div class="row" style="justify-content:space-between">
      <div id="job-title" style="font-weight:600"></div>
      <button id="cancel-btn" class="secondary" type="button">Cancel</button>
    </div>
    <div style="margin:10px 0 6px" class="progress"><div id="progress-bar"></div></div>
    <div id="job-progress" class="muted"></div>
    <div id="job-items" class="list" style="margin-top:10px"></div>
  </section>
</main>

<script>
const $ = (id) => document.getElementById(id);
let page = null;
let selectedLine = null;
let pollTimer = null;
let busy = false;

function setMessage(text, cls) {
  const el = $('message');
  el.textContent = text || '';
  el.className = 'muted' + (cls ? ' ' + cls : '');
}

async function api(path, options) {
  const resp = await fetch(path, options);
  const data = await resp.json().catch(() => ({ ok: false, error: 'Invalid server response' }));
  if (!resp.ok || data.ok === false) throw new Error(data.error || ('HTTP ' + resp.status));
  return data;
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function init() {
  try {
    const cfg = await api('/api/config');
    $('output-dir').value = cfg.cwd;
    $('format').value = cfg.format;
    $('segments').value = cfg.segments;
    if (cfg.initial_url) {
      $('url').value = cfg.initial_url;
      loadPage(cfg.initial_url);
    }
    const st = await api('/api/status');
    if (st.job) { showJob(st.job); if (st.job.state === 'downloading') startPolling(); }
  } catch (e) { setMessage(e.message, 'error'); }
}

async function loadPage(url) {
  setMessage('Loading ' + url + '…');
  $('load-btn').disabled = true;
  try {
    const data = await api('/api/page?url=' + encodeURIComponent(url));
    page = data.page;
    selectedLine = null;
    renderPage();
    setMessage('Loaded ' + page.lines.length + ' line(s).');
  } catch (e) {
    page = null;
    $('page-panel').classList.add('hidden');
    setMessage(e.message, 'error');
  } finally {
    $('load-btn').disabled = false;
  }
}

function renderPage() {
  $('page-panel').classList.remove('hidden');
  $('title').textContent = page.title + '  (ID ' + page.video_id + ')';
  const linesBox = $('lines');
  linesBox.replaceChildren();
  page.lines.forEach((line) => {
    const btn = el('button', 'item');
    btn.type = 'button';
    const left = el('span', '', 'Line ' + line.number + '  [' + (line.flag || '?') + ']');
    const right = el('span', 'muted', line.streams.length + ' streams');
    btn.append(left, right);
    if (selectedLine === line.number) btn.classList.add('selected');
    btn.addEventListener('click', () => { selectedLine = line.number; renderPage(); });
    linesBox.append(btn);
  });
  renderStreams();
}

function renderStreams() {
  const box = $('streams');
  box.replaceChildren();
  $('download-all').classList.add('hidden');
  if (selectedLine === null) {
    box.append(el('div', 'muted', 'Select a line to see its streams.'));
    return;
  }
  const line = page.lines.find((l) => l.number === selectedLine);
  $('download-all').classList.remove('hidden');
  line.streams.forEach((stream) => {
    const btn = el('button', 'item');
    btn.type = 'button';
    btn.append(el('span', 'stream-name', stream.index + '. ' + stream.name));
    btn.append(el('span', 'muted', 'Download'));
    btn.addEventListener('click', () => startDownload([stream.index]));
    box.append(btn);
  });
}

function options() {
  return {
    url: page.page_url,
    line: selectedLine,
    output_dir: $('output-dir').value,
    format: $('format').value,
    segments: parseInt($('segments').value, 10),
    overwrite: $('overwrite').checked,
  };
}

async function startDownload(streams) {
  if (busy) return;
  if (!page || selectedLine === null) return;
  try {
    const data = await api('/api/download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign(options(), { streams })),
    });
    showJob(data.job);
    startPolling();
  } catch (e) {
    setMessage(e.message, 'error');
  }
}

function fmtTime(sec) {
  if (sec === null || sec === undefined) return '?';
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(s).padStart(2, '0');
}

function showJob(job) {
  $('job-panel').classList.remove('hidden');
  const active = job.state === 'downloading';
  busy = active;
  $('cancel-btn').classList.toggle('hidden', !active);
  $('download-all').disabled = active;
  let title = 'Download';
  if (active) title = job.current ? ('Downloading ' + job.current) : 'Starting…';
  else if (job.state === 'done') title = 'Done';
  else if (job.state === 'cancelled') title = 'Cancelled';
  else if (job.state === 'failed') title = job.error ? 'Failed: ' + job.error : 'Finished with failures';
  $('job-title').textContent = title;
  $('job-title').className = job.state === 'done' ? 'ok' : (job.state === 'failed' ? 'error' : '');

  const p = job.progress || {};
  const pct = p.percent;
  $('progress-bar').style.width = (pct === null || pct === undefined ? 0 : pct) + '%';
  let progressText = '';
  if (active) {
    const parts = [];
    if (pct !== null && pct !== undefined) parts.push(pct.toFixed(1) + '%');
    parts.push(fmtTime(p.out_time) + (p.duration ? ' / ' + fmtTime(p.duration) : ''));
    if (p.speed) parts.push(p.speed);
    if (job.position && job.total) parts.push('item ' + job.position + ' of ' + job.total);
    progressText = parts.join(' · ');
  } else if (job.state === 'done') {
    $('progress-bar').style.width = '100%';
  }
  $('job-progress').textContent = progressText;

  const itemsBox = $('job-items');
  itemsBox.replaceChildren();
  (job.items || []).forEach((item) => {
    const row = el('div', 'item');
    row.style.cursor = 'default';
    const left = el('span', 'stream-name', item.name);
    let statusText = item.status;
    let cls = 'muted';
    if (item.status === 'done') cls = 'ok';
    else if (item.status === 'failed') { cls = 'error'; statusText = 'failed: ' + (item.error || ''); }
    else if (item.status === 'downloading') cls = 'warn';
    else if (item.status === 'skipped') cls = 'muted';
    const right = el('span', cls, statusText);
    row.append(left, right);
    if (item.path && item.status !== 'pending') row.title = item.path;
    itemsBox.append(row);
  });
}

function startPolling() {
  stopPolling();
  pollTimer = setInterval(poll, 500);
}

function stopPolling() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

async function poll() {
  try {
    const st = await api('/api/status');
    if (st.job) {
      showJob(st.job);
      if (st.job.state !== 'downloading') stopPolling();
    } else stopPolling();
  } catch (e) { /* keep trying */ }
}

$('url-form').addEventListener('submit', (ev) => {
  ev.preventDefault();
  const url = $('url').value.trim();
  if (url) loadPage(url);
});

$('download-all').addEventListener('click', () => {
  if (!page || selectedLine === null) return;
  const line = page.lines.find((l) => l.number === selectedLine);
  startDownload(line.streams.map((s) => s.index));
});

$('cancel-btn').addEventListener('click', async () => {
  try { await api('/api/cancel', { method: 'POST' }); } catch (e) { setMessage(e.message, 'error'); }
});

init();
</script>
</body>
</html>
"""
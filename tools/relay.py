#!/usr/bin/env python3
"""Read-only Icecast-style public relay for myradio's broadcast output. Standard library only.

Source side (default 127.0.0.1:8001): accepts myradio's `PUT /live.mp3` with HTTP Basic auth.
Listen side (default 127.0.0.1:8000): GET/HEAD-only public listener page + `/live.mp3` + `/now.json`.
Zero studio control endpoints or tokens are ever exposed on the listen port.

Zero-dropout streaming architecture:
- Keeps a 512 KB (~32 s) monotonic ring buffer indexed by (stream_id, byte_offset).
- Supports exact-byte resume via `GET /live.mp3?sid=<id>&after=<offset>` (emitting X-Stream-Id /
  X-Stream-Offset headers) while remaining 100% compatible with plain MP3 players (mpv, VLC, Safari).
- Browser player uses MediaSource (MSE `audio/mpeg`) + background `fetch()`: when Linux netlink
  churn (e.g. Docker veth create/destroy -> Chrome ERR_NETWORK_CHANGED) or a proxy hiccup drops
  the HTTP socket, playback continues uninterrupted from the ~6 s SourceBuffer while fetch()
  silently resumes at the exact next byte ~150 ms later.
- Full MediaSession MPRIS pause/resume handling (e.g. push-to-talk dictation tools or media keys)
  stays quiet while paused and jumps cleanly to the live edge on resume.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import html
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

MOUNT = "/live.mp3"
BURST = 96 * 1024               # ~6 s initial buffer for instant smooth playback
RING_BYTES = 512 * 1024         # ~32 s exact-byte resume history
MAX_BACKLOG = 2 * 1024 * 1024   # 2 MiB backlog tolerance before dropping a stalled client
MAX_LISTENERS = 64
HEADER_LIMIT = 8192
HEADER_TIMEOUT = 10

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name}</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px;
    background: radial-gradient(circle at 20% 20%, #152238 0%, #0b0e14 60%, #07090d 100%);
    color: #e6ecf5; font: 15px/1.55 ui-sans-serif, system-ui, -apple-system, sans-serif;
  }}
  main {{
    width: 100%; max-width: 480px; padding: 28px; border-radius: 18px;
    background: rgba(17, 22, 33, 0.88); border: 1px solid rgba(110, 212, 195, 0.22);
    box-shadow: 0 24px 70px rgba(0, 0, 0, 0.55);
  }}
  .badge {{
    display: inline-flex; align-items: center; gap: 8px; padding: 4px 11px; border-radius: 999px;
    background: rgba(45, 212, 191, 0.12); border: 1px solid rgba(45, 212, 191, 0.35);
    color: #6ee7d8; font: 600 12px/1 ui-monospace, Menlo, monospace; letter-spacing: 0.04em;
    margin-bottom: 14px;
  }}
  .dot {{ width: 8px; height: 8px; border-radius: 50%; background: #2dd4bf; box-shadow: 0 0 10px #2dd4bf; }}
  .dot.warn {{ background: #fbbf24; box-shadow: 0 0 10px #fbbf24; }}
  h1 {{ margin: 0 0 6px; font-size: 23px; letter-spacing: -0.02em; }}
  .tagline {{ margin: 0 0 20px; color: #94a3b8; font-size: 14px; }}
  .now {{
    padding: 12px 14px; border-radius: 12px; margin-bottom: 18px;
    background: rgba(15, 23, 42, 0.72); border: 1px solid rgba(148, 163, 184, 0.16);
  }}
  .now-label {{ font: 600 11px/1 ui-monospace, Menlo, monospace; color: #64748b; text-transform: uppercase; letter-spacing: 0.08em; }}
  .now-title {{ margin-top: 5px; font-size: 16px; font-weight: 600; color: #f8fafc; }}
  .now-sub {{ margin-top: 2px; font-size: 12px; color: #94a3b8; }}
  .controls {{ display: flex; gap: 10px; align-items: center; margin-bottom: 10px; }}
  .play-btn {{
    flex: 0 0 auto; min-width: 112px; padding: 10px 16px; border-radius: 10px; border: 1px solid rgba(94, 234, 212, 0.4);
    background: rgba(45, 212, 191, 0.16); color: #f0fdfa; font: 600 14px/1 ui-sans-serif, system-ui, sans-serif;
    cursor: pointer;
  }}
  .play-btn:hover {{ background: rgba(45, 212, 191, 0.26); }}
  audio {{ width: 100%; height: 44px; border-radius: 10px; }}
  .links {{
    margin-top: 18px; padding-top: 14px; border-top: 1px solid rgba(148, 163, 184, 0.14);
    display: flex; flex-wrap: wrap; gap: 12px 16px; font-size: 13px; color: #94a3b8;
  }}
  a {{ color: #5eead4; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
<main>
  <div class="badge"><span class="dot" id="status-dot"></span><span id="status-pill">ON AIR · LIVE</span></div>
  <h1>{name}</h1>
  <p class="tagline">{tagline}</p>
  <div class="now">
    <div class="now-label">Now Playing</div>
    <div class="now-title" id="now-title">Tuning in…</div>
    <div class="now-sub" id="now-sub">Live stream</div>
  </div>
  <div class="controls">
    <button type="button" id="toggle-btn" class="play-btn">Listen Live</button>
    <audio id="player" controls preload="none"></audio>
  </div>
  <div class="links">
    <a href="{stream_path}">Direct MP3 Stream</a>
  </div>
</main>
<script>
const STREAM_PATH = {stream_path_js};
const NOW_PATH = {now_path_js};
const player = document.getElementById("player");
const toggleBtn = document.getElementById("toggle-btn");
const pill = document.getElementById("status-pill");
const dot = document.getElementById("status-dot");

const USE_MSE = typeof MediaSource !== "undefined" && MediaSource.isTypeSupported("audio/mpeg");
let wantPlay = false;
let stationLive = true;
let sessionSeq = 0;
let seamlessResumes = 0;

let ms = null;
let msUrl = null;
let sb = null;
let pendingChunks = [];
let fetchAbort = null;
let streamId = "";
let streamOffset = -1;
let pausedAt = 0;
let switching = false;

function setStatus(text, warn) {{
  pill.textContent = text;
  dot.classList.toggle("warn", Boolean(warn));
}}

function setMediaState(state) {{
  if (!("mediaSession" in navigator)) return;
  try {{ navigator.mediaSession.playbackState = state; }} catch (e) {{}}
}}

function updateButton() {{
  toggleBtn.textContent = wantPlay ? "Pause" : "Listen Live";
}}

function stopMse() {{
  sessionSeq += 1;
  if (fetchAbort) {{ try {{ fetchAbort.abort(); }} catch (e) {{}} fetchAbort = null; }}
  pendingChunks = [];
  streamId = "";
  streamOffset = -1;
  sb = null;
  if (ms && ms.readyState === "open") {{
    try {{ ms.endOfStream(); }} catch (e) {{}}
  }}
  ms = null;
  if (msUrl) {{
    URL.revokeObjectURL(msUrl);
    msUrl = null;
  }}
}}

function flushMseQueue() {{
  if (!sb || sb.updating || !ms || ms.readyState !== "open") return;
  try {{
    if (player.currentTime > 30 && sb.buffered.length > 0) {{
      const trimEnd = Math.max(0, player.currentTime - 20);
      if (trimEnd > sb.buffered.start(0) + 5) {{
        sb.remove(sb.buffered.start(0), trimEnd);
        return;
      }}
    }}
  }} catch (e) {{}}
  if (pendingChunks.length === 0) return;
  let total = 0;
  for (const c of pendingChunks) total += c.byteLength;
  const merged = new Uint8Array(total);
  let pos = 0;
  for (const c of pendingChunks) {{
    merged.set(c, pos);
    pos += c.byteLength;
  }}
  pendingChunks = [];
  try {{
    sb.appendBuffer(merged);
  }} catch (e) {{
    if (wantPlay) setTimeout(() => startLive(), 200);
  }}
}}

async function pumpMse(mySeq) {{
  let retryDelay = 150;
  while (wantPlay && mySeq === sessionSeq) {{
    const ctrl = new AbortController();
    fetchAbort = ctrl;
    const params = new URLSearchParams();
    if (streamId && streamOffset >= 0) {{
      params.set("sid", streamId);
      params.set("after", String(streamOffset));
    }}
    params.set("t", String(Date.now()));
    const url = STREAM_PATH + "?" + params.toString();
    try {{
      const resp = await fetch(url, {{ cache: "no-store", signal: ctrl.signal }});
      if (!resp.ok || !resp.body) {{
        throw new Error("HTTP " + resp.status);
      }}
      const hdrSid = resp.headers.get("X-Stream-Id") || "";
      const hdrOff = parseInt(resp.headers.get("X-Stream-Offset") || "-1", 10);
      if (streamId && hdrSid === streamId && streamOffset >= 0 && hdrOff === streamOffset) {{
        seamlessResumes += 1;
      }}
      if (hdrSid) streamId = hdrSid;
      if (!Number.isNaN(hdrOff) && hdrOff >= 0) streamOffset = hdrOff;
      retryDelay = 150;
      if (stationLive) setStatus("ON AIR · LIVE", false);

      const reader = resp.body.getReader();
      while (wantPlay && mySeq === sessionSeq) {{
        const {{ value, done }} = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        if (streamOffset >= 0) streamOffset += value.byteLength;
        if (pendingChunks.length < 128) {{
          pendingChunks.push(value);
          flushMseQueue();
        }}
      }}
    }} catch (e) {{
      if (!wantPlay || mySeq !== sessionSeq) return;
    }}
    if (!wantPlay || mySeq !== sessionSeq) return;
    await new Promise(r => setTimeout(r, retryDelay));
    retryDelay = Math.min(Math.round(retryDelay * 1.5), 3000);
  }}
}}

function startMse() {{
  stopMse();
  const mySeq = sessionSeq;
  switching = true;
  ms = new MediaSource();
  msUrl = URL.createObjectURL(ms);
  player.src = msUrl;
  ms.addEventListener("sourceopen", () => {{
    if (mySeq !== sessionSeq || !ms) return;
    try {{
      sb = ms.addSourceBuffer("audio/mpeg");
      sb.mode = "sequence";
      sb.addEventListener("updateend", flushMseQueue);
      pumpMse(mySeq);
    }} catch (e) {{
      startFallback();
    }}
  }}, {{ once: true }});
  player.play().then(() => {{
    switching = false;
    setMediaState("playing");
    if (stationLive) setStatus("ON AIR · LIVE", false);
  }}).catch(() => {{
    switching = false;
  }});
}}

function startFallback() {{
  stopMse();
  switching = true;
  player.src = STREAM_PATH + "?t=" + Date.now();
  player.play().then(() => {{
    switching = false;
    setMediaState("playing");
    if (stationLive) setStatus("ON AIR · LIVE", false);
  }}).catch(() => {{
    switching = false;
  }});
}}

function startLive() {{
  wantPlay = true;
  pausedAt = 0;
  updateButton();
  if (USE_MSE) startMse();
  else startFallback();
}}

function pauseLive() {{
  wantPlay = false;
  pausedAt = Date.now();
  updateButton();
  sessionSeq += 1;
  if (fetchAbort) {{ try {{ fetchAbort.abort(); }} catch (e) {{}} fetchAbort = null; }}
  if (!player.paused) player.pause();
  setMediaState("paused");
}}

toggleBtn.addEventListener("click", () => {{
  if (wantPlay) pauseLive();
  else startLive();
}});

if ("mediaSession" in navigator) {{
  try {{
    navigator.mediaSession.setActionHandler("pause", () => pauseLive());
    navigator.mediaSession.setActionHandler("play", () => startLive());
  }} catch (e) {{}}
}}

player.addEventListener("play", () => {{
  if (switching) return;
  if (!wantPlay || !ms || (pausedAt && Date.now() - pausedAt > 1000)) {{
    setTimeout(() => startLive(), 0);
  }}
}});

player.addEventListener("pause", () => {{
  if (switching) return;
  if (wantPlay && !player.ended && !player.error) {{
    pauseLive();
  }}
}});

player.addEventListener("playing", () => {{
  switching = false;
  setMediaState("playing");
  if (stationLive) setStatus("ON AIR · LIVE", false);
}});

player.addEventListener("error", () => {{
  if (wantPlay && !switching) setTimeout(() => {{ if (wantPlay) startLive(); }}, 800);
}});

if (!USE_MSE) {{
  player.src = STREAM_PATH;
  player.addEventListener("ended", () => {{
    if (wantPlay && !switching) setTimeout(() => {{ if (wantPlay) startLive(); }}, 800);
  }});
}}

let wdLast = -1, wdStuck = 0;
setInterval(() => {{
  if (!wantPlay || switching || player.paused) {{ wdStuck = 0; return; }}
  if (player.currentTime === wdLast) {{
    if (++wdStuck >= 3) {{ wdStuck = 0; startLive(); }}
  }} else {{
    wdLast = player.currentTime;
    wdStuck = 0;
  }}
}}, 2000);

async function refreshNow() {{
  try {{
    const r = await fetch(NOW_PATH, {{ cache: "no-store" }});
    if (!r.ok) return;
    const d = await r.json();
    stationLive = Boolean(d.live);
    document.getElementById("now-title").textContent = d.title || "Live Stream";
    const parts = [];
    if (d.artist) parts.push(d.artist);
    if (typeof d.listeners === "number") parts.push(d.listeners + (d.listeners === 1 ? " listener" : " listeners"));
    document.getElementById("now-sub").textContent = parts.join(" · ");
    setStatus(stationLive ? "ON AIR · LIVE" : "STANDBY", !stationLive);
  }} catch (e) {{}}
}}
refreshNow();
setInterval(refreshNow, 4000);
</script>
</body>
</html>"""


def find_mp3_sync(buf: bytes | bytearray) -> int:
    """Return the index of the first MPEG-1 Layer-3 frame header (0xFF 0xFA/0xFB), or 0."""
    n = len(buf)
    for i in range(n - 1):
        if buf[i] == 0xFF and (buf[i + 1] & 0xFE) == 0xFA:
            return i
    return 0


class Relay:
    def __init__(
        self,
        password: str,
        name: str = "myradio",
        tagline: str = "Live local radio stream",
        data_dir: Path | None = None,
        station_port: int = 8765,
        base_path: str = "",
    ):
        self.password = password
        self.name = name
        self.tagline = tagline
        self.data_dir = data_dir
        self.station_port = station_port
        self.base_path = ("/" + base_path.strip("/")) if base_path.strip("/") else ""
        stream_path = self.base_path + MOUNT
        now_path = self.base_path + "/now.json"
        self.page = PAGE.format(
            name=html.escape(name),
            tagline=html.escape(tagline),
            stream_path=html.escape(stream_path),
            stream_path_js=json.dumps(stream_path),
            now_path_js=json.dumps(now_path),
        ).encode()
        self.listeners: dict[asyncio.StreamWriter, asyncio.Event] = {}
        self.ring = bytearray()
        self.stream_end = 0
        self.source: tuple[asyncio.StreamWriter, int] | None = None
        self.serial = 0
        self.listener_serial = 0
        self.connected_at: float | None = None
        self._now_cache = {"title": "Live Stream", "artist": name, "ts": 0.0}

    @property
    def ring_start(self) -> int:
        return self.stream_end - len(self.ring)

    def _poll_status_sync(self) -> dict | None:
        if not self.data_dir:
            return None
        token = (self.data_dir / "control.token").read_text().strip()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.station_port}/api/status",
            headers={"X-Myradio-Token": token, "X-Myradio-Client": "relay-now"},
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return json.loads(resp.read().decode())

    async def status_poller(self) -> None:
        """Refresh Now Playing off the asyncio event loop so MP3 delivery never blocks."""
        while True:
            try:
                st = await asyncio.to_thread(self._poll_status_sync)
                if st:
                    cur = st.get("current") or {}
                    self._now_cache = {
                        "title": cur.get("title") or "Live Stream",
                        "artist": cur.get("artist") or self.name,
                        "ts": time.time(),
                    }
            except Exception:
                pass
            await asyncio.sleep(3.0)

    def current_now(self) -> dict:
        return {
            "live": self.source is not None,
            "title": self._now_cache["title"],
            "artist": self._now_cache["artist"],
            "listeners": len(self.listeners),
        }

    @staticmethod
    async def read_head(reader: asyncio.StreamReader):
        data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
        if len(data) > HEADER_LIMIT:
            raise ValueError("headers too large")
        lines = data.decode("latin-1").split("\r\n")
        method, raw_path, _ = lines[0].split(" ", 2)
        path, _, qs = raw_path.partition("?")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        return method, path, urllib.parse.parse_qs(qs), headers

    @staticmethod
    async def reply(
        writer: asyncio.StreamWriter,
        status: str,
        body: bytes = b"",
        ctype: str = "text/plain; charset=utf-8",
        extra: str = "",
    ):
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
            f"Cache-Control: no-cache\r\n{extra}Connection: close\r\n\r\n".encode() + body
        )
        try:
            await writer.drain()
        finally:
            writer.close()

    async def on_source(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            method, path, _, headers = await self.read_head(reader)
        except Exception:
            writer.close()
            return
        auth = headers.get("authorization", "")
        ok = False
        if auth.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
                ok = hmac.compare_digest(pw.encode(), self.password.encode())
            except Exception:
                ok = False
        if method not in ("PUT", "SOURCE") or path != MOUNT:
            return await self.reply(writer, "404 Not Found", b"unknown mount\n")
        if not ok:
            return await self.reply(writer, "401 Unauthorized", b"bad credentials\n")
        if self.source:
            self.source[0].close()
        self.serial += 1
        me = self.serial
        self.source = (writer, me)
        self.connected_at = time.time()
        self.ring.clear()
        self.stream_end = 0
        writer.write(b"HTTP/1.0 200 OK\r\nServer: myradio-relay\r\n\r\n")
        await writer.drain()
        print(f"source {me} connected", flush=True)
        try:
            while True:
                chunk = await reader.read(16384)
                if not chunk:
                    break
                self.ring += chunk
                self.stream_end += len(chunk)
                if len(self.ring) > RING_BYTES:
                    del self.ring[: len(self.ring) - RING_BYTES]
                for lw in list(self.listeners):
                    if lw.is_closing() or lw.transport is None or lw.transport.is_closing():
                        self.drop(lw, "closed")
                    elif lw.transport.get_write_buffer_size() > MAX_BACKLOG:
                        self.drop(lw, "backlog")
                    else:
                        try:
                            lw.write(chunk)
                        except Exception:
                            self.drop(lw, "write-error")
        except Exception:
            pass
        finally:
            if self.source and self.source[1] == me:
                self.source = None
                self.connected_at = None
            writer.close()
            print(f"source {me} gone", flush=True)

    def drop(self, w: asyncio.StreamWriter, reason: str = ""):
        ev = self.listeners.pop(w, None)
        if ev is not None:
            ev.set()
        if not w.is_closing():
            w.close()
        if reason:
            print(f"listener dropped ({reason}), active={len(self.listeners)}", flush=True)

    def close_all(self) -> None:
        for lw in list(self.listeners):
            self.drop(lw, "shutdown")
        if self.source:
            self.source[0].close()
            self.source = None

    def _initial_slice(self, query: dict[str, list[str]]) -> tuple[bytes, int, bool]:
        """Return (initial_bytes, start_offset, was_exact_resume)."""
        sid = (query.get("sid") or [""])[0]
        after_s = (query.get("after") or [""])[0]
        if sid == str(self.serial) and after_s.isdigit():
            after = int(after_s)
            if self.ring_start <= after <= self.stream_end:
                rel = after - self.ring_start
                return bytes(self.ring[rel:]), after, True
        burst_start_rel = max(0, len(self.ring) - BURST)
        tail = self.ring[burst_start_rel:]
        sync = find_mp3_sync(tail)
        data = bytes(tail[sync:]) if sync < len(tail) else b""
        start_offset = self.ring_start + burst_start_rel + sync
        return data, start_offset, False

    async def on_listener(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            method, path, query, _ = await self.read_head(reader)
        except Exception:
            writer.close()
            return
        if method not in ("GET", "HEAD"):
            return await self.reply(writer, "405 Method Not Allowed", b"listen only\n")
        bp = self.base_path
        if bp and path == bp:
            return await self.reply(writer, "302 Found", b"", extra=f"Location: {bp}/\r\n")
        page_paths = {"/", "/index.html"} | ({f"{bp}/", f"{bp}/index.html"} if bp else set())
        now_paths = {"/now.json"} | ({f"{bp}/now.json"} if bp else set())
        stream_paths = {MOUNT} | ({f"{bp}{MOUNT}"} if bp else set())
        if path in page_paths:
            return await self.reply(writer, "200 OK", self.page if method == "GET" else b"", "text/html; charset=utf-8")
        if path in now_paths:
            body = json.dumps(self.current_now()).encode()
            return await self.reply(writer, "200 OK", body if method == "GET" else b"", "application/json; charset=utf-8")
        if path not in stream_paths:
            return await self.reply(writer, "404 Not Found", b"not found\n")
        if not self.source:
            return await self.reply(writer, "503 Service Unavailable", b"the station is off air right now\n")
        if len(self.listeners) >= MAX_LISTENERS:
            return await self.reply(writer, "503 Service Unavailable", b"too many listeners right now\n")

        initial, start_offset, resumed = self._initial_slice(query)
        writer.write(
            f"HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\nCache-Control: no-cache, no-store\r\n"
            f"Pragma: no-cache\r\nAccess-Control-Allow-Origin: *\r\n"
            f"Access-Control-Expose-Headers: X-Stream-Id, X-Stream-Offset\r\n"
            f"X-Stream-Id: {self.serial}\r\nX-Stream-Offset: {start_offset}\r\n"
            f"icy-name: {self.name}\r\nicy-br: 128\r\nConnection: close\r\n\r\n".encode()
        )
        if method == "HEAD":
            await writer.drain()
            writer.close()
            return

        if initial:
            writer.write(initial)
        done = asyncio.Event()
        self.listener_serial += 1
        lid = self.listener_serial
        self.listeners[writer] = done
        tag = "resumed" if resumed else "connected"
        print(f"listener {lid} {tag} (off={start_offset}, burst={len(initial)}), active={len(self.listeners)}", flush=True)
        try:
            while not done.is_set() and not writer.is_closing():
                try:
                    await asyncio.wait_for(done.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                if writer.transport is None or writer.transport.is_closing():
                    break
        except Exception:
            pass
        finally:
            self.drop(writer, f"end-{lid}")


async def main():
    ap = argparse.ArgumentParser(description="Read-only Icecast-style relay for myradio")
    ap.add_argument("--password-file", required=True)
    ap.add_argument("--source-port", type=int, default=8001)
    ap.add_argument("--listen-port", type=int, default=8000)
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--station-port", type=int, default=8765)
    ap.add_argument("--base-path", default="", help="Optional reverse-proxy subpath, e.g. /radio")
    ap.add_argument("--name", default="myradio")
    ap.add_argument("--tagline", default="Live local radio stream")
    a = ap.parse_args()
    password = Path(a.password_file).read_text().strip()
    if len(password) < 16:
        raise SystemExit("source password must be at least 16 characters")
    data_dir = Path(a.data_dir) if a.data_dir else None
    relay = Relay(password, a.name, a.tagline, data_dir, a.station_port, a.base_path)
    src = await asyncio.start_server(relay.on_source, "127.0.0.1", a.source_port)
    lis = await asyncio.start_server(relay.on_listener, "127.0.0.1", a.listen_port)
    print(f"relay: source 127.0.0.1:{a.source_port}  listen 127.0.0.1:{a.listen_port}{MOUNT}", flush=True)
    poller = asyncio.create_task(relay.status_poller()) if data_dir else None
    try:
        async with src, lis:
            await asyncio.gather(src.serve_forever(), lis.serve_forever())
    finally:
        relay.close_all()
        if poller is not None:
            poller.cancel()


if __name__ == "__main__":
    asyncio.run(main())

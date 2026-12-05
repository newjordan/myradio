"""Regression tests for playout GIL resilience, installer NAR windowing, hosts wheel data, and relay."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import math
import struct
import threading
import time
import tomllib
import unittest
from pathlib import Path

from myradio import installer
from myradio.audio import Pcm, normalize_with_report, to_station_format, validate_generated

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_relay_module():
    spec = importlib.util.spec_from_file_location("myradio_relay", REPO_ROOT / "tools" / "relay.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _sine_pcm(seconds: float, rate: int = 48000, channels: int = 2) -> Pcm:
    n = int(rate * seconds)
    samples = []
    for i in range(n):
        v = int(12000 * math.sin(2.0 * math.pi * 440.0 * i / rate))
        for _ in range(channels):
            samples.append(v)
    return Pcm(struct.pack("<" + "h" * len(samples), *samples), rate, channels)


class PlayoutGilResilienceTests(unittest.TestCase):
    def test_audio_finishing_does_not_starve_playout_clock(self):
        """A concurrent 100 ms playout timer must never slip past 450 ms while finishing a 20 s 48 kHz track."""
        pcm = _sine_pcm(20.0, rate=48000, channels=2)
        stop = threading.Event()
        gaps = []

        def playout_clock():
            last = time.monotonic()
            while not stop.is_set():
                time.sleep(0.05)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        clock = threading.Thread(target=playout_clock, daemon=True)
        clock.start()
        try:
            validate_generated(pcm, "song", 1.0, 60.0)
            converted = to_station_format(pcm)
            normalized, report = normalize_with_report(converted)
            self.assertEqual(normalized.rate, 44100)
            self.assertTrue(math.isfinite(report.input_lufs))
        finally:
            stop.set()
            clock.join(timeout=2.0)

        self.assertTrue(gaps)
        self.assertLess(max(gaps), 0.45, f"playout clock stalled for {max(gaps):.3f}s during audio finishing")


class InstallerNarWindowingTests(unittest.TestCase):
    def test_worker_config_passes_nar_window_session_options(self):
        binary = Path("/tmp/audiocpp_cli")
        model_dir = Path("/tmp/yue2")
        for kind in ("linux-cuda", "spark", "mac-metal"):
            cfg = installer.worker_config(installer.Machine(kind, "test"), binary, model_dir, {}, "Test FM")
            cmd = cfg["workers"][0]["command"]
            self.assertIn("yue2.nar_window_frames=1024", cmd, kind)
            self.assertIn("yue2.nar_overlap_frames=128", cmd, kind)
            self.assertIn("yue2.nar_prefix_cache=true", cmd, kind)


class PackageDataCompletenessTests(unittest.TestCase):
    def test_hosts_data_included_in_pyproject_package_data(self):
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text("utf-8"))
        pkg_data = data["tool"]["setuptools"]["package-data"]
        self.assertIn("myradio.hosts", pkg_data)
        self.assertIn("data/*.json", pkg_data["myradio.hosts"])
        hosts_data = REPO_ROOT / "myradio" / "hosts" / "data"
        self.assertTrue((hosts_data / "personas.json").is_file())
        self.assertGreaterEqual(len(list(hosts_data.glob("voice-*.json"))), 8)


class RelayTests(unittest.TestCase):
    def test_find_mp3_sync_aligns_to_frame_header(self):
        mod = _load_relay_module()
        junk = b"\x12\x34\x56\x78\x00\xff\x00"
        frame = b"\xff\xfb\x90\x64" + b"\xaa" * 100
        idx = mod.find_mp3_sync(junk + frame)
        self.assertEqual(idx, len(junk))
        self.assertEqual((junk + frame)[idx:idx + 2], b"\xff\xfb")

    def test_relay_source_auth_and_aligned_listener_delivery(self):
        mod = _load_relay_module()

        async def scenario():
            password = "test-source-password-123456"
            relay = mod.Relay(password, name="Test Station", tagline="Smooth test", base_path="/radio")
            src_srv = await asyncio.start_server(relay.on_source, "127.0.0.1", 0)
            lis_srv = await asyncio.start_server(relay.on_listener, "127.0.0.1", 0)
            src_port = src_srv.sockets[0].getsockname()[1]
            lis_port = lis_srv.sockets[0].getsockname()[1]
            try:
                # 1. Listen port rejects non-GET/HEAD
                r, w = await asyncio.open_connection("127.0.0.1", lis_port)
                w.write(b"POST /live.mp3 HTTP/1.1\r\nHost: localhost\r\n\r\n")
                await w.drain()
                resp = await r.read(1024)
                w.close()
                self.assertIn(b"405 Method Not Allowed", resp)

                # 2. Source rejects bad password
                r, w = await asyncio.open_connection("127.0.0.1", src_port)
                bad = base64.b64encode(b"source:wrong").decode()
                w.write(f"PUT /live.mp3 HTTP/1.0\r\nAuthorization: Basic {bad}\r\n\r\n".encode())
                await w.drain()
                resp = await r.read(1024)
                w.close()
                self.assertIn(b"401 Unauthorized", resp)

                # 3. Authenticated source connects and pushes MP3 with leading junk bytes
                sr, sw = await asyncio.open_connection("127.0.0.1", src_port)
                good = base64.b64encode(f"source:{password}".encode()).decode()
                sw.write(f"PUT /live.mp3 HTTP/1.0\r\nAuthorization: Basic {good}\r\n\r\n".encode())
                await sw.drain()
                head = await sr.readuntil(b"\r\n\r\n")
                self.assertIn(b"200 OK", head)
                payload = b"\x00\x11\x22\xff\xfb\x90\x64" + b"\x55" * 200
                sw.write(payload)
                await sw.drain()
                await asyncio.sleep(0.05)

                # 4. /radio/now.json reports live=true
                nr, nw = await asyncio.open_connection("127.0.0.1", lis_port)
                nw.write(b"GET /radio/now.json HTTP/1.1\r\nHost: localhost\r\n\r\n")
                await nw.drain()
                raw_now = await nr.read()
                nw.close()
                body_now = json.loads(raw_now.split(b"\r\n\r\n", 1)[1].decode())
                self.assertTrue(body_now["live"])

                # 5. Listener receives frame-aligned MP3 even after request-side half-close
                lr, lw = await asyncio.open_connection("127.0.0.1", lis_port)
                lw.write(b"GET /radio/live.mp3 HTTP/1.1\r\nHost: localhost\r\n\r\n")
                await lw.drain()
                lw.write_eof()  # simulate HTTP/2 reverse proxy half-closing request body
                lhead = await lr.readuntil(b"\r\n\r\n")
                self.assertIn(b"200 OK", lhead)
                self.assertIn(b"audio/mpeg", lhead)
                first = await asyncio.wait_for(lr.read(16), timeout=2.0)
                self.assertEqual(first[:2], b"\xff\xfb")

                # Subsequent source chunk still arrives after request half-close
                more = b"\xff\xfb\x90\x64" + b"\x77" * 64
                sw.write(more)
                await sw.drain()
                received = bytearray(first)
                deadline = time.monotonic() + 2.0
                while b"\x77" * 32 not in received and time.monotonic() < deadline:
                    chunk = await asyncio.wait_for(lr.read(512), timeout=2.0)
                    if not chunk:
                        break
                    received += chunk
                self.assertIn(b"\x77" * 32, received)
                self.assertIn(b"X-Stream-Id: 1", lhead)
                self.assertIn(b"X-Stream-Offset: 3", lhead)

                # 6. Exact-byte resume after simulated ERR_NETWORK_CHANGED drops connection
                resume_at = 3 + len(received)
                lw.close()
                await lw.wait_closed()
                missed = b"\xff\xfb\x90\x64" + b"\x88" * 40
                sw.write(missed)
                await sw.drain()
                await asyncio.sleep(0.05)

                rr, rw = await asyncio.open_connection("127.0.0.1", lis_port)
                rw.write(f"GET /radio/live.mp3?sid=1&after={resume_at} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
                await rw.drain()
                rhead = await rr.readuntil(b"\r\n\r\n")
                self.assertIn(f"X-Stream-Offset: {resume_at}".encode(), rhead)
                resumed_bytes = await asyncio.wait_for(rr.readexactly(len(missed)), timeout=2.0)
                self.assertEqual(resumed_bytes, missed)
                rw.close()
                await rw.wait_closed()

                sw.close()
                await sw.wait_closed()
            finally:
                relay.close_all()
                src_srv.close()
                lis_srv.close()
                await src_srv.wait_closed()
                await lis_srv.wait_closed()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()

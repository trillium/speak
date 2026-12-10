"""HTTP surface: /turn long-poll for agents, /state /spoken /reply for the PWA."""

import ipaddress
import math
import json
import os
import select
import socket
import struct
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .desk import Dropped

PWA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pwa")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript"),
}


def icon_png(size=180):
    """Solid-colour disc on a dark square: iOS needs a PNG home-screen icon."""
    rows = []
    c = size / 2
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            inside = (x - c) ** 2 + (y - c) ** 2 < (size * 0.36) ** 2
            row += bytes((0x3b, 0x82, 0xf6) if inside else (0x11, 0x14, 0x1a))
        rows.append(bytes(row))

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows)))
            + chunk(b"IEND", b""))


def make_handler(desk, gate, cfg, log, self_dns=""):
    max_body = cfg["max_body_bytes"]
    default_timeout = cfg["turn_timeout_s"]
    icon = icon_png()

    def host_ok(h):
        name = h.rsplit(":", 1)[0] if not h.startswith("[") else h[1:h.index("]")]
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            pass
        return name == "localhost" or (bool(self_dns) and name == self_dns) or name.endswith(".ts.net")

    class H(BaseHTTPRequestHandler):
        server_version = "voice-desk"

        def log_message(self, fmt, *args):  # request lines carry no reply text
            log("http %s", fmt % args)

        def _send(self, code, obj=None, raw=None, ctype="application/json"):
            body = raw if raw is not None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _gate(self):
            if not gate.allows(self.client_address[0]):
                self._send(403, {"error": "forbidden"})
                return False
            # A rebinding page would reach us under its own hostname.
            host = self.headers.get("Host", "")
            if not host_ok(host):
                self._send(403, {"error": "bad host"})
                return False
            # Browsers send Origin on POSTs and CORS requests, so this stops
            # cross-site writes; hooks and curl send none. Plain cross-site
            # GETs carry no Origin, but their responses are unreadable to the
            # page. The PWA is same-origin, so Origin == Host.
            origin = self.headers.get("Origin")
            if origin is not None and urlparse(origin).netloc != host:
                self._send(403, {"error": "bad origin"})
                return False
            return True

        def _json(self):
            # Exact media type: text/plain with an application/json parameter
            # is a preflight-free cross-site request.
            media = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if media != "application/json":
                self._send(415, {"error": "content-type must be application/json"})
                return None
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if n < 0 or n > max_body:
                self._send(413, {"error": "body too large"})
                return None
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                self._send(400, {"error": "bad json"})
                return None
            if not isinstance(data, dict):
                self._send(400, {"error": "object expected"})
                return None
            return data

        def _hung_up(self):
            try:
                r, _, _ = select.select([self.connection], [], [], 0)
                return bool(r) and self.connection.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True

        def do_GET(self):
            if not self._gate():
                return
            u = urlparse(self.path)
            if u.path == "/state":
                q = parse_qs(u.query)
                try:
                    since = int(q["since"][0]) if "since" in q else None
                    wait = min(float(q.get("wait", ["0"])[0]), 30.0)
                except ValueError:
                    return self._send(400, {"error": "bad query"})
                return self._send(200, desk.state(since, wait))
            if u.path == "/icon.png":
                return self._send(200, raw=icon, ctype="image/png")
            if u.path in STATIC:
                name, ctype = STATIC[u.path]
                with open(os.path.join(PWA_DIR, name), "rb") as f:
                    return self._send(200, raw=f.read(), ctype=ctype)
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._gate():
                return
            path = urlparse(self.path).path
            data = self._json()
            if data is None:
                return
            if path == "/turn":
                return self._turn(data)
            if path == "/cancel":
                return self._send(200, {"cancelled": desk.cancel(data.get("session"))})
            if path == "/spoken":
                return self._send(200, {"ok": desk.spoken(str(data.get("turn", "")))})
            if path == "/reply":
                text = str(data.get("text", "")).strip()
                if not text:
                    return self._send(400, {"error": "text required"})
                tid = data.get("turn")
                return self._send(200, {"delivered": desk.reply(text, tid and str(tid))})
            self._send(404, {"error": "not found"})

        def _turn(self, data):
            text = str(data.get("text", "")).strip()
            if not text:
                return self._send(400, {"error": "text required"})
            try:
                timeout = min(float(data.get("timeout", default_timeout)), default_timeout)
                if not math.isfinite(timeout):
                    raise ValueError
            except (TypeError, ValueError):
                return self._send(400, {"error": "bad timeout"})
            try:
                t = desk.begin(str(data.get("session", "unknown")),
                               str(data.get("speaker", data.get("agent", "agent"))),
                               text, timeout, gone=self._hung_up)
            except Dropped as d:
                return self._send(200, {"status": d.reason})
            outcome, reply = desk.wait(t, gone=self._hung_up)
            if outcome == "replied":
                return self._send(200, {"status": "replied", "text": reply})
            self._send(200, {"status": outcome})

    return H


def serve(desk, gate, cfg, log, addrs, self_dns=""):
    """Start one server per address; return them (caller shuts them down)."""
    handler = make_handler(desk, gate, cfg, log, self_dns)
    servers = []
    for a in addrs:
        cls = ThreadingHTTPServer
        cls.daemon_threads = True
        s = cls((a, cfg["port"]), handler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        servers.append(s)
    return servers

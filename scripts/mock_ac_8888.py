#!/usr/bin/env python3
"""Mock Samsung port-8888 air conditioner — to test the probe end-to-end WITHOUT
the real unit, across two machines on the same LAN.

It mimics what the real AC does:
  * listens on :8888 over TLS (mutual-TLS with ac14k_m.pem, like the real unit);
  * on POST /devicetoken/request → replies 200 OK, then calls BACK to the
    requester on :8889 (TLS) and POSTs {"DeviceToken": "<token>"} — the reverse
    callback that is failing against the real AC;
  * on GET /devices[/0] → returns a mock JSON state if the DeviceToken header
    matches the issued token, else 401 like the real unit.

Purpose: run this on machine B, run scripts/probe_8888.py on machine A pointing
at B, and press ENTER through the prompts (no power-cycle needed). If the probe
receives the token and reads state, the whole path — including inbound :8889 on
machine A — works; so any failure against the REAL AC is the AC's side (its own
firewall/registration/timing), not machine A's network.

Standard library only (Python 3.9+).

Usage (on machine B, the "AC"):
    python3 mock_ac_8888.py [--cert PATH] [--callback-delay SEC]
"""
from __future__ import annotations

import argparse
import http.server
import json
import socket
import ssl
import threading
import time
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)

PORT = 8888
CALLBACK_PORT = 8889
TOKEN = "MOCK-TOKEN-0001"
CALLBACK_DELAY = 8.0  # seconds; simulate the delay while the unit is powered on
                      # before it calls back (real AC only calls back once ON)

# A stand-in state payload. Shape is a guess (the real /devices needs a valid
# token, which is what we're trying to obtain); it only needs to be valid JSON so
# the probe records a 200 + JSON. Do NOT treat this as the real schema.
MOCK_STATE = {
    "Devices": [
        {
            "id": "0",
            "Operation": {"power": "On"},
            "Mode": {"modes": ["Cool"]},
            "Temperatures": [{"id": "0", "desired": 24, "current": 26, "unit": "Celsius"}],
            "Wind": {"maxSpeedLevel": 4, "speedLevel": 2, "direction": "Fixed"},
            "note": "MOCK payload from mock_ac_8888.py — not a real device schema",
        }
    ]
}


def default_cert() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (
        here.parent / "src" / "samsung_dplug" / "ac14k_m.pem",
        here / "ac14k_m.pem",
    ):
        if cand.exists():
            return cand
    return here / "ac14k_m.pem"


def client_ctx(cert_path: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    except ValueError:
        pass
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        ctx.set_ciphers("DEFAULT")
    ctx.load_cert_chain(str(cert_path))
    return ctx


def server_ctx(cert_path: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    except ValueError:
        pass
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        ctx.set_ciphers("DEFAULT")
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(str(cert_path))
    return ctx


def send_callback(peer_ip: str, cert_path: Path, delay: float) -> None:
    print(f"  [mock-ac] simulating power-on: will call back in {delay:.0f}s ...")
    time.sleep(delay)
    body = json.dumps({"DeviceToken": TOKEN}).encode()
    req = (
        f"POST /devicetoken/response HTTP/1.1\r\n"
        f"Host: {peer_ip}:{CALLBACK_PORT}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode() + body
    print(f"  [mock-ac] calling back → {peer_ip}:{CALLBACK_PORT} (TLS) with token {TOKEN}")
    try:
        raw = socket.create_connection((peer_ip, CALLBACK_PORT), timeout=10)
        tls = client_ctx(cert_path).wrap_socket(raw, server_hostname=None)
        tls.sendall(req)
        tls.settimeout(5.0)
        try:
            ack = tls.recv(256)
            print(f"  [mock-ac] callback delivered, ack: {ack[:40]!r}")
        except (socket.timeout, ssl.SSLError):
            print("  [mock-ac] callback sent (no ack read)")
        tls.close()
    except Exception as e:  # noqa: BLE001
        print(f"  [mock-ac] callback FAILED: {type(e).__name__}: {e}")


def make_handler(cert_path: Path, delay: float):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quieter, prefixed
            print("  [mock-ac] " + (fmt % args))

        def _json(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if self.path.startswith("/devicetoken/request"):
                peer = self.client_address[0]
                print(f"  [mock-ac] POST /devicetoken/request from {peer} "
                      f"(DeviceToken hdr: {self.headers.get('DeviceToken')})")
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                threading.Thread(target=send_callback, args=(peer, cert_path, delay),
                                 daemon=True).start()
            else:
                self._json(404, {"errorCode": "1", "errorDescription": "unknown path"})

        def do_GET(self):
            tok = self.headers.get("DeviceToken")
            if self.path.startswith("/devices"):
                if tok == TOKEN:
                    print(f"  [mock-ac] GET {self.path} with valid token → 200")
                    self._json(200, MOCK_STATE)
                else:
                    print(f"  [mock-ac] GET {self.path} with token {tok!r} → 401")
                    self._json(401, {"errorCode": "0", "errorDescription": "Token is not valid"})
            else:
                self._json(404, {"errorCode": "1", "errorDescription": "unknown path"})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="Mock Samsung port-8888 AC")
    ap.add_argument("--cert", type=Path, default=None)
    ap.add_argument("--callback-delay", type=float, default=CALLBACK_DELAY)
    args = ap.parse_args()

    cert = args.cert or default_cert()
    if not Path(cert).exists():
        print(f"ERROR: certificate not found at {cert}. Pass --cert PATH.")
        return 2

    try:
        my_ip = socket.gethostbyname(socket.gethostname())
    except OSError:
        my_ip = "0.0.0.0"

    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), make_handler(Path(cert), args.callback_delay))
    httpd.socket = server_ctx(Path(cert)).wrap_socket(httpd.socket, server_side=True)
    print(f"[mock-ac] listening on 0.0.0.0:{PORT} (TLS)   this host ≈ {my_ip}")
    print(f"[mock-ac] on the OTHER Mac run:  python3 scripts/probe_8888.py {my_ip}")
    print("[mock-ac] Ctrl-C to stop.\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[mock-ac] bye")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

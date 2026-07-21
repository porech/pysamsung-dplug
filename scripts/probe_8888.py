#!/usr/bin/env python3
"""Diagnostic probe for the Samsung AC *port-8888* ("NewGen"/WebRemote) family.

Run this on a machine on the SAME LAN as the air conditioner. It captures the
raw wire behaviour we still need to confirm before writing the client:

  A. TLS handshake  — which protocol/cipher the unit negotiates on :8888.
  B. Token pairing  — the /devicetoken/request call + the device's reverse
                      callback to us on :8889 (the physical power-on proof).
  C. State read     — GET the device state and dump it raw, so we can see
                      whether the body is JSON or XML and which fields it
                      carries.

Nothing here changes the unit's settings; it only reads state and performs the
one-time token handshake. Everything captured is written to ./capture_8888/ —
zip that folder and send it back.

Standard library only (Python 3.9+). No third-party packages.

Usage:
    python3 probe_8888.py <AC_IP> [--cert PATH] [--token TOKEN]
                          [--listen-ip IP] [--plain-callback] [--timeout SEC]

  <AC_IP>          the air conditioner's IP on your LAN (e.g. 192.168.1.50)
  --cert PATH      path to ac14k_m.pem (default: the copy bundled in this repo)
  --token TOKEN    skip pairing (phase B) and reuse a DeviceToken you already have
  --listen-ip IP   the IP the AC should call back to (default: auto-detected)
  --plain-callback listen for the token callback over plain HTTP (default: TLS)
  --timeout SEC    seconds to wait for the callback after power-on (default: 90)
"""
from __future__ import annotations

import argparse
import http.client
import json
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

PORT = 8888
CALLBACK_PORT = 8889
CAPTURE_DIR = Path("capture_8888")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    print(msg, flush=True)


def default_cert() -> Path:
    """The ac14k_m.pem bundled next to the library sources."""
    here = Path(__file__).resolve().parent
    for cand in (
        here.parent / "src" / "samsung_dplug" / "ac14k_m.pem",
        here / "ac14k_m.pem",
    ):
        if cand.exists():
            return cand
    return here / "ac14k_m.pem"  # reported as missing later if absent


def build_client_ctx(cert_path: Path) -> ssl.SSLContext:
    """Permissive client context: legacy TLS, weak ciphers, mutual-TLS cert,
    no server verification — the widest net so we learn what the unit accepts."""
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


def build_server_ctx(cert_path: Path) -> ssl.SSLContext:
    """Server context for the :8889 callback listener — present the same cert."""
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


def detect_local_ip(ac_ip: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ac_ip, PORT))
        return s.getsockname()[0]
    finally:
        s.close()


def save(name: str, data: bytes | str) -> None:
    CAPTURE_DIR.mkdir(exist_ok=True)
    mode = "wb" if isinstance(data, bytes) else "w"
    with open(CAPTURE_DIR / name, mode) as f:
        f.write(data)
    log(f"    saved → {CAPTURE_DIR / name}")


def sniff_format(body: bytes) -> str:
    s = body.lstrip()[:1]
    if s in (b"{", b"["):
        return "JSON"
    if s == b"<":
        return "XML"
    return "unknown"


# --------------------------------------------------------------------------- #
# phase A — raw TLS handshake
# --------------------------------------------------------------------------- #
def phase_a(ac_ip: str, ctx: ssl.SSLContext) -> None:
    log("\n=== Phase A — TLS handshake on :%d ===" % PORT)
    raw = socket.create_connection((ac_ip, PORT), timeout=10)
    try:
        tls = ctx.wrap_socket(raw, server_hostname=None)
    except ssl.SSLError as e:
        log(f"    TLS handshake FAILED: {e}")
        log("    (note the exact error — it tells us the required cipher/proto)")
        raw.close()
        return
    info = {
        "tls_version": tls.version(),
        "cipher": tls.cipher(),
    }
    log(f"    negotiated: {info['tls_version']}  cipher={info['cipher']}")
    # Some firmwares emit a greeting; grab anything sent unprompted.
    tls.settimeout(2.0)
    try:
        greeting = tls.recv(512)
        if greeting:
            log(f"    unsolicited greeting: {greeting!r}")
            info["greeting"] = greeting.decode("latin1")
    except (socket.timeout, ssl.SSLError):
        log("    (no unsolicited greeting — expected for a REST endpoint)")
    tls.close()
    save("phaseA_tls.json", json.dumps(info, indent=2))


# --------------------------------------------------------------------------- #
# HTTP request helper
# --------------------------------------------------------------------------- #
def http_get(ac_ip: str, ctx: ssl.SSLContext, path: str, token: str | None) -> None:
    log(f"\n  GET {path}")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["DeviceToken"] = token
        headers["Authorization"] = f"Bearer {token}"
    conn = http.client.HTTPSConnection(ac_ip, PORT, context=ctx, timeout=15)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        log(f"    → {resp.status} {resp.reason}  ({len(body)} bytes, {sniff_format(body)})")
        tag = path.strip("/").replace("/", "_") or "root"
        hdrs = "\n".join(f"{k}: {v}" for k, v in resp.getheaders())
        save(f"get_{tag}.headers.txt", f"{resp.status} {resp.reason}\n{hdrs}\n")
        save(f"get_{tag}.body", body)
    except Exception as e:  # noqa: BLE001 - diagnostic, report everything
        log(f"    ERROR: {type(e).__name__}: {e}")
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# phase B — token pairing with reverse callback
# --------------------------------------------------------------------------- #
class TokenListener(threading.Thread):
    def __init__(self, ctx: ssl.SSLContext | None, timeout: float) -> None:
        super().__init__(daemon=True)
        self.ctx = ctx
        self.timeout = timeout
        self.token: str | None = None
        self.raw_request: bytes = b""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("0.0.0.0", CALLBACK_PORT))
        self._sock.listen(1)
        self._sock.settimeout(self.timeout)

    def run(self) -> None:
        try:
            conn, addr = self._sock.accept()
        except socket.timeout:
            return
        log(f"    callback connection from {addr[0]}")
        try:
            if self.ctx is not None:
                conn = self.ctx.wrap_socket(conn, server_side=True)
            conn.settimeout(5.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            # read body if a Content-Length was announced
            if b"\r\n\r\n" in buf:
                head, _, rest = buf.partition(b"\r\n\r\n")
                clen = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        clen = int(line.split(b":", 1)[1].strip() or b"0")
                while len(rest) < clen:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    rest += chunk
                buf = head + b"\r\n\r\n" + rest
            self.raw_request = buf
            body = buf.partition(b"\r\n\r\n")[2]
            try:
                self.token = json.loads(body or b"{}").get("DeviceToken")
            except json.JSONDecodeError:
                self.token = None
            # be polite: acknowledge
            try:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
        except ssl.SSLError as e:
            log(f"    callback TLS error: {e} (try re-running with --plain-callback)")
        finally:
            try:
                conn.close()
            finally:
                self._sock.close()


def phase_b(ac_ip: str, ctx: ssl.SSLContext, server_ctx: ssl.SSLContext | None,
            listen_ip: str, timeout: float) -> str | None:
    log("\n=== Phase B — token pairing (callback on :%d) ===" % CALLBACK_PORT)
    log(f"    this machine's IP (AC should call back here): {listen_ip}")
    listener = TokenListener(server_ctx, timeout)
    listener.start()
    time.sleep(0.3)

    log("\n    >>> Turn the air conditioner OFF now, then press ENTER.")
    input()
    log("    sending POST /devicetoken/request ...")
    headers = {"Content-Type": "application/json", "DeviceToken": "00000000-0000-0000-0000-000000000000"}
    conn = http.client.HTTPSConnection(ac_ip, PORT, context=ctx, timeout=15)
    try:
        conn.request("POST", "/devicetoken/request", body="", headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        log(f"    → {resp.status} {resp.reason}: {body[:200]!r}")
        save("devicetoken_request.resp.txt", f"{resp.status} {resp.reason}\n{body.decode('latin1')}")
    except Exception as e:  # noqa: BLE001
        log(f"    request ERROR: {type(e).__name__}: {e}")
    finally:
        conn.close()

    log(f"\n    >>> Now turn the air conditioner ON within ~30s. Waiting up to {int(timeout)}s ...")
    listener.join(timeout + 5)
    if listener.raw_request:
        save("devicetoken_callback.raw.txt", listener.raw_request)
    if listener.token:
        log(f"\n    ✓ GOT TOKEN: {listener.token}")
        save("device_token.txt", listener.token)
        return listener.token
    log("\n    ✗ No token received. Check: firewall allows inbound :8889, "
        "AC reachable, and try --plain-callback. The raw callback (if any) was saved.")
    return None


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Samsung AC port-8888 diagnostic probe")
    ap.add_argument("ac_ip")
    ap.add_argument("--cert", type=Path, default=None)
    ap.add_argument("--token", default=None)
    ap.add_argument("--listen-ip", default=None)
    ap.add_argument("--plain-callback", action="store_true")
    ap.add_argument("--timeout", type=float, default=90.0)
    args = ap.parse_args()

    cert = args.cert or default_cert()
    if not Path(cert).exists():
        log(f"ERROR: certificate not found at {cert}. Pass --cert PATH.")
        return 2
    log(f"Using client certificate: {cert}")
    CAPTURE_DIR.mkdir(exist_ok=True)

    client_ctx = build_client_ctx(Path(cert))

    phase_a(args.ac_ip, client_ctx)

    token = args.token
    if not token:
        listen_ip = args.listen_ip or detect_local_ip(args.ac_ip)
        server_ctx = None if args.plain_callback else build_server_ctx(Path(cert))
        token = phase_b(args.ac_ip, client_ctx, server_ctx, listen_ip, args.timeout)

    log("\n=== Phase C — state read ===")
    if not token:
        log("    no token — trying the state endpoints unauthenticated anyway")
    for path in ("/devices", "/devices/0", "/device", "/status"):
        http_get(args.ac_ip, client_ctx, path, token)

    log(f"\nDone. Please zip the '{CAPTURE_DIR}/' folder and send it back.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)

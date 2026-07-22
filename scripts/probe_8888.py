#!/usr/bin/env python3
"""Diagnostic probe for the Samsung AC *port-8888* ("NewGen"/WebRemote) family.

Run this on a machine on the SAME LAN as the air conditioner. It captures the
raw wire behaviour we still need to confirm before writing the client:

  A. TLS handshake  — which protocol/cipher the unit negotiates on :8888.
  B. Token pairing  — the /devicetoken/request call + the device's reverse
                      callback to us on :8889 (the physical power-on proof).
  C. State read     — GET the device state and dump it raw.

Nothing here changes the unit's settings; it only reads state and performs the
one-time token handshake. Everything captured (including the full console log)
is written to ./capture_8888/ — zip that folder and send it back.

Standard library only (Python 3.9+). No third-party packages.

Usage:
    python3 probe_8888.py <AC_IP> [--cert PATH] [--token TOKEN]
                          [--listen-ip IP] [--callback {auto,tls,plain}]
                          [--timeout SEC]

  <AC_IP>          the air conditioner's IP on your LAN (e.g. 192.168.1.50)
  --cert PATH      path to ac14k_m.pem (default: the copy bundled in this repo)
  --token TOKEN    skip pairing (phase B) and reuse a DeviceToken you already have
  --listen-ip IP   the IP the AC should call back to (default: auto-detected)
  --callback MODE  how to read the :8889 callback: auto (default; sniffs TLS vs
                   plain from the first byte), or force tls / plain
  --timeout SEC    seconds to wait for the callback after power-on (default: 120)

If phase B gets a 200 OK but no callback: it is almost always a host firewall
blocking inbound TCP :8889. Allow it (macOS: System Settings ▸ Network ▸
Firewall, or turn it off briefly; Linux: `sudo ufw allow 8889`) and retry.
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
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)  # TLSv1 is deprecated but required here

PORT = 8888
CALLBACK_PORT = 8889
CAPTURE_DIR = Path("capture_8888")
# The DeviceToken we advertise in /devicetoken/request. Some firmwares generate a
# token and push it back to :8889 (callback model); others may bless the value we
# send (client-proposed model). We record it and, if no callback arrives, try
# reading state with it to tell the two apart.
PROPOSED_TOKEN = "12345678-1234-1234-1234-123456789abc"


# --------------------------------------------------------------------------- #
# console logging (also teed to capture_8888/console.log)
# --------------------------------------------------------------------------- #
class _Tee:
    def __init__(self, path: Path) -> None:
        self.term = sys.__stdout__
        path.parent.mkdir(exist_ok=True)
        self.fh = open(path, "w", buffering=1)

    def write(self, s: str) -> int:
        self.term.write(s)
        self.fh.write(s)
        return len(s)

    def flush(self) -> None:
        self.term.flush()
        self.fh.flush()


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def default_cert() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (
        here.parent / "src" / "samsung_dplug" / "ac14k_m.pem",
        here / "ac14k_m.pem",
    ):
        if cand.exists():
            return cand
    return here / "ac14k_m.pem"


def build_client_ctx(cert_path: Path) -> ssl.SSLContext:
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
    try:
        raw = socket.create_connection((ac_ip, PORT), timeout=10)
    except OSError as e:
        log(f"    cannot reach {ac_ip}:{PORT} — {e}")
        return
    try:
        tls = ctx.wrap_socket(raw, server_hostname=None)
    except ssl.SSLError as e:
        log(f"    TLS handshake FAILED: {e}")
        raw.close()
        return
    info = {"tls_version": tls.version(), "cipher": tls.cipher()}
    log(f"    negotiated: {info['tls_version']}  cipher={info['cipher']}")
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
# HTTP GET helper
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
# phase B — token pairing with reverse callback (:8889)
# --------------------------------------------------------------------------- #
class TokenListener(threading.Thread):
    """Accepts inbound connections on :8889 and pulls the DeviceToken out of the
    device's callback. Auto-detects TLS vs plain HTTP from the first byte, unless
    `mode` forces one. Records every connection attempt for diagnostics."""

    def __init__(self, cert_path: Path, mode: str, deadline: float) -> None:
        super().__init__(daemon=True)
        self.cert_path = cert_path
        self.mode = mode
        self.deadline = deadline
        self.token: str | None = None
        self.events: list[str] = []
        self.raw_request: bytes = b""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("0.0.0.0", CALLBACK_PORT))
        self._sock.listen(5)

    def _handle(self, conn: socket.socket, addr) -> None:
        self.events.append(f"connection from {addr[0]}:{addr[1]}")
        log(f"    ← callback connection from {addr[0]}")
        # sniff first byte: 0x16 = TLS handshake record; else assume plain HTTP
        conn.settimeout(5.0)
        first = conn.recv(1, socket.MSG_PEEK)
        use_tls = self.mode == "tls" or (self.mode == "auto" and first == b"\x16")
        self.events.append(f"first_byte={first!r} → {'TLS' if use_tls else 'plain'}")
        if use_tls:
            try:
                conn = build_server_ctx(self.cert_path).wrap_socket(conn, server_side=True)
            except ssl.SSLError as e:
                self.events.append(f"TLS wrap failed: {e}")
                log(f"    TLS handshake with device failed: {e}")
                return
        buf = b""
        try:
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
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
            try:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
        finally:
            conn.close()
        self.raw_request = buf
        body = buf.partition(b"\r\n\r\n")[2]
        try:
            tok = json.loads(body or b"{}").get("DeviceToken")
        except (json.JSONDecodeError, AttributeError):
            tok = None
        if tok:
            self.token = tok
            self.events.append(f"DeviceToken parsed: {tok}")
        else:
            self.events.append(f"no DeviceToken in body ({len(body)} bytes)")

    def run(self) -> None:
        while self.token is None and time.time() < self.deadline:
            self._sock.settimeout(max(0.5, self.deadline - time.time()))
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                break
            except OSError:
                break
            try:
                self._handle(conn, addr)
            except Exception as e:  # noqa: BLE001
                self.events.append(f"handler error: {type(e).__name__}: {e}")
        if not self.events:
            self.events.append("no inbound connection on :8889 (accept timed out)")
        self._sock.close()


def phase_b(ac_ip: str, ctx: ssl.SSLContext, cert_path: Path,
            mode: str, listen_ip: str, timeout: float) -> str | None:
    log("\n=== Phase B — token pairing (callback on :%d) ===" % CALLBACK_PORT)
    log(f"    this machine will listen on {listen_ip}:{CALLBACK_PORT} for the device callback")
    log("    (make sure your host firewall allows inbound TCP on :8889)")
    deadline = time.time() + timeout + 30  # generous; user has to power-cycle
    try:
        listener = TokenListener(cert_path, mode, deadline)
    except OSError as e:
        log(f"    cannot bind :{CALLBACK_PORT} — {e} (port busy? run as needed / free it)")
        return None
    listener.start()
    time.sleep(0.3)

    log("\n    >>> Turn the air conditioner OFF now, then press ENTER.")
    input()
    log("    sending POST /devicetoken/request ...")
    # Explicitly tell the AC where to deliver the token callback: our listener at
    # <listen_ip>:8889 (as the brayStorm recipe does with `-H "Host: <ip>:8889"`).
    # http.client honours a caller-supplied Host header (it skips adding its own),
    # so this overrides the default Host: <ac_ip>:8888.
    headers = {
        "Content-Type": "application/json",
        "DeviceToken": PROPOSED_TOKEN,
        "Host": f"{listen_ip}:{CALLBACK_PORT}",
    }
    log(f"    request headers: {headers}")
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
    listener.join(timeout + 35)
    save("callback_debug.txt", "\n".join(listener.events) + "\n")
    if listener.raw_request:
        save("devicetoken_callback.raw.txt", listener.raw_request)
    if listener.token:
        log(f"\n    ✓ GOT TOKEN: {listener.token}")
        save("device_token.txt", listener.token)
        return listener.token
    log("\n    ✗ No token. See capture_8888/callback_debug.txt for why.")
    log("      Most common cause: host firewall blocking inbound :8889.")
    return None


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Samsung AC port-8888 diagnostic probe")
    ap.add_argument("ac_ip")
    ap.add_argument("--cert", type=Path, default=None)
    ap.add_argument("--token", default=None)
    ap.add_argument("--listen-ip", default=None)
    ap.add_argument("--callback", choices=("auto", "tls", "plain"), default="auto")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--listen-only", type=float, default=None, metavar="SEC",
                    help="reachability test: just listen on :8889 for SEC seconds and "
                         "log any inbound connection (no request, no power-cycle). "
                         "Hit it from another device: curl -k https://<this-ip>:8889/")
    args = ap.parse_args()

    cert = args.cert or default_cert()
    if not Path(cert).exists():
        log(f"ERROR: certificate not found at {cert}. Pass --cert PATH.")
        return 2

    CAPTURE_DIR.mkdir(exist_ok=True)
    sys.stdout = _Tee(CAPTURE_DIR / "console.log")  # tee everything for review
    log(f"probe_8888 — target {args.ac_ip}, cert {cert}")

    if args.listen_only is not None:
        listen_ip = args.listen_ip or detect_local_ip(args.ac_ip)
        log(f"\n=== Reachability test — listening on {listen_ip}:{CALLBACK_PORT} for "
            f"{int(args.listen_only)}s ===")
        log(f"    From another device on the same Wi-Fi, run:")
        log(f"       curl -k https://{listen_ip}:{CALLBACK_PORT}/")
        log("    If nothing shows below, inbound :8889 is blocked (host firewall).")
        listener = TokenListener(Path(cert), args.callback, time.time() + args.listen_only)
        listener.start()
        listener.join(args.listen_only + 5)
        save("reachability_debug.txt", "\n".join(listener.events) + "\n")
        got = any("connection from" in e for e in listener.events)
        log(f"\n    result: {'REACHABLE ✓ (inbound works)' if got else 'NO inbound — firewall blocks :8889'}")
        return 0

    client_ctx = build_client_ctx(Path(cert))
    phase_a(args.ac_ip, client_ctx)

    token = args.token
    if not token:
        listen_ip = args.listen_ip or detect_local_ip(args.ac_ip)
        token = phase_b(args.ac_ip, client_ctx, Path(cert), args.callback, listen_ip, args.timeout)
        if not token:
            log(f"\n    no callback token — will also try the token we proposed "
                f"({PROPOSED_TOKEN}) to test the client-proposed model")
            token = PROPOSED_TOKEN

    log("\n=== Phase C — state read ===")
    log(f"    using token: {token}")
    for path in ("/devices", "/devices/0"):
        http_get(args.ac_ip, client_ctx, path, token)

    log(f"\nDone. Please zip the '{CAPTURE_DIR}/' folder and send it back.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)

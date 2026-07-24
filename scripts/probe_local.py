#!/usr/bin/env python3
"""Probe the whole LOCAL surface of a Samsung AC — figure out what each open TCP
port speaks (esp. the mysterious :5050 alongside :8888) and enumerate SSDP.

For each target port it:
  * does a TLS handshake with the bundled ac14k_m.pem client cert and records the
    negotiated protocol/cipher and the SERVER certificate (PEM + printable
    strings — a Samsung OCF endpoint presents a cert whose subject is a device
    UUID, which is the tell-tale for OCF-over-TLS);
  * sends HTTP GETs for both OCF (/oic/res, /oic/d, /oic/p, /oic/sec/doxm) and
    SHP (/capability, /devices, /devices/0, /) endpoints and saves the RAW reply
    (ascii + hex head) — raw, so it's informative even if the port speaks CoAP-
    over-TCP rather than HTTP;
  * also tries a plain (non-TLS) GET.
Then it runs an SSDP M-SEARCH and saves every responder (LOCATION/USN reveal what
services the device advertises).

Everything lands in ./capture_local/ — zip it and send it back.
Standard library only (Python 3.9+); reuses the bundled ac14k_m.pem.

Usage:  python3 probe_local.py <AC_IP> [--ports 5050,8888] [--cert PATH]
"""
from __future__ import annotations

import argparse
import socket
import ssl
import sys
import time
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)

OUT = Path("capture_local")
OCF_PATHS = ["/oic/res", "/oic/d", "/oic/p", "/oic/sec/doxm"]
SHP_PATHS = ["/capability", "/devices", "/devices/0", "/"]


class _Tee:
    def __init__(self, path: Path) -> None:
        self.t = sys.__stdout__
        path.parent.mkdir(exist_ok=True)
        self.f = open(path, "w", buffering=1)

    def write(self, s: str) -> int:
        self.t.write(s); self.f.write(s); return len(s)

    def flush(self) -> None:
        self.t.flush(); self.f.flush()


def log(m: str) -> None:
    print(m, flush=True)


def save(name: str, data) -> None:
    OUT.mkdir(exist_ok=True)
    mode = "wb" if isinstance(data, (bytes, bytearray)) else "w"
    with open(OUT / name, mode) as f:
        f.write(data)


def default_cert() -> Path:
    here = Path(__file__).resolve().parent
    for c in (here.parent / "src" / "samsung_dplug" / "ac14k_m.pem", here / "ac14k_m.pem"):
        if c.exists():
            return c
    return here / "ac14k_m.pem"


def client_ctx(cert: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    except ValueError:
        pass
    for cph in ("DEFAULT:@SECLEVEL=0", "ALL:@SECLEVEL=0", "DEFAULT"):
        try:
            ctx.set_ciphers(cph); break
        except ssl.SSLError:
            continue
    ctx.load_cert_chain(str(cert))
    return ctx


def ascii_strings(b: bytes, minlen: int = 4) -> list[str]:
    out, cur = [], bytearray()
    for ch in b:
        if 32 <= ch < 127:
            cur.append(ch)
        else:
            if len(cur) >= minlen:
                out.append(cur.decode("ascii", "ignore"))
            cur = bytearray()
    if len(cur) >= minlen:
        out.append(cur.decode("ascii", "ignore"))
    return out


def hexdump(b: bytes, n: int = 256) -> str:
    b = b[:n]
    lines = []
    for i in range(0, len(b), 16):
        chunk = b[i:i + 16]
        hexs = " ".join(f"{x:02x}" for x in chunk)
        text = "".join(chr(x) if 32 <= x < 127 else "." for x in chunk)
        lines.append(f"{i:04x}  {hexs:<47}  {text}")
    return "\n".join(lines)


def tls_handshake(ip: str, port: int, ctx: ssl.SSLContext) -> ssl.SSLSocket | None:
    raw = socket.create_connection((ip, port), timeout=8)
    return ctx.wrap_socket(raw, server_hostname=None)


def probe_tls(ip: str, port: int, ctx: ssl.SSLContext) -> bool:
    log(f"\n=== :{port} — TLS handshake ===")
    try:
        s = tls_handshake(ip, port, ctx)
    except Exception as e:  # noqa: BLE001
        log(f"    TLS FAILED: {type(e).__name__}: {e}")
        return False
    try:
        log(f"    negotiated: {s.version()}  cipher={s.cipher()}")
        der = s.getpeercert(binary_form=True)
    finally:
        s.close()
    if der:
        pem = ssl.DER_cert_to_PEM_cert(der)
        save(f"p{port}_server_cert.pem", pem)
        strs = [x for x in ascii_strings(der) if any(k in x for k in
                ("CN", "OU", "O=", "uuid", "UUID", "samsung", "Samsung", "OCF", "ocf", "AC14K", "@"))]
        log("    server cert strings: " + " | ".join(strs[:12]))
        save(f"p{port}_server_cert.strings.txt", "\n".join(ascii_strings(der)))
    return True


def raw_get(ip: str, port: int, ctx: ssl.SSLContext | None, path: str, tag: str) -> None:
    scheme = "https" if ctx else "http"
    try:
        s = tls_handshake(ip, port, ctx) if ctx else socket.create_connection((ip, port), timeout=8)
    except Exception as e:  # noqa: BLE001
        log(f"    {scheme} GET {path}: connect FAILED ({type(e).__name__})")
        return
    req = (f"GET {path} HTTP/1.1\r\nHost: {ip}:{port}\r\nAccept: */*\r\n"
           f"Connection: close\r\n\r\n").encode()
    buf = b""
    try:
        s.sendall(req)
        s.settimeout(4.0)
        while len(buf) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    except (socket.timeout, ssl.SSLError, OSError):
        pass
    finally:
        try:
            s.close()
        except OSError:
            pass
    first = buf[:80].decode("latin1", "replace").split("\r\n")[0]
    kind = "HTTP" if buf[:5] in (b"HTTP/",) else ("empty" if not buf else "non-HTTP/binary")
    log(f"    {scheme} GET {path} → {len(buf)}B [{kind}] {first!r}")
    if buf:
        safe = tag + path.replace("/", "_")
        save(f"{safe}.raw", buf)
        if kind != "HTTP":
            save(f"{safe}.hexhead.txt", hexdump(buf))


def probe_port(ip: str, port: int, ctx: ssl.SSLContext) -> None:
    tls_ok = probe_tls(ip, port, ctx)
    if tls_ok:
        for p in OCF_PATHS + SHP_PATHS:
            raw_get(ip, port, ctx, p, f"p{port}_tls")
    log(f"\n=== :{port} — plain HTTP (no TLS) ===")
    raw_get(ip, port, None, "/", f"p{port}_plain")
    raw_get(ip, port, None, "/oic/res", f"p{port}_plain")


def ssdp(ip: str) -> None:
    log("\n=== SSDP M-SEARCH (enumerate advertised services) ===")
    msg = (b"M-SEARCH * HTTP/1.1\r\nHOST:239.255.255.250:1900\r\n"
           b"MAN:\"ssdp:discover\"\r\nMX:2\r\nST:ssdp:all\r\n\r\n")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.settimeout(5.0)
    collected = []
    try:
        s.sendto(msg, ("239.255.255.250", 1900))
        end = time.time() + 5
        while time.time() < end:
            try:
                data, addr = s.recvfrom(65535)
            except socket.timeout:
                break
            entry = f"--- from {addr[0]}:{addr[1]} ---\n{data.decode('latin1', 'replace')}"
            collected.append(entry)
            if addr[0] == ip:
                log(f"    [AC {ip}] " + " | ".join(
                    l for l in data.decode('latin1', 'replace').splitlines()
                    if l[:9].upper() in ("LOCATION:", "USN: UUID", "SERVER: ", "ST: ") or l[:3].upper() in ("USN", "ST:", "SER", "LOC")))
    finally:
        s.close()
    save("ssdp_responses.txt", "\n\n".join(collected) or "(no SSDP responses)")
    log(f"    saved {len(collected)} SSDP responder(s) → capture_local/ssdp_responses.txt")


def main() -> int:
    ap = argparse.ArgumentParser(description="Probe a Samsung AC's local ports (5050/8888) + SSDP")
    ap.add_argument("ac_ip")
    ap.add_argument("--ports", default="5050,8888", help="comma-separated TCP ports (default 5050,8888)")
    ap.add_argument("--cert", type=Path, default=None)
    args = ap.parse_args()

    cert = args.cert or default_cert()
    if not Path(cert).exists():
        log(f"ERROR: cert not found at {cert}. Pass --cert PATH."); return 2

    OUT.mkdir(exist_ok=True)
    sys.stdout = _Tee(OUT / "console.log")
    log(f"probe_local — target {args.ac_ip}, cert {cert}")
    ctx = client_ctx(Path(cert))

    for p in args.ports.split(","):
        p = p.strip()
        if p.isdigit():
            try:
                probe_port(args.ac_ip, int(p), ctx)
            except Exception as e:  # noqa: BLE001
                log(f"    :{p} probe error: {type(e).__name__}: {e}")

    ssdp(args.ac_ip)
    log("\nDone. Please zip the 'capture_local/' folder and send it back.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

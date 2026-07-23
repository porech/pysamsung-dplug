#!/usr/bin/env python3
"""Provision a Samsung port-8888 ("NewGen"/SHP) air conditioner onto Wi-Fi —
WITHOUT SmartThings/cloud.

Why this exists: the official app onboards these units by sending the SAME
`APConnectionConfig` request the older 2878 units use — an XML message over a
mutual-TLS socket on port 2878 — even though the unit's NORMAL protocol is REST
on :8888. (Confirmed by decompiling com.samsung.rac:
`jungfrau.dataset.APConnectionConfigRequest.toXml()` builds
`<Request Type="APConnectionConfig"><ConnectionConfig SSID.. AuthMode.. [EncryptType.. Key1..]/></Request>`
and sends it via `framework.service`, the 2878 SSLSocket stack.)

So provisioning is the LEGACY 2878 path, shared across generations. This script
is a lenient variant of the 2878 `provision.py`: it sends the credentials as
soon as the unit greets OR after a short delay (some 8888 units in AP mode do
not emit the DPLUG greeting / InvalidateAccount that the strict script waits
for), and it does not require a DPLUG protocol check.

Standard library only (Python 3.9+); reuses the bundled ac14k_m.pem.

Steps:
  1. Put the unit in AP mode: hold `Timer` on the remote until "AP" shows.
  2. Connect this computer to the unit's Wi-Fi (`SMARTAIRCON` or `room a/c…`,
     password `1111122222`).
  3. Check the AP gateway IP (macOS: `ipconfig getoption en0 router`; Linux:
     `ip route`) — it's usually 192.168.1.254; pass --host if different.
  4. Run:  python3 provision_8888.py --ssid "<your wifi>" --password "<pw>"
  5. On "Done", the unit joins your Wi-Fi. Reconnect this computer to your LAN.
"""
from __future__ import annotations

import argparse
import getpass
import socket
import ssl
import sys
import time
import warnings
from pathlib import Path
from xml.sax.saxutils import quoteattr

warnings.filterwarnings("ignore", category=DeprecationWarning)

AP_HOST = "192.168.1.254"   # unit's address while broadcasting its setup AP
PORT = 2878                 # AP-mode provisioning speaks the legacy 2878 socket


def default_cert() -> Path:
    here = Path(__file__).resolve().parent
    for c in (here.parent / "src" / "samsung_dplug" / "ac14k_m.pem", here / "ac14k_m.pem"):
        if c.exists():
            return c
    return here / "ac14k_m.pem"


def build_message(ssid: str, password: str, auth: str, encrypt: str) -> str:
    """Identical shape to APConnectionConfigRequest.toXml() / the 2878 provision.py."""
    inner = "<ConnectionConfig SSID=%s AuthMode=%s" % (quoteattr(ssid), quoteattr(auth))
    if auth == "WEP":
        inner += " Key1=%s" % quoteattr(password)
    elif auth != "OPEN":
        inner += " EncryptType=%s Key1=%s" % (quoteattr(encrypt), quoteattr(password))
    inner += "/>"
    return '<Request Type="APConnectionConfig">' + inner + "</Request>"


def make_ctx(cert: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    except ValueError:
        pass
    try:
        ctx.set_ciphers("HIGH:!DH:!aNULL:@SECLEVEL=0")
    except ssl.SSLError:
        ctx.set_ciphers("DEFAULT")
    ctx.load_cert_chain(str(cert))
    return ctx


def provision(ssid: str, password: str, auth: str, encrypt: str,
              host: str, ctx: ssl.SSLContext, timeout: float = 30.0) -> bool:
    msg = build_message(ssid, password, auth, encrypt)
    try:
        sock = ctx.wrap_socket(socket.create_connection((host, PORT), timeout=10),
                               server_hostname=host)
    except OSError as e:
        print(f"\nCannot reach the AC at {host}:{PORT}. Is it in AP mode and is this")
        print(f"computer connected to its setup Wi-Fi? ({e})")
        return False

    sock.settimeout(2.0)
    buf = ""
    sent = False
    start = time.time()
    deadline = start + timeout
    print("Connected. Waiting for the unit, then sending your Wi-Fi credentials …")
    while time.time() < deadline:
        try:
            data = sock.recv(4096).decode("utf-8", "replace")
        except socket.timeout:
            data = ""
        if data:
            buf += data
        # Lenient trigger: send on InvalidateAccount/greeting, OR after 2s regardless
        # (8888 AP units may stay silent), but only once.
        if not sent and ("InvalidateAccount" in buf or "DPLUG" in buf or time.time() - start >= 2.0):
            try:
                sock.sendall((msg + "\r\n").encode())
                sent = True
                print("Sent APConnectionConfig. Waiting for the unit's reply …")
            except OSError as e:
                print(f"Send failed: {e}")
                break
        if "APConnectionConfig" in buf and ("Okay" in buf or "Fail" in buf):
            break
        if not data and sent and time.time() - start > 8.0:
            # some units just drop the socket and switch networks on success
            break
    sock.close()

    if "Okay" in buf:
        print(f'\n✓ Done — the unit accepted the settings and is joining "{ssid}".')
        return True
    if "Fail" in buf:
        print("\n✗ The unit rejected the settings. Check the SSID, password and security type.")
        return False
    if sent:
        print("\n? Sent, but no explicit Okay/Fail (the unit may have switched networks).")
        print("  Check whether the AC appears on your LAN (SSDP / router DHCP list) in a minute.")
        return True
    print("\n✗ No response and nothing sent. Is the unit in AP mode on this network?")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Provision a Samsung port-8888 AC onto Wi-Fi (no cloud).")
    ap.add_argument("--ssid", help="your Wi-Fi network name (asked if omitted)")
    ap.add_argument("--password", help="your Wi-Fi password (asked, hidden, if omitted)")
    ap.add_argument("--auth", default="WPA2", choices=["OPEN", "WEP", "WPA", "WPA2"])
    ap.add_argument("--encrypt", default="AES", choices=["TKIP", "AES"])
    ap.add_argument("--host", default=AP_HOST, help=f"unit address in AP mode (default {AP_HOST})")
    ap.add_argument("--cert", type=Path, default=None)
    args = ap.parse_args()

    cert = args.cert or default_cert()
    if not Path(cert).exists():
        print(f"ERROR: certificate not found at {cert}. Pass --cert PATH.")
        return 2

    ssid = args.ssid if args.ssid is not None else input("Wi-Fi network name (SSID): ").strip()
    if not ssid:
        print("No SSID given; aborting.")
        return 2
    if args.auth == "OPEN":
        password = ""
    elif args.password is not None:
        password = args.password
    else:
        password = getpass.getpass("Wi-Fi password: ")

    ctx = make_ctx(Path(cert))
    ok = provision(ssid, password, args.auth, args.encrypt, args.host, ctx)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

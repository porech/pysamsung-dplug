"""DRC-1.00 units that greet and then stay silent until the first request.

Observed on a Samsung AF-HS233WAV (Korea). Other DRC-1.00 units send
InvalidateAccount straight after the greeting; both must work.
"""
import asyncio
from unittest.mock import patch

import pytest

from samsung_dplug import AuthError, SamsungAcClient, SamsungAcStream

INVALIDATE = '<Update Type="InvalidateAccount"/>'
AUTH_OK = '<Response Type="AuthToken" Status="Okay" StartFrom="2026-12-26/06:00:00"/>'
AUTH_FAIL = '<Response Status="Fail" Type="AuthToken" ErrorCode="206" />'
EXPIRED = '<Response Status="Fail" Type="Authenticate" ErrorCode="301" />'
DEVICES = '<Response Type="DeviceList" Status="Okay"><Device DUID="30144A000000"/></Response>'
STATE = (
    '<Response Type="DeviceState" Status="Okay"><Device DUID="30144A000000">'
    '<Attr ID="AC_FUN_POWER" Type="RW" Value="Off"/></Device></Response>'
)


class FakeUnit:
    """Stands in for both the connection and its writer; replies only when asked."""

    def __init__(self, greeting="DRC-1.00", notice=False, auth=AUTH_OK, expired_windows=0):
        self.reader = asyncio.StreamReader()
        self.auth = auth
        self.expired_windows = expired_windows
        self.requests = []
        self._push(greeting)
        if notice:
            self._push(INVALIDATE)

    def _push(self, *lines):
        for line in lines:
            self.reader.feed_data(line.encode() + b"\r\n")

    def write(self, data):
        msg = data.decode()
        self.requests.append(msg)
        if "GetToken" in msg and self.expired_windows:
            self.expired_windows -= 1
            self._push('<Response Type="GetToken" Status="Ready"/>', EXPIRED)
        elif "GetToken" in msg:
            self._push(
                '<Response Type="GetToken" Status="Ready"/>',
                '<Update Type="GetToken" Status="Completed" Token="abc"/>',
            )
        elif "APConnectionConfig" in msg:
            self._push('<Response Type="APConnectionConfig" Status="Okay"/>')
        elif "AuthToken" in msg:
            self._push(self.auth)
        elif "DeviceList" in msg:
            self._push(DEVICES)
        elif "DeviceState" in msg:
            self._push(STATE)

    async def drain(self):
        pass

    def close(self):
        pass


def run(coro_fn, **unit_args):
    async def main():
        unit = FakeUnit(**unit_args)

        async def connect(*args, **kwargs):
            return unit.reader, unit

        with (
            patch("asyncio.open_connection", connect),
            patch("samsung_dplug.client._DRC_SILENCE_TIMEOUT", 0.05, create=True),
            patch("samsung_dplug.stream._DRC_SILENCE_TIMEOUT", 0.05, create=True),
        ):
            return await coro_fn(), unit

    return asyncio.run(main())


@pytest.mark.parametrize("notice", [False, True])
def test_get_token(notice):
    token, _ = run(lambda: SamsungAcClient("host").async_get_token(), notice=notice)
    assert token == "abc"


def test_get_token_asks_again_when_the_units_window_expires():
    with patch("samsung_dplug.client._TOKEN_RETRY_DELAY", 0, create=True):
        token, unit = run(lambda: SamsungAcClient("host").async_get_token(2), expired_windows=2)
    assert token == "abc"
    assert len(unit.requests) == 3


@pytest.mark.parametrize("notice", [False, True])
def test_authenticate_and_discover(notice):
    duid, _ = run(lambda: SamsungAcClient("host", token="t").async_discover_duid(), notice=notice)
    assert duid == "30144A000000"


@pytest.mark.parametrize("notice", [False, True])
def test_provision(notice):
    ok, unit = run(lambda: SamsungAcClient("host").async_provision("net", "password"), notice=notice)
    assert ok
    assert 'SSID="net"' in unit.requests[0]


def test_rejected_token():
    with pytest.raises(AuthError):
        run(lambda: SamsungAcClient("host", token="bad").async_discover_duid(), auth=AUTH_FAIL)


def test_silent_dplug_unit_still_times_out():
    """The fallback is DRC-only: other units keep the old behaviour."""

    async def silent(self, reader, timeout=5.0):
        data = await asyncio.wait_for(reader.readuntil(b"\r\n"), 0.05)
        return data.decode().strip()

    with patch.object(SamsungAcClient, "_readline", silent), pytest.raises(asyncio.TimeoutError):
        run(lambda: SamsungAcClient("host").async_get_token(), greeting="DPLUG-1.6")


@pytest.mark.parametrize(
    ("greeting", "notice"), [("DRC-1.00", False), ("DRC-1.00", True), ("DPLUG-1.6", True)]
)
def test_stream(greeting, notice):
    async def go():
        stream = SamsungAcStream("host", "t", None)
        await asyncio.wait_for(stream.start(), 3)
        try:
            return stream.connected, stream.state
        finally:
            await stream.stop()

    (connected, state), unit = run(go, greeting=greeting, notice=notice)
    assert connected
    assert state["AC_FUN_POWER"] == "Off"
    assert sum("AuthToken" in r for r in unit.requests) == 1

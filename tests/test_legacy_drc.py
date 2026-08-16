"""Tests for legacy Samsung DRC-1.00 protocol compatibility."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from samsung_dplug import SamsungAcClient, SamsungAcError, async_probe
from samsung_dplug.stream import SamsungAcStream


class FakeWriter:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def make_reader(*lines: str) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()

    for line in lines:
        reader.feed_data((line + "\r\n").encode())

    reader.feed_eof()
    return reader


def test_client_accepts_drc_greeting():
    async def run():
        reader = make_reader("DRC-1.00")
        writer = FakeWriter()

        client = SamsungAcClient(
            "host",
            token="test-token",
            ssl_context=None,
        )

        with patch(
            "samsung_dplug.client.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ):
            returned_reader, returned_writer = await client._connect()

        assert returned_reader is reader
        assert returned_writer is writer
        assert writer.closed is False
        assert client.greeting == "DRC-1.00"

    asyncio.run(run())


def test_client_still_accepts_dplug_greeting():
    async def run():
        reader = make_reader("DPLUG-1.6")
        writer = FakeWriter()

        client = SamsungAcClient(
            "host",
            token="test-token",
            ssl_context=None,
        )

        with patch(
            "samsung_dplug.client.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ):
            returned_reader, returned_writer = await client._connect()

        assert returned_reader is reader
        assert returned_writer is writer
        assert writer.closed is False
        assert client.greeting == "DPLUG-1.6"

    asyncio.run(run())


def test_client_rejects_unknown_greeting():
    async def run():
        reader = make_reader("SOMETHING-ELSE")
        writer = FakeWriter()

        client = SamsungAcClient(
            "host",
            token="test-token",
            ssl_context=None,
        )

        with patch(
            "samsung_dplug.client.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ):
            with pytest.raises(SamsungAcError):
                await client._connect()

        assert writer.closed is True

    asyncio.run(run())


def test_probe_accepts_drc_greeting():
    async def run():
        reader = make_reader("DRC-1.00")
        writer = FakeWriter()

        with patch(
            "samsung_dplug.client.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ):
            result = await async_probe("host", ssl_context=None)

        assert result is True
        assert writer.closed is True

    asyncio.run(run())


def test_stream_accepts_drc_greeting():
    async def run():
        reader = make_reader("DRC-1.00")
        writer = FakeWriter()

        stream = SamsungAcStream(
            "host",
            "test-token",
            ssl_context=None,
        )

        with patch(
            "samsung_dplug.stream.asyncio.open_connection",
            new=AsyncMock(return_value=(reader, writer)),
        ):
            await stream._open()

        assert stream._reader is reader
        assert stream._writer is writer
        assert writer.closed is False
        assert stream.greeting == "DRC-1.00"

    asyncio.run(run())

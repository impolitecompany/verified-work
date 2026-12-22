"""The forwarder: bytes both ways, the target looked up per connection, a dead target closes the connection."""

from __future__ import annotations

import asyncio

import pytest

from vw_client.forward import Route, start


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    data = await reader.read()  # until the caller has finished sending
    writer.write(b"got " + data)
    await writer.drain()
    writer.close()


def _port(server: asyncio.Server) -> int:
    return int(server.sockets[0].getsockname()[1])


async def _ask(port: int, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    writer.write_eof()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()


def test_it_carries_both_directions_and_survives_a_replaced_target() -> None:
    async def scenario() -> None:
        target = await asyncio.start_server(_echo, "127.0.0.1", 0)
        port = _port(target)
        forward = await start(Route("127.0.0.1", 0, "127.0.0.1", port))
        big = b"x" * 300_000
        assert await asyncio.gather(_ask(_port(forward), b"one"), _ask(_port(forward), big)) == [b"got one", b"got " + big]
        target.close()
        await target.wait_closed()
        assert await _ask(_port(forward), b"") == b""  # nobody there: closed, not hanging
        target = await asyncio.start_server(_echo, "127.0.0.1", port)
        assert await _ask(_port(forward), b"two") == b"got two"
        forward.close()
        target.close()

    asyncio.run(scenario())


def test_routes_are_checked() -> None:
    assert Route.parse("127.0.0.1:9101=providers.internal:9201") == Route("127.0.0.1", 9101, "providers.internal", 9201)
    for bad in ("9101=host:1", "a:1=b", "a:1=b:0", "a:x=b:1", "a:1", ":1=b:2"):
        with pytest.raises(SystemExit):
            Route.parse(bad)

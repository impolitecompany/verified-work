"""Forward TCP connections: `python -m vw_client.forward LISTEN_HOST:PORT=TARGET_HOST:PORT ...`

The providers and the relayer talk over loopback addresses, which are in the providers' signed registrations
and are the only plain-http addresses the relayer will call. When they run as two services, one forwarder beside
the relayer and one beside the providers keep those addresses true. The target name is looked up for every
connection, so a replaced provider task is found without a restart. It adds no encryption or access control:
the network between the two must allow only them (security groups), as the providers' access tokens pass over it.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from dataclasses import dataclass

CONNECT_SECONDS = 5.0
CHUNK = 65_536


@dataclass(frozen=True)
class Route:
    listen_host: str
    listen_port: int
    host: str
    port: int

    @staticmethod
    def parse(text: str) -> Route:
        try:
            listen, target = text.split("=")
            (listen_host, listen_port), (host, port) = (side.rsplit(":", 1) for side in (listen, target))
            route = Route(listen_host, int(listen_port), host, int(port))
        except ValueError:
            raise SystemExit(f"{text!r} is not LISTEN_HOST:PORT=TARGET_HOST:PORT") from None
        if not (route.listen_host and route.host and 0 <= route.listen_port < 65_536 and 0 < route.port < 65_536):
            raise SystemExit(f"{text!r} is not LISTEN_HOST:PORT=TARGET_HOST:PORT")
        return route


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(CHUNK):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def start(route: Route) -> asyncio.Server:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            answers, out = await asyncio.wait_for(asyncio.open_connection(route.host, route.port), CONNECT_SECONDS)
        except (OSError, TimeoutError) as error:
            print(f"forward :{route.listen_port}: {type(error).__name__}", flush=True)
            writer.close()
            return
        try:
            async with asyncio.TaskGroup() as both:
                both.create_task(_copy(reader, out))
                both.create_task(_copy(answers, writer))
        except* OSError:
            pass  # one side went away mid-copy
        finally:
            for side in (writer, out):
                side.close()
                with contextlib.suppress(OSError):
                    await side.wait_closed()

    return await asyncio.start_server(handle, route.listen_host, route.listen_port)


async def serve(routes: list[Route]) -> None:
    servers = [await start(route) for route in routes]
    print(f"forwarding {len(servers)} port(s)", flush=True)
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve([Route.parse(text) for text in sys.argv[1:]]))

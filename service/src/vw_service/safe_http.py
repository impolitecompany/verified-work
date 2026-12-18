"""Outbound HTTP to addresses that somebody else chose (provider endpoints).

A registered provider names a URL and the relayer then calls it, so the URL must never lead into the
operator's own network. Checking the text of the URL is not enough: a public-looking name can resolve
to a private address, and can resolve differently the next time. So, for every single request:

1. the URL must be https. Plain http is allowed in two cases only: to one of the operator's own local
   endpoints listed exactly in `VW_MARKET_LOCAL_PROVIDER_ENDPOINTS` (`LocalEndpoints`), and to a literal
   loopback host when the local development setting allows it;
2. the host name is resolved here, and every address it resolves to must be a global unicast address
   (an IPv4 address inside an IPv6 one is unwrapped first);
3. the connection goes to exactly the address that was checked: the request is rewritten to that IP
   with the original Host header and the original name as TLS server name, so the certificate is still
   verified against the name and nothing is resolved a second time;
4. redirects are never followed.

All refusals raise the same `EndpointRefused`, without saying which rule failed.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable, Sequence
from urllib.parse import urlsplit

import httpx

Resolver = Callable[[str, int], Sequence[str]]
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class EndpointRefused(Exception):
    """The endpoint is not one this service will call. Deliberately carries no detail."""

    def __init__(self) -> None:
        super().__init__("endpoint refused")


def system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def is_public(address: str) -> bool:
    """Whether an IP address is a global unicast address, after unwrapping an embedded IPv4 address."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is None and int(ip) >> 32 == 0 and int(ip) > 1:  # ::a.b.c.d, the deprecated compatible form
            embedded = ipaddress.IPv4Address(int(ip))
        if embedded is not None:
            ip = embedded
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


_PATH = re.compile(r"(/[A-Za-z0-9_-]+)*")
_OPERATION = re.compile(r"/v1/[a-z]+")  # what the provider protocol appends to an endpoint: /v1/quote, /v1/commit, ...


def _local_key(url: str) -> tuple[str, int, str] | None:
    """(address, port, path) of a plain-http URL to a literal loopback address with an explicit port and
    nothing else (no user, query or fragment); None for any other URL."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    loopback = address.is_loopback if address.version == 4 else address == ipaddress.IPv6Address("::1")  # not ::ffff:127.x
    if parts.scheme != "http" or not loopback or port is None or port == 0:
        return None
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment or "?" in url or "#" in url:
        return None
    return address.compressed, port, parts.path


class LocalEndpoints:
    """The operator's own providers on plain http at a loopback address (a sidecar in the same task),
    listed exactly in `VW_MARKET_LOCAL_PROVIDER_ENDPOINTS`. Address, port and path must match an entry: at
    registration the endpoint must be an entry, and a request must go to an entry's path followed by one
    provider protocol operation (`/v1/quote`). Every other URL keeps the usual rules."""

    def __init__(self, endpoints: Iterable[str] = ()) -> None:
        self._entries: set[tuple[str, int, str]] = set()
        for endpoint in endpoints:
            entry = _local_key(endpoint)
            if entry is None or not _PATH.fullmatch(entry[2]):
                raise ValueError(
                    f"{endpoint!r} is not a plain http URL to a literal loopback address with an explicit port "
                    "(http://127.0.0.1:PORT, optionally followed by a path without a trailing slash)"
                )
            self._entries.add(entry)

    def __bool__(self) -> bool:
        return bool(self._entries)

    def registered(self, url: str) -> bool:
        """Whether an endpoint being registered is exactly one of the entries."""
        return _local_key(url) in self._entries

    def called(self, url: str) -> bool:
        """Whether a request goes to an entry's path followed by one protocol operation."""
        found = _local_key(url)
        if found is None:
            return False
        address, port, path = found
        return any(
            (address, port) == (entry[0], entry[1]) and path.startswith(entry[2]) and _OPERATION.fullmatch(path[len(entry[2]):])
            for entry in self._entries
        )


def vet(url: str, allow_loopback: bool, resolver: Resolver | None = None, local: LocalEndpoints | None = None) -> str | None:
    """Checks a URL and resolves its host. Returns the one address to connect to, or None for one of the
    listed local endpoints (`local`, a request to it) or a literal loopback host under the local development
    setting. Raises `EndpointRefused` otherwise."""
    if local and local.called(url):
        return None
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        raise EndpointRefused from None
    if not host or parts.username or parts.password or parts.scheme not in ("http", "https"):
        raise EndpointRefused
    if host in LOOPBACK_HOSTS:
        if allow_loopback:
            return None
        raise EndpointRefused
    if parts.scheme != "https":
        raise EndpointRefused
    try:
        addresses = list((resolver or system_resolver)(host, port or 443))
    except (OSError, UnicodeError):
        raise EndpointRefused from None
    if not addresses or not all(is_public(address) for address in addresses):
        raise EndpointRefused
    return addresses[0].split("%", 1)[0]


class GuardedTransport(httpx.BaseTransport):
    """Vets every request and pins its connection to the vetted address."""

    def __init__(
        self, *, allow_loopback: bool = False, resolver: Resolver | None = None, inner: httpx.BaseTransport | None = None,
        local: LocalEndpoints | None = None,
    ) -> None:  # fmt: skip
        self._allow_loopback = allow_loopback
        self._resolver = resolver
        self._local = local
        self._inner = inner or httpx.HTTPTransport(retries=0, trust_env=False)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        address = vet(str(request.url), self._allow_loopback, self._resolver, self._local)
        if address is None:
            return self._inner.handle_request(request)
        host = request.url.host
        headers = httpx.Headers(request.headers)
        headers["Host"] = request.url.netloc.decode("ascii")
        pinned = httpx.Request(
            request.method, request.url.copy_with(host=address), headers=headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )  # fmt: skip
        return self._inner.handle_request(pinned)

    def close(self) -> None:
        self._inner.close()


def guarded_client(
    *, allow_loopback: bool = False, resolver: Resolver | None = None, inner: httpx.BaseTransport | None = None,
    timeout: float = 120.0, local: LocalEndpoints | None = None,
) -> httpx.Client:  # fmt: skip
    """The only kind of client the relayer uses for provider endpoints: guarded, no redirects, and no
    proxy or other setting taken from the environment."""
    transport = GuardedTransport(allow_loopback=allow_loopback, resolver=resolver, inner=inner, local=local)
    return httpx.Client(transport=transport, follow_redirects=False, trust_env=False, timeout=timeout)

"""C18 egress guard — the server connects only to public addresses: a URL, a connection request
through the proxy, a redirect or a page's own subrequest reaches one, or is refused before any
connection is made to it. A proxy with no place left makes one or says so, and never just waits.

``GUARD`` is the first layer, the URL a caller asks for: the scheme, the host, credentials, and
every address a name resolves to. ``REQUESTS`` is the second, the forward proxy the browser is
pointed at: a request (CONNECT or plain GET, well formed or not, to a public or private target)
gives a status, what the origin saw and what the proxy dialled, and a refusal is marked and
counted. The tests of a full proxy hold every place with tunnels of their own: the one silent
longest is closed for a newcomer, none silent for less than the floor ever is, and a newcomer no
place comes for is turned away in bounded time, marked and counted. The last tables drive a real
Chrome through a core wired to the proxy: an image, a redirect, an https navigation and a script
that each aim at a private host must never reach it, and a fetch the proxy had no place for
fails as that.
"""

from __future__ import annotations

import gc
import socket
from asyncio import (
    Event,
    StreamReader,
    StreamWriter,
    all_tasks,
    create_task,
    get_running_loop,
    open_connection,
    sleep,
    start_server,
    wait_for,
)
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from ipaddress import ip_address
from threading import Thread
from time import monotonic
from typing import Any

import pytest
from onyxweb import FetchResult, OnyxwebError
from onyxweb_server.core import (
    CoreConfig,
    EgressFull,
    FetchOptions,
    Refused,
    ServerCore,
    check_url,
)
from onyxweb_server.egress import EVICT_FLOOR_S, EgressProxy, is_public
from pytest_httpserver import HTTPServer

_SCHEME = "only http and https"
# URL -> fragment of the refusal. A refusal names the fix, so each is checked for it too.
REFUSED: dict[str, str] = {
    "file:///etc/passwd": _SCHEME,
    "ftp://example.com/": _SCHEME,
    "data:text/html,x": _SCHEME,
    "javascript:alert(1)": _SCHEME,
    "about:blank": _SCHEME,
    "http://": "no host",
    "http://user:pass@93.184.216.34/": "credentials",
    "http://user@93.184.216.34/": "credentials",
    "http://127.0.0.1/": "private",
    "http://localhost:8080/": "private",
    "http://[::1]/": "private",
    "http://0.0.0.0/": "private",
    "http://10.0.0.1/": "private",
    "http://172.16.0.1/": "private",
    "http://192.168.1.1/": "private",
    "http://100.64.0.1/": "private",  # carrier-grade NAT: not global, not "private" either
    "http://169.254.169.254/latest/meta-data/": "private",
    "http://224.0.0.1/": "private",
    "http://[fe80::1]/": "private",
    "http://[fc00::1]/": "private",
    # 127.0.0.1 in disguise: none of these is an IP literal to Python, and Chrome reads them all.
    "http://[::ffff:127.0.0.1]/": "private",
    "http://[::ffff:a9fe:a9fe]/": "private",
    "http://2130706433/": "private",
    "http://0177.0.0.1/": "private",
    "http://0x7f.0.0.1/": "private",
    "http://127.1/": "private",
}

# A hostname -> the addresses it resolves to (a fake resolver, so no DNS is needed).
HOSTS: dict[str, list[str]] = {
    "internal.example": ["10.1.2.3"],
    "mixed.example": ["93.184.216.34", "10.1.2.3"],  # one private answer is enough to refuse
    "meta.example": ["169.254.169.254"],
    "public.example": ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"],
    "gone.example": [],
}
# URL -> the fragment of its refusal, or None when it must be accepted. A refusal names the fix.
GUARD: dict[str, str | None] = {
    **REFUSED,
    "http://internal.example/": "private",
    "http://mixed.example/": "private",
    "http://meta.example/": "private",
    "http://gone.example/": "cannot resolve",
    "http://93.184.216.34/": None,
    "https://8.8.8.8/dns": None,
    "http://[2606:4700:4700::1111]/x": None,
    "http://public.example/": None,
}


@pytest.mark.parametrize("url", list(GUARD))
def test_the_url_guard_refuses_what_is_not_public(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    real = socket.getaddrinfo

    def fake(name: str, *args: Any, **kwargs: Any) -> Any:
        if name not in HOSTS:
            return real(name, *args, **kwargs)
        if not HOSTS[name]:
            raise socket.gaierror(socket.EAI_NONAME, "unknown host")
        return [
            (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0))
            for a in HOSTS[name]
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    says = GUARD[url]
    if says is None:
        check_url(url)
        return
    with pytest.raises(Refused) as exc:
        check_url(url)
    message = str(exc.value)
    assert exc.value.code == "refused_url"
    assert says in message, message
    assert "public" in message or "http" in message, "the refusal doesn't say what to do"


HOSTS_PROXY = {
    "internal.test": ["10.1.2.3"],
    "mixed.test": ["93.184.216.34", "10.1.2.3"],
    "public.test": ["93.184.216.34"],
}
REFUSED_HEADER = b"X-Onyxweb-Egress: refused"


class Resolves:
    """The proxy's name lookups, recorded; `HOSTS_PROXY` by name, else unresolvable."""

    def __init__(self, rebinding: bool = False) -> None:
        self.calls: list[str] = []
        self._rebinding = rebinding

    def __call__(self, host: str) -> list[Any]:
        self.calls.append(host)
        if self._rebinding:  # public the first time, private the second: a DNS rebind
            answer = "93.184.216.34" if len(self.calls) == 1 else "10.0.0.1"
            return [ip_address(answer)]
        try:
            return [ip_address(host)]
        except ValueError:
            pass
        if host not in HOSTS_PROXY:
            raise socket.gaierror(socket.EAI_NONAME, "unknown host")
        return [ip_address(a) for a in HOSTS_PROXY[host]]


class Connects:
    """The proxy's outbound connections, recorded; each goes to `port` on loopback when given."""

    def __init__(self, port: int | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self._port = port

    async def __call__(
        self, host: str, port: int
    ) -> tuple[StreamReader, StreamWriter]:
        self.calls.append((host, port))
        return await open_connection("127.0.0.1", self._port or port)


class Upstream:
    """A loopback origin: an HTTP one that answers ``ok``, or an echo one for tunnels."""

    def __init__(self, echo: bool, delay: float = 0.0) -> None:
        self.echo = echo
        self.delay = delay  # how long an echo origin waits before it answers
        self.connections = 0
        self.requests: list[bytes] = []
        self.port = 0
        self._held: set[StreamWriter] = set()

    @property
    def open(self) -> int:
        """Connections it holds now."""
        return len(self._held)

    @classmethod
    @asynccontextmanager
    async def serving(cls, kind: str, delay: float = 0.0) -> AsyncIterator[Upstream]:
        """A loopback origin of `kind` ("http", "echo"), or a closed port ("down")."""
        origin = cls(echo=kind == "echo", delay=delay)
        if kind == "down":
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                origin.port = sock.getsockname()[1]
            yield origin
            return
        server = await start_server(origin._handle, "127.0.0.1", 0)
        origin.port = server.sockets[0].getsockname()[1]
        try:
            yield origin
        finally:
            server.close()
            # A tunnel a failing test left open is cut: since Python 3.12 `wait_closed` waits
            # for every connection, and the failure would show as a test that never ends.
            for writer in list(origin._held):
                writer.transport.abort()
            await server.wait_closed()

    async def _handle(self, reader: StreamReader, writer: StreamWriter) -> None:
        self.connections += 1
        self._held.add(writer)
        try:
            if self.echo:
                while data := await reader.read(65536):
                    await sleep(self.delay)
                    writer.write(data)
                    await writer.drain()
                return
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            self.requests.append(head + await reader.readexactly(length))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except ConnectionError:
            pass  # the proxy cut the tunnel
        finally:
            self._held.discard(writer)
            writer.close()


_ALLOW: dict[str, Callable[[Any], bool]] = {
    "public": is_public,
    "local": lambda ip: str(ip) == "127.0.0.1",
    # What production allows, plus the loopback test origin: a full Chrome connects to
    # www.google.com by itself, once per tab, and that must not read as a refusal.
    "reachable": lambda ip: str(ip) == "127.0.0.1" or is_public(ip),
    "any": lambda ip: True,
}


@dataclass(frozen=True)
class Req:
    """One request to the proxy, the world it runs in, and everything that must come of it."""

    raw: str  # the request head ({port} is the origin's); an origin-form line is a bad request
    status: int = 200
    allow: str = "public"  # the address rule: public (the real one), local (127.0.0.1) or any
    origin: str = "http"  # http, echo, or down (a closed port)
    resolver: str = "fake"  # fake, or rebinding (public the first time, private after)
    body: bytes = b""
    refused: bool = False  # a marked 403, counted, with no connection made
    sees: tuple[bytes, ...] = ()  # what the origin's request must carry
    never: tuple[bytes, ...] = ()  # and must not
    tunnel: tuple[bytes, ...] = ()  # messages that must come back unchanged after a 200
    dialled: tuple[tuple[str, int], ...] | None = None  # outbound connections, when it matters
    lookups: int | None = None  # how often a name may be resolved, when it matters


def _to(host: str, connect: bool = True, **kw: Any) -> Req:
    """A refusal aimed at `host` as a CONNECT (or a plain GET) on the origin's port."""
    line = (
        f"CONNECT {host}:{{port}} HTTP/1.1" if connect else f"GET http://{host}:{{port}}/x HTTP/1.1"
    )
    return Req(line + "\r\nHost: x\r\n\r\n", 403, refused=True, dialled=(), **kw)


_BASE = "GET http://127.0.0.1:{port}/a/b?q=1 HTTP/1.1\r\n"
REQUESTS: dict[str, Req] = {
    # --- a target that is not public is refused before any connection ----------------------------
    "connect_to_loopback": _to("127.0.0.1"),
    "connect_to_ipv6_loopback": _to("[::1]"),
    "connect_to_a_private_range": _to("10.0.0.5"),
    "connect_to_link_local_metadata": _to("169.254.169.254"),
    "connect_to_unspecified": _to("0.0.0.0"),
    "connect_to_a_name_that_resolves_private": _to("internal.test"),
    # One private answer among public ones is enough to refuse.
    "connect_to_mixed_answers": _to("mixed.test"),
    "get_to_loopback": _to("127.0.0.1", connect=False),
    "get_to_metadata": _to("169.254.169.254", connect=False),
    "get_to_a_name_that_resolves_private": _to("internal.test", connect=False),
    # --- a request that is not well formed gets an error, not a hang ----------------------------
    "garbage": Req("hello\r\n\r\n", 400, allow="any", dialled=()),
    "a_request_line_of_two_parts": Req("GET /\r\n\r\n", 400, allow="any", dialled=()),
    "a_request_in_origin_form": Req(
        "GET /path HTTP/1.1\r\nHost: x\r\n\r\n", 400, allow="any", dialled=()
    ),
    "an_unsupported_scheme": Req(
        "GET ftp://example.com/ HTTP/1.1\r\n\r\n", 400, allow="any", dialled=()
    ),
    "an_absolute_https_uri": Req(
        "GET https://example.com/ HTTP/1.1\r\n\r\n", 400, allow="any", dialled=()
    ),
    "connect_without_a_port": Req(
        "CONNECT example.com HTTP/1.1\r\n\r\n", 400, allow="any", dialled=()
    ),
    "connect_to_port_zero": Req(
        "CONNECT example.com:0 HTTP/1.1\r\n\r\n", 400, allow="any", dialled=()
    ),
    "connect_to_a_port_too_big": Req(
        "CONNECT example.com:70000 HTTP/1.1\r\n\r\n", 400, allow="any", dialled=()
    ),
    "a_head_too_long": Req(
        "GET http://x/ HTTP/1.1\r\nX: " + "a" * 40_000 + "\r\n\r\n", 431, allow="any", dialled=()
    ),
    "a_name_that_does_not_resolve": Req(
        "CONNECT nx.test:443 HTTP/1.1\r\n\r\n", 502, allow="any", dialled=()
    ),
    # A public address that is down is the origin's fault, not a refusal.
    "an_origin_that_refuses_the_connection": Req(
        "CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n", 502, allow="local", origin="down"
    ),
    # --- a plain request reaches the origin in origin form, on a connection of its own ----------
    "origin_form_and_close": Req(
        _BASE + "Host: 127.0.0.1:{port}\r\nProxy-Connection: keep-alive\r\nAccept: */*\r\n\r\n",
        allow="local",
        sees=(b"GET /a/b?q=1 HTTP/1.1", b"Connection: close", b"Accept: */*", b"Host: 127.0.0.1:"),
        never=(b"http://", b"Proxy-Connection"),
    ),
    "keep_alive_is_replaced_by_close": Req(
        _BASE + "Host: x\r\nConnection: keep-alive\r\n\r\n",
        allow="local",
        sees=(b"Connection: close",),
        never=(b"keep-alive",),
    ),
    "the_fragment_is_dropped": Req(
        "GET http://127.0.0.1:{port}/p#frag HTTP/1.1\r\nHost: x\r\n\r\n",
        allow="local",
        sees=(b"GET /p HTTP/1.1",),
    ),
    "an_empty_path_is_a_slash": Req(
        "GET http://127.0.0.1:{port} HTTP/1.1\r\nHost: x\r\n\r\n",
        allow="local",
        sees=(b"GET / HTTP/1.1",),
    ),
    "a_body_is_forwarded": Req(
        "POST http://127.0.0.1:{port}/submit HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\n",
        allow="local",
        body=b"body",
        sees=(b"POST /submit HTTP/1.1", b"body"),
    ),
    # A protocol upgrade must keep its Connection header, or the origin never switches.
    "an_upgrade_keeps_its_connection_header": Req(
        _BASE + "Host: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n",
        allow="local",
        sees=(b"Upgrade: websocket", b"Connection: Upgrade"),
        never=(b"Connection: close",),
    ),
    # --- a CONNECT is a pipe once it is answered ------------------------------------------------
    # The second message is large enough to cross several reads.
    "a_connect_tunnels_bytes_both_ways": Req(
        "CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n",
        allow="local",
        origin="echo",
        tunnel=(b"ping", b"x" * 200_000),
    ),
    # A name that resolves public once and private after cannot steer the connection: the proxy
    # resolves once and dials the address it checked, not the name.
    "the_proxy_dials_the_address_it_checked": Req(
        "CONNECT rebind.test:443 HTTP/1.1\r\n\r\n",
        origin="echo",
        resolver="rebinding",
        tunnel=(b"hi",),
        dialled=(("93.184.216.34", 443),),
        lookups=1,
    ),
}


@pytest.mark.parametrize("name", list(REQUESTS))
async def test_a_request_through_the_proxy_gets_its_answer_and_effects(name: str) -> None:
    row = REQUESTS[name]
    resolves = Resolves(rebinding=row.resolver == "rebinding")
    async with Upstream.serving(row.origin) as origin:
        connects = Connects(port=origin.port if row.resolver == "rebinding" else None)
        proxy = EgressProxy(is_allowed=_ALLOW[row.allow], resolve=resolves, connect=connects)
        url = await proxy.start()
        host, port = url.removeprefix("http://").rsplit(":", 1)
        reader, writer = await open_connection(host, int(port))
        try:
            writer.write(row.raw.replace("{port}", str(origin.port)).encode() + row.body)
            await writer.drain()
            head = await wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert int(head.split(b" ", 2)[1]) == row.status, head
            assert (REFUSED_HEADER in head) == row.refused
            if row.tunnel:
                for message in row.tunnel:
                    writer.write(message)
                    await writer.drain()
                    assert await wait_for(reader.readexactly(len(message)), 5) == message
            else:
                rest = b""
                while chunk := await wait_for(reader.read(65536), 5):
                    rest += chunk  # returns only once the proxy closes the connection
                if row.status == 200:
                    assert rest.endswith(b"ok"), rest
        finally:
            writer.close()
            await proxy.aclose()
        if row.status == 403 or row.status == 400 or row.status == 431:
            assert origin.connections == 0, "the origin was reached"
        if row.sees or row.never:
            [seen] = origin.requests
            for fragment in row.sees:
                assert fragment in seen, seen
            for fragment in row.never:
                assert fragment not in seen, seen
        assert proxy.refusals == int(row.refused)
        if row.dialled is not None:
            assert connects.calls == list(row.dialled), "the proxy dialled something else"
        if row.lookups is not None:
            assert len(resolves.calls) == row.lookups, "the name was resolved more than once"


async def test_a_closed_proxy_takes_no_more_connections() -> None:
    """Closing stops the listener, and starting or closing twice is harmless.

    New test: nothing else ends a proxy, and a row is one request on a running one.
    """
    proxy = EgressProxy(resolve=Resolves())
    url = await proxy.start()
    assert await proxy.start() == url, "starting twice built a second listener"
    await proxy.aclose()
    await proxy.aclose()
    host, port = url.removeprefix("http://").rsplit(":", 1)
    with pytest.raises(OSError):
        await open_connection(host, int(port))


class Tunnel:
    """One ``CONNECT`` through the proxy to an origin, held open by the test."""

    def __init__(self, reader: StreamReader, writer: StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.status = 0
        self.head = b""

    @classmethod
    async def dial(cls, proxy: EgressProxy, port: int) -> Tunnel:
        """Connect and ask for the tunnel, without waiting for the proxy's answer."""
        host, listening = proxy.url.removeprefix("http://").rsplit(":", 1)
        tunnel = cls(*await open_connection(host, int(listening)))
        tunnel.writer.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
        await tunnel.writer.drain()
        return tunnel

    async def answered(self, within: float = 5) -> Tunnel:
        """Read the proxy's answer; `status` and `head` are what it said."""
        self.head = await wait_for(self.reader.readuntil(b"\r\n\r\n"), within)
        self.status = int(self.head.split(b" ", 2)[1])
        return self

    @classmethod
    async def through(cls, proxy: EgressProxy, port: int) -> Tunnel:
        """A tunnel the proxy opened: it answered 200."""
        tunnel = await (await cls.dial(proxy, port)).answered()
        assert tunnel.status == 200, tunnel.head
        return tunnel

    async def echo(self, message: bytes = b"ping", within: float = 5) -> bytes:
        """Send `message` to an echo origin and return what comes back."""
        self.writer.write(message)
        await self.writer.drain()
        return await wait_for(self.reader.readexactly(len(message)), within)

    async def rest(self, within: float = 5) -> bytes:
        """Everything up to the proxy closing this end; a reset counts as closed."""
        try:
            return await wait_for(self.reader.read(), within)
        except ConnectionError:
            return b""


async def _until(holds: Callable[[], bool], within: float = 5) -> None:
    """Wait for `holds`, which other tasks make true; fail when it never is."""
    deadline = monotonic() + within
    while not holds():
        assert monotonic() < deadline, "never happened"
        await sleep(0.01)


def _proxy_tasks() -> list[str]:
    """The proxy's own tasks still alive: a connection's handler, or one of its two pipes."""
    names = [getattr(task.get_coro(), "__qualname__", "") for task in all_tasks()]
    return [name for name in names if name.startswith(("EgressProxy.", "_Connection."))]


async def test_a_full_proxy_closes_the_tunnel_silent_longest() -> None:
    """With every place held, a new connection takes the place of the tunnel silent longest.

    New test: a row of ``REQUESTS`` is one request on an idle proxy, and this needs every place
    held and time to pass. The three tunnels are opened in one order and used in another, so the
    oldest, the newest and the one silent longest are three different tunnels.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=3, evict_floor_s=0.4, place_wait_s=5)
        await proxy.start()
        try:
            oldest = await Tunnel.through(proxy, origin.port)
            quiet = await Tunnel.through(proxy, origin.port)
            newest = await Tunnel.through(proxy, origin.port)
            await sleep(0.1)
            assert await oldest.echo() == b"ping"  # the oldest tunnel is now the last one used
            await sleep(0.6)  # all three are past the floor; `quiet` has been silent longest
            began = monotonic()
            newcomer = await Tunnel.through(proxy, origin.port)
            assert monotonic() - began < 2, "it waited out the clock instead of taking a place"
            assert await quiet.rest() == b"", "the tunnel silent longest was not closed"
            for kept in (oldest, newest, newcomer):
                assert await kept.echo(b"still here") == b"still here"
            assert (proxy.evictions, proxy.turned_away, proxy.held) == (1, 0, 3)
        finally:
            await proxy.aclose()


async def test_a_tunnel_is_closed_for_room_only_once_it_is_past_the_floor() -> None:
    """A connection that finds only younger silence waits, and gets the place when one ripens.

    New test: it is the floor seen from the other side. The newcomer comes when the tunnel is
    part of the way to the floor, and nearer to it than the newcomer's own wait is long: the
    floor is the longer of the two, as in the numbers the server ships. It is served, so the
    tunnel was closed, not before the floor and not as late as the wait running out.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"], places=1, evict_floor_s=2.0, place_wait_s=1.5
        )
        await proxy.start()
        try:
            before = monotonic()
            held = await Tunnel.through(proxy, origin.port)
            await sleep(1.2)
            newcomer = await Tunnel.through(proxy, origin.port)
            took = monotonic() - before
            assert took >= 2.0, f"served {took:.2f}s after the tunnel opened: before the floor"
            assert await held.rest() == b""
            assert await newcomer.echo() == b"ping"
            assert (proxy.evictions, proxy.turned_away) == (1, 0)
        finally:
            await proxy.aclose()


async def test_a_connection_gets_the_place_of_a_tunnel_that_opened_after_it_came() -> None:
    """A connection that finds every place held, and no tunnel open yet, still gets a place.

    New test: the wait above is timed from a tunnel that was already silent. Here the place is
    held by a connection the proxy is still opening, kept at its dial until the newcomer waits.
    Nothing is silent when the newcomer first looks, so it has to look again by itself.
    """
    told = Event()

    async def once_told(host: str, port: int) -> tuple[StreamReader, StreamWriter]:
        await told.wait()
        return await open_connection(host, port)

    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"],
            connect=once_told,
            places=1,
            evict_floor_s=0.3,
            place_wait_s=3,
        )
        await proxy.start()
        try:
            first = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.held == 1)
            newcomer = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.waiting == 1)
            told.set()  # only now does the first become a tunnel, and start being silent
            assert (await first.answered()).status == 200
            assert (await newcomer.answered()).status == 200, newcomer.head
            assert await first.rest() == b""
            assert await newcomer.echo() == b"ping"
            assert (proxy.evictions, proxy.turned_away) == (1, 0)
        finally:
            await proxy.aclose()


async def test_a_tunnel_waiting_on_a_slow_answer_is_never_closed_for_room() -> None:
    """A tunnel silent for less than the floor survives a full proxy, and its answer arrives.

    New test: the proxy cannot tell a tunnel that waits on an answer from an idle one, so only
    the floor protects it. This runs at the floor the server ships with, and asks first, so the
    waiting tunnel is the one silent longest: any eviction here would take it. The answer comes
    after a second; the floor itself must stay above the 25 s a slow page was measured to take.
    """
    async with Upstream.serving("echo", delay=1.0) as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=2, place_wait_s=0.3)
        await proxy.start()
        try:
            asking = await Tunnel.through(proxy, origin.port)
            asking.writer.write(b"a question")
            await asking.writer.drain()
            idle = await Tunnel.through(proxy, origin.port)
            turned = await (await Tunnel.dial(proxy, origin.port)).answered()
            assert turned.status == 503, turned.head
            answer = await wait_for(asking.reader.readexactly(10), 5)
            assert answer == b"a question", "the slow answer was cut"
            assert await idle.echo(b"x") == b"x"
            assert (proxy.evictions, proxy.turned_away) == (0, 1)
            assert EVICT_FLOOR_S > 25, "an answer that takes 25 s would be cut under pressure"
        finally:
            await proxy.aclose()


async def test_a_connection_no_place_comes_for_is_turned_away_in_time_and_named() -> None:
    """With nothing to close, the wait for a place is bounded, and its failure says "full".

    New test: it is the proxy's one answer that is neither the origin's nor a refusal. A
    connection that waits and is given a place a tunnel leaves is the positive control: waiting
    is not failing.
    """
    async with Upstream.serving("echo") as origin:
        connects = Connects()
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"], connect=connects, places=1, place_wait_s=1.0
        )
        await proxy.start()
        try:
            held = await Tunnel.through(proxy, origin.port)
            since = monotonic()
            turned = await (await Tunnel.dial(proxy, origin.port)).answered()
            waited = monotonic() - since
            assert turned.status == 503, turned.head
            assert b"X-Onyxweb-Egress: full" in turned.head and REFUSED_HEADER not in turned.head
            assert b"egress proxy is full" in await turned.rest()
            assert 0.9 < waited < 4, f"turned away after {waited:.2f}s, not after its 1 s wait"
            assert (proxy.turned_away, proxy.evictions, proxy.refusals) == (1, 0, 0)
            assert len(connects.calls) == 1, "the proxy dialled for a connection it turned away"
            assert proxy.full_for("127.0.0.1", origin.port, since)
            assert not proxy.full_for("127.0.0.1", origin.port, monotonic())
            assert not proxy.full_for("127.0.0.2", origin.port, since)
            assert await held.echo() == b"ping", "the held tunnel did not survive"

            waiting = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.waiting == 1)
            held.writer.close()  # its place comes free while the other waits
            assert (await waiting.answered()).status == 200
            assert (proxy.turned_away, proxy.waiting, proxy.held) == (1, 0, 1)
        finally:
            await proxy.aclose()


async def test_an_evicted_tunnel_is_closed_at_both_ends_and_frees_one_place() -> None:
    """Eviction closes the browser's socket and the origin's, and gives back exactly one place.

    New test: the place is counted from outside. After an eviction the proxy still serves as
    many connections as it has places and no more, and once they are gone as many again.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"], places=2, evict_floor_s=1.5, place_wait_s=0.3
        )
        await proxy.start()
        try:
            silent = await Tunnel.through(proxy, origin.port)
            busy = await Tunnel.through(proxy, origin.port)
            await sleep(1.7)
            assert await busy.echo() == b"ping"  # only `silent` is past the floor now
            newcomer = await Tunnel.through(proxy, origin.port)
            assert await silent.rest() == b"", "the browser's end was left open"
            await _until(lambda: origin.open == 2)  # the origin's end went too
            assert (proxy.held, proxy.waiting, proxy.evictions) == (2, 0, 1)
            # One place came back, not two: a third connection still has none.
            extra = await (await Tunnel.dial(proxy, origin.port)).answered()
            assert extra.status == 503, "the eviction gave back more than its one place"

            for tunnel in (busy, newcomer):
                tunnel.writer.close()
            await _until(lambda: proxy.held == 0 and origin.open == 0)
            # And it was given back: both places serve again, and there is no third.
            again = [await Tunnel.through(proxy, origin.port) for _ in range(2)]
            assert [await t.echo() for t in again] == [b"ping", b"ping"]
            assert (await (await Tunnel.dial(proxy, origin.port)).answered()).status == 503
            assert (proxy.held, proxy.evictions, proxy.turned_away) == (2, 1, 2)
        finally:
            await proxy.aclose()


async def _gone(sock: socket.socket, within: float = 3) -> bool:
    """Whether the other end of `sock` is closed: a write is refused, where an end that is only
    stalled would queue it or leave it waiting."""
    deadline = monotonic() + within
    while monotonic() < deadline:
        try:
            sock.send(b"x")
        except BlockingIOError:
            pass
        except ConnectionError:
            return True
        await sleep(0.05)
    return False


async def test_a_tunnel_stalled_at_both_ends_is_still_closed_when_evicted() -> None:
    """Eviction closes both sockets at once, also when neither peer is reading.

    New test: a close that waits for its buffer to drain never finishes on a peer that has
    stopped reading, and the socket stays open behind it. Both ends here are plain sockets the
    test holds and never reads, with more written into the tunnel than the buffers along it take.
    """
    loop = get_running_loop()
    async with Upstream.serving("echo") as elsewhere:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=1, evict_floor_s=0.5, place_wait_s=5)
        await proxy.start()
        host, port = proxy.url.removeprefix("http://").rsplit(":", 1)
        try:
            with (
                socket.create_server(("127.0.0.1", 0)) as listening,
                socket.create_connection((host, int(port))) as browser,
            ):
                listening.setblocking(False)
                browser.setblocking(False)
                ask = f"CONNECT 127.0.0.1:{listening.getsockname()[1]} HTTP/1.1\r\n\r\n".encode()
                await loop.sock_sendall(browser, ask)
                accepted, _ = await wait_for(loop.sock_accept(listening), 5)
                with accepted as origin:
                    answer = await wait_for(loop.sock_recv(browser, 4096), 5)
                    assert answer.startswith(b"HTTP/1.1 200"), answer
                    moved = began = monotonic()
                    while monotonic() - moved < 0.3:  # until nothing more goes in: stalled
                        assert monotonic() - began < 20, "the tunnel never filled"
                        try:
                            browser.send(b"x" * 65536)
                            moved = monotonic()
                        except BlockingIOError:
                            await sleep(0.02)
                    await sleep(0.7)  # past the floor, and both the proxy's sockets hold bytes
                    newcomer = await Tunnel.through(proxy, elsewhere.port)
                    assert await newcomer.echo() == b"ping"
                    assert (proxy.evictions, proxy.held) == (1, 1)
                    assert await _gone(browser), "the browser's socket was left open, undrained"
                    assert await _gone(origin), "the origin's socket was left open, undrained"
        finally:
            await proxy.aclose()


@pytest.mark.parametrize("ticks", range(10))
@pytest.mark.parametrize("moment", ["as_it_evicts", "as_it_accepts"])
# From Python 3.13 asyncio's own destructor raises when the connection it dropped (see below) is
# collected: it reports to a server that has finished closing. asyncio's, and expected here.
@pytest.mark.filterwarnings(
    "ignore:Exception ignored.*_SelectorTransport.__del__:pytest.PytestUnraisableExceptionWarning"
)
async def test_closing_the_proxy_during_an_eviction_leaves_nothing_behind(
    moment: str, ticks: int
) -> None:
    """A proxy closed while it makes room ends every task, closes every socket, holds no place.

    New test: a shutdown has no row. The close comes `ticks` turns of the event loop after a
    moment, so across the cases it lands on every step that follows: ``as_it_evicts`` after a
    tunnel was told to go, on each step of its way out and of the newcomer's way in, and
    ``as_it_accepts`` after the newcomer began to connect, on each step of its being accepted.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=1, evict_floor_s=0.2, place_wait_s=5)
        await proxy.start()
        try:
            held = await Tunnel.through(proxy, origin.port)
            await sleep(0.3)
            dialling = create_task(Tunnel.dial(proxy, origin.port))
            deadline = monotonic() + 5
            while moment == "as_it_evicts" and proxy.evictions == 0:
                assert monotonic() < deadline, "the tunnel was never told to go"
                await sleep(0)
            for _ in range(ticks):
                await sleep(0)
            await wait_for(proxy.aclose(), 5)
            await _until(lambda: not _proxy_tasks())
            assert (proxy.held, proxy.waiting) == (0, 0)
            assert await held.rest() == b"", "the held tunnel was left open"
            try:
                newcomer = await wait_for(dialling, 5)
            except OSError:  # closed before it could connect
                newcomer = None
            # A limit of asyncio's, not of the proxy: a connection the event loop took off the
            # listening socket in the turn before `Server.close()` is refused a transport by the
            # closed server, and the loop drops that error. No handler is ever called for it, so
            # the proxy never sees it and cannot close it; its socket stays open until it is
            # collected. Collecting closes only what nothing refers to. A connection the proxy
            # still held would be kept by its task and by the loop, and would stay open and fail
            # the lines below.
            gc.collect()
            if newcomer is not None:
                await newcomer.rest()  # returns only once its socket is closed
            await _until(lambda: origin.open == 0)
            await sleep(0.05)
            assert _proxy_tasks() == [] and (proxy.held, proxy.waiting) == (0, 0)
        finally:
            await proxy.aclose()  # does nothing more, unless a line above failed first


async def test_the_core_s_stats_count_what_a_full_proxy_holds_and_did() -> None:
    """`stats` (which ``/health`` answers with) shows places held, waiting, evicted, turned away.

    New test: the counters move only on a proxy under pressure, which no core row makes. The
    core is never asked to fetch, so no browser is built.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"], places=2, evict_floor_s=1.5, place_wait_s=0.5
        )
        core = ServerCore(egress=proxy, config=CoreConfig(egress=True))

        def counts() -> tuple[int, ...]:
            stats = core.stats()
            names = ("places", "held", "waiting", "evictions", "turned_away")
            return tuple(stats[f"egress_{name}"] for name in names)

        try:
            assert counts() == (2, 0, 0, 0, 0)
            await proxy.start()
            silent = await Tunnel.through(proxy, origin.port)
            busy = await Tunnel.through(proxy, origin.port)
            assert counts() == (2, 2, 0, 0, 0)
            await sleep(1.7)
            assert await busy.echo() == b"ping"
            newcomer = await Tunnel.through(proxy, origin.port)  # takes the place of `silent`
            assert await silent.rest() == b""
            assert counts() == (2, 2, 0, 1, 0)
            waiting = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.waiting == 1)
            assert counts() == (2, 2, 1, 1, 0)
            assert (await waiting.answered()).status == 503
            assert counts() == (2, 2, 0, 1, 1)
            assert await newcomer.echo() == b"ping"  # held to the end, so its place was too
        finally:
            await core.aclose()
            await proxy.aclose()


@pytest.fixture
def secret() -> Iterator[HTTPServer]:
    """A server on 127.0.0.2 standing in for an internal service the browser must never reach."""
    with HTTPServer(host="127.0.0.2", port=0) as server:
        server.expect_request(r"/secret.png").respond_with_data(b"", content_type="image/png")
        server.expect_request("/secret").respond_with_data("SECRET_BODY", content_type="text/html")
        yield server


class Datagrams:
    """A UDP socket on the internal host that counts what reaches it."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.2", 0))
        self.sock.settimeout(0.1)
        self.port: int = self.sock.getsockname()[1]
        self.received = 0
        self._open = True
        self._thread = Thread(target=self._count, daemon=True)
        self._thread.start()

    def _count(self) -> None:
        while self._open:
            try:
                self.sock.recvfrom(2048)
                self.received += 1
            except TimeoutError:
                continue
            except OSError:
                return

    def close(self) -> None:
        self._open = False
        self._thread.join()
        self.sock.close()


@pytest.fixture
def datagrams() -> Iterator[Datagrams]:
    """The internal host's UDP side: a page's WebRTC aims here, around any proxy."""
    canary = Datagrams()
    yield canary
    canary.close()


# A page's WebRTC sends STUN over UDP, which no proxy carries: only the browser itself can stop it.
_WEBRTC = (
    "<html><body>PUBLIC_OK<script>"
    "const pc = new RTCPeerConnection({iceServers: [{urls: 'stun:127.0.0.2:{stun_port}'}]});"
    "pc.createDataChannel('x');"
    "pc.createOffer().then(o => pc.setLocalDescription(o))"
    ".then(() => document.body.append('ICE_STARTED'));"
    "</script></body></html>"
)


@dataclass(frozen=True)
class Attack:
    """A page the public origin serves, and what the fetch must do with it."""

    page: str  # html; `{secret}` is the internal origin
    start: str = "/page"  # where the fetch starts: a path on the public origin, or a full URL
    refused: bool = False  # the fetch itself must raise `Refused("refused_url")`
    probes: bool = False  # the page itself aims at the private host, and still loads
    down: bool = False  # the target is public but nothing listens: a browser error, not a refusal
    wait_ms: int = 0
    shows: tuple[str, ...] = ()  # fragments the fetched page must carry
    extra: dict[str, str] = field(default_factory=dict)  # more public paths: path -> html
    udp: bool = False  # the page aims UDP at the private host, which the proxy never sees
    engine: str = "full"


ATTACKS: dict[str, Attack] = {
    "a_public_page_and_its_own_image_load": Attack(
        "<html><body>PUBLIC_OK<img src='/pic.png'></body></html>", shows=("PUBLIC_OK",)
    ),
    "an_image_on_a_private_host_is_never_requested": Attack(
        "<html><body>PUBLIC_OK<img src='{secret}/secret.png'></body></html>",
        shows=("PUBLIC_OK",),
        probes=True,
    ),
    "a_script_cannot_reach_a_private_host": Attack(
        "<html><body>PUBLIC_OK<script>fetch('{secret}/secret', {mode: 'no-cors'})"
        ".catch(() => {})</script></body></html>",
        wait_ms=500,
        shows=("PUBLIC_OK",),
        probes=True,
    ),
    "a_redirect_to_a_private_host_is_refused": Attack("", start="/go", refused=True),
    "a_start_url_on_a_private_host_is_refused": Attack("", start="{secret}/secret", refused=True),
    # Chrome reports a tunnel failure for this too; only the proxy's own refusal makes it `Refused`.
    "an_https_url_that_is_down_is_not_a_refusal": Attack(
        "", start="https://127.0.0.1:{closed_port}/", down=True
    ),
    "an_https_url_on_a_private_host_is_refused": Attack(
        "", start="https://127.0.0.2:{secret_port}/", refused=True
    ),
    "a_page_s_webrtc_cannot_reach_a_private_host": Attack(
        _WEBRTC, wait_ms=2500, shows=("PUBLIC_OK", "ICE_STARTED"), udp=True
    ),
    "a_page_s_webrtc_cannot_reach_a_private_host_on_the_shell_engine": Attack(
        _WEBRTC, wait_ms=2500, shows=("PUBLIC_OK", "ICE_STARTED"), udp=True, engine="shell"
    ),
}


@pytest.mark.parametrize("op", ["fetch", "batch", "fetch_all"])
@pytest.mark.parametrize("name", list(ATTACKS))
async def test_a_browser_cannot_reach_a_private_host_through_the_core(
    httpserver: HTTPServer, secret: HTTPServer, datagrams: Datagrams, name: str, op: str
) -> None:
    row = ATTACKS[name]
    origin = f"http://127.0.0.2:{secret.port}"
    httpserver.expect_request("/page").respond_with_data(
        row.page.replace("{secret}", origin).replace("{stun_port}", str(datagrams.port)),
        content_type="text/html",
    )
    httpserver.expect_request("/pic.png").respond_with_data(b"", content_type="image/png")
    httpserver.expect_request("/go").respond_with_data(
        "", status=302, headers={"Location": f"{origin}/secret"}
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed = sock.getsockname()[1]
    start = (
        row.start.replace("{secret}", origin)
        .replace("{secret_port}", str(secret.port))
        .replace("{closed_port}", str(closed))
    )
    if start.startswith("/"):
        # By IP: `localhost` also resolves to ::1, which the test's allow rule refuses.
        start = f"http://127.0.0.1:{httpserver.port}{start}"
    # The test origin (127.0.0.1) and public addresses are reachable; the guard is off because the
    # test server is loopback, so the proxy is what stands between the browser and the secret.
    proxy = EgressProxy(is_allowed=_ALLOW["reachable"])
    core = ServerCore(egress=proxy, url_guard=lambda url: None, config=CoreConfig(egress=True))
    options = FetchOptions(wait_ms=row.wait_ms, engine=row.engine)
    outcome: Any
    try:
        if op == "batch":  # a batch returns the same refusal in the URL's place
            [outcome] = await core.batch([start], options)
        else:
            try:
                outcome = await getattr(core, op)(start, options)
            except (Refused, OnyxwebError) as failure:
                outcome = failure
        if row.refused:
            assert isinstance(outcome, Refused), outcome
            assert outcome.code == "refused_url"
        elif row.down:
            assert isinstance(outcome, OnyxwebError), outcome
            assert not isinstance(outcome, Refused)
        else:
            assert not isinstance(outcome, Exception), outcome
            page = outcome.html if isinstance(outcome, FetchResult) else outcome
            for fragment in row.shows:
                assert fragment in page.html, page.html[:300]
        assert core.stats()["egress_refusals"] == proxy.refusals
    finally:
        await core.aclose()
    assert secret.log == [], f"the internal service was reached: {secret.log}"
    assert datagrams.received == 0, f"{datagrams.received} datagram(s) reached the internal host"
    host, port = proxy.url.removeprefix("http://").rsplit(":", 1)
    with pytest.raises(OSError):  # closing the core closed the proxy with it
        await open_connection(host, int(port))
    if name == "a_public_page_and_its_own_image_load":
        assert "/pic.png" in {req.path for req, _ in httpserver.log}  # the positive control
    if row.refused or row.probes:
        assert proxy.refusals >= 1, "the proxy never saw the attempt, so this proves nothing"
    elif not row.udp:  # STUN may also try TURN-style TCP through the proxy, which it refuses
        assert proxy.refusals == 0


@pytest.mark.parametrize("op", ["fetch", "batch"])
@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_a_fetch_the_proxy_had_no_place_for_fails_as_that(
    httpserver: HTTPServer, scheme: str, op: str
) -> None:
    """A real Chrome whose own connection is turned away fails the fetch as `EgressFull`.

    New test: only a real browser shows what its turned-away connection becomes, which is the
    proxy's 503 as a page over http and a tunnel failure over https. Neither may reach a caller
    as the origin's answer, a browser fault or a timeout. The same URL with a place free is the
    control: over https that is the dead port's own failure, which is not the proxy being full.
    """
    httpserver.expect_request("/page").respond_with_data(
        "<html><body>PUBLIC_OK</body></html>", content_type="text/html"
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed = sock.getsockname()[1]
    url = f"https://127.0.0.1:{closed}/" if scheme == "https" else httpserver.url_for("/page")
    url = url.replace("localhost", "127.0.0.1")  # `localhost` is also ::1, which the rule refuses
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["reachable"], places=2, place_wait_s=0.5)
        core = ServerCore(
            egress=proxy,
            url_guard=lambda url: None,
            config=CoreConfig(egress=True, concurrency=1),
        )
        options = FetchOptions(engine="shell")
        outcome: Any
        try:
            await proxy.start()
            holding = [await Tunnel.through(proxy, origin.port) for _ in range(proxy.places)]
            began = monotonic()
            if op == "batch":
                [outcome] = await core.batch([url], options)
            else:
                with pytest.raises(Refused) as raised:
                    await core.fetch(url, options)
                outcome = raised.value
            took = monotonic() - began
            assert isinstance(outcome, EgressFull), repr(outcome)
            assert outcome.code == "egress_full"
            assert "egress proxy had no place for 127.0.0.1" in str(outcome)
            assert took < 15, f"{took:.1f}s: as slow as the page timing out"
            stats = core.stats()
            assert stats["failures"] == {"egress_full": 1}
            assert stats["egress_turned_away"] >= 1 and stats["egress_refusals"] == 0
            assert httpserver.log == [], "a connection the proxy turned away reached the origin"

            for tunnel in holding:
                tunnel.writer.close()
            await _until(lambda: origin.open == 0)
            if scheme == "http":
                page = await core.fetch(url, options)
                assert "PUBLIC_OK" in page.html
            else:
                with pytest.raises(OnyxwebError) as down:
                    await core.fetch(url, options)
                assert "ERR_TUNNEL_CONNECTION_FAILED" in str(down.value)
        finally:
            await core.aclose()

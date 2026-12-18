"""C18 egress guard — the server connects only to public addresses.

A URL, a request through the proxy, a redirect or a page's own subrequest reaches a public
address. Any other is refused before a connection is made to it.

The checks, each over a corpus:

- ``GUARD``: a URL a caller asks for is accepted, or refused as stored.

- ``REQUESTS``: a request to the proxy gives its stored outcome, and keeps the refusal rules.

- ``SCENES``: a proxy under pressure gives its stored trace, and never holds more than its places.

- ``STALLS``: a socket that owes bytes to a peer that never reads is closed all the same.

- ``SPELLINGS``: the proxy's verdict on a target holds for that target's every spelling.

- ``SIZINGS``: a core sizes its proxy and its open files as stored.

- ``ATTACKS``: a page a real Chrome fetches never reaches a private host, and ends as stored.

- ``NAMINGS``: a fetch the proxy stopped is named for it, and no other fetch is.

The verdict memory, the shutdown, the flood and the cancelled fetch keep checks of their own.
"""

from __future__ import annotations

import socket
import sys  # as a module: mypy reads a platform check only when spelled `sys.platform`
from asyncio import (
    Event,
    IncompleteReadError,
    StreamReader,
    StreamWriter,
    Task,
    all_tasks,
    create_task,
    gather,
    get_running_loop,
    open_connection,
    # No test orders its own steps by a sleep: those wait on an `Event`. A sleep here lets real
    # time pass, which the floor and the wait are measured in. It also yields 1 turn of the
    # loop, and spaces the looks of a poll that has a deadline.
    sleep,  # noqa: TID251
    start_server,
    timeout,
    wait_for,
)
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import wraps
from gc import collect, disable, enable, isenabled
from ipaddress import IPv4Address, ip_address
from logging import DEBUG, INFO
from re import escape, sub
from threading import Thread, get_ident
from time import monotonic
from tracemalloc import get_traced_memory, start, stop
from typing import Any, Final, Literal, ParamSpec, Self
from urllib.parse import urlsplit

import pytest
from conftest import check_stored
from onyxweb import FetchResult, OnyxwebError, RenderResult
from onyxweb_server.core import (
    CoreConfig,
    EgressFull,
    FetchOptions,
    OpenFileLimit,
    Refused,
    ServerCore,
    check_url,
)
from onyxweb_server.egress import (
    EVICT_FLOOR_S,
    Address,
    EgressProxy,
    Target,
    Verdict,
    Verdicts,
    _Record,  # the record's own seam: which thread lets go of a target
    is_public,
)
from pytest_httpserver import HTTPServer

if sys.platform != "win32":  # Windows has no open-file limit, nor `resource` to read one with
    from resource import RLIM_INFINITY
else:
    RLIM_INFINITY = -1  # a number for the rows to name; a core on Windows reads no limit

_SCHEME = "only http and https"
# URLs a caller may ask for. 127.0.0.1 in disguise is in it too: none of those is an IP literal
# to Python, and Chrome reads them all.
GUARD: Final[tuple[str, ...]] = (
    "file:///etc/passwd",
    "ftp://example.com/",
    "data:text/html,x",
    "javascript:alert(1)",
    "about:blank",
    "http://",
    "http://user:pass@93.184.216.34/",
    "http://user@93.184.216.34/",
    "http://127.0.0.1/",
    "http://localhost:8080/",
    "http://[::1]/",
    "http://0.0.0.0/",
    "http://10.0.0.1/",
    "http://172.16.0.1/",
    "http://192.168.1.1/",
    "http://100.64.0.1/",  # carrier-grade NAT: not global, not "private" either
    "http://169.254.169.254/latest/meta-data/",
    "http://224.0.0.1/",
    "http://[fe80::1]/",
    "http://[fc00::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[::ffff:a9fe:a9fe]/",
    "http://2130706433/",
    "http://0177.0.0.1/",
    "http://0x7f.0.0.1/",
    "http://127.1/",
    "http://internal.example/",
    "http://mixed.example/",
    "http://meta.example/",
    "http://gone.example/",
    "http://93.184.216.34/",
    "https://8.8.8.8/dns",
    "http://[2606:4700:4700::1111]/x",
    "http://public.example/",
)
# A hostname -> the addresses it resolves to (a fake resolver, so no DNS is needed).
HOSTS: Final[dict[str, list[str]]] = {
    "internal.example": ["10.1.2.3"],
    "mixed.example": ["93.184.216.34", "10.1.2.3"],  # 1 private answer is enough to refuse
    "meta.example": ["169.254.169.254"],
    "public.example": ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"],
    "gone.example": [],
}


def _named(url: str) -> str:
    """Give a URL as a stored file's name."""
    return sub(r"\W+", "_", url).strip("_")


def _masked(shown: object, marks: dict[str, str]) -> object:
    """Give `shown` with each value of `marks` written as its name: a port, or no limit.

    A value is masked as a whole number, in a text or as a number of its own.
    """
    if isinstance(shown, str):
        for name, value in marks.items():
            shown = sub(rf"(?<![\w.-]){escape(value)}(?![\w.])", f"{{{name}}}", shown)
        return shown
    if isinstance(shown, int) and not isinstance(shown, bool):
        return next((f"{{{n}}}" for n, v in marks.items() if v == str(shown)), shown)
    if isinstance(shown, dict):
        return {key: _masked(value, marks) for key, value in shown.items()}
    if isinstance(shown, list | tuple):
        return [_masked(value, marks) for value in shown]
    return shown


@pytest.mark.parametrize("url", GUARD, ids=_named)
def test_guard(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """A URL is accepted, or refused with a message that names the fix, as stored."""
    assert len({_named(u) for u in GUARD}) == len(GUARD), "2 URLs share a stored file"
    real = socket.getaddrinfo

    def fake(name: str, *args: Any, **kwargs: Any) -> list[Any]:
        if name not in HOSTS:
            return real(name, *args, **kwargs)
        if not HOSTS[name]:
            raise socket.gaierror(socket.EAI_NONAME, "unknown host")
        return [
            (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0))
            for a in HOSTS[name]
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    try:
        check_url(url)
    except Refused as refusal:
        message = str(refusal)
        assert "public" in message or "http" in message, "the refusal doesn't say what to do"
        # Python 3.13 and later print an IPv4-mapped address dotted, 3.11 in hex (finding 6).
        message = sub(
            r"\(::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})\)",
            lambda m: f"(::ffff:{IPv4Address(int(m[1], 16) << 16 | int(m[2], 16))})",
            message,
        )
        shown: dict[str, Any] = {"refused": refusal.code, "message": message}
    else:
        shown = {"refused": None}
    check_stored("c18", f"guard_{_named(url)}", shown)


HOSTS_PROXY = {
    "internal.test": ["10.1.2.3"],
    "mixed.test": ["93.184.216.34", "10.1.2.3"],
    "public.test": ["93.184.216.34"],
}
REFUSED_HEADER = b"X-Onyxweb-Egress: refused"
QUICK_S: Final = 30  # seconds a test of the proxy alone may take; the slowest takes 4.4 s
BROWSER_S: Final = 120  # seconds a test that launches Chrome may take; its own waits allow 60 s
P = ParamSpec("P")
Test = Callable[P, Awaitable[None]]  # an async test function


def limited_to(seconds: float) -> Callable[[Test[P]], Test[P]]:
    """Give an async test a time limit, so that a hang fails and does not stall the suite."""

    def limit(test: Test[P]) -> Test[P]:
        @wraps(test)
        async def limited(*args: P.args, **kwargs: P.kwargs) -> None:
            async with timeout(seconds):
                await test(*args, **kwargs)

        return limited

    return limit


_OTHER: Final[dict[Verdict, Verdict]] = {"full": "refused", "refused": "full"}  # the other verdict
# A row: a proxy's own floor in seconds, then a core's longest navigation budget in milliseconds.
Floor = tuple[float, int]
# Scaled down from what ships (30 s and 60 000 ms). In both rows the longer of the 2 is 2 s.
FLOORS: Final[dict[str, Floor]] = {
    "a_budget_longer_than_the_proxy_s_floor_raises_it": (0.4, 2000),
    "a_budget_shorter_than_the_proxy_s_floor_leaves_it": (2.0, 400),
}


@dataclass(frozen=True)
class Spelling:
    """What a connection asked the proxy for, and a URL a caller later asks the proxy about."""

    asked: str  # the target on the request line, as a browser spells it
    url: str  # the URL a caller fetched
    # Whether the proxy's verdict on `asked` is its verdict for `url`.
    same: bool = field(default=True, kw_only=True)
    method: Literal["CONNECT", "GET"] = "CONNECT"  # the form of the request


# A browser lower-cases a host, sends a name in punycode, keeps a trailing dot and brackets an
# IPv6 literal. A caller's URL may spell the same host any other way.
SPELLINGS: Final[dict[str, Spelling]] = {
    "the_same_host_and_port": Spelling("example.test:443", "https://example.test/"),
    "whatever_the_path": Spelling("example.test:443", "https://example.test/a/b?c=d#e"),
    "with_the_port_written_out": Spelling("example.test:443", "https://example.test:443/"),
    "in_another_case": Spelling("example.test:443", "https://EXAMPLE.Test/"),
    "with_a_trailing_dot_in_the_url": Spelling("example.test:443", "https://example.test./"),
    "with_a_trailing_dot_from_the_browser": Spelling("example.test.:443", "https://example.test/"),
    "a_name_the_browser_sent_in_punycode": Spelling(
        "xn--bcher-kva.test:443", "https://bücher.test/"
    ),
    "the_same_name_in_capitals_with_a_dot": Spelling(
        "xn--bcher-kva.test.:443", "https://BÜCHER.test./"
    ),
    "a_name_already_in_punycode": Spelling("xn--bcher-kva.test:443", "https://xn--bcher-kva.test/"),
    "an_ipv6_literal": Spelling(
        "[2606:4700:4700::1111]:8443", "https://[2606:4700:4700::1111]:8443/"
    ),
    # A browser sends an IPv6 literal compressed, whatever the URL spelled.
    "an_ipv6_literal_written_out": Spelling(
        "[2606:4700:4700::1111]:8443", "https://[2606:4700:4700:0:0:0:0:1111]:8443/"
    ),
    "a_plain_http_request": Spelling(
        "http://example.test/x", "http://example.test/y", method="GET"
    ),
    "a_plain_http_request_to_a_port": Spelling(
        "http://example.test:8080/x", "http://EXAMPLE.test.:8080/", method="GET"
    ),
    # --- and what is another target ------------------------------------------------------------
    "another_host": Spelling("example.test:443", "https://other.test/", same=False),
    "a_host_under_it": Spelling("www.example.test:443", "https://example.test/", same=False),
    "another_port": Spelling("example.test:443", "https://example.test:8443/", same=False),
    # http://x/ that redirects to https://x/ is port 80 against 443: not the same target.
    "the_same_host_over_the_other_scheme": Spelling(
        "example.test:443", "http://example.test/", same=False
    ),
    "a_url_with_no_host": Spelling("example.test:443", "example.test", same=False),
    "a_url_whose_port_is_no_number": Spelling(
        "example.test:443", "https://example.test:https/", same=False
    ),
    # A browser reads an IPv4 address as a URL parser does, and sends it in full. Short, octal,
    # hex and 1-number forms are all 1.1.1.1 or 1.0.0.1.
    "an_ipv4_literal_in_short_form": Spelling("1.0.0.1:443", "https://1.1/"),
    "an_ipv4_literal_in_octal": Spelling("1.1.1.1:443", "https://1.1.1.01/"),
    "an_ipv4_literal_in_hex": Spelling("1.1.1.1:443", "https://0x1.0x1.0x1.0x1/"),
    "an_ipv4_literal_as_1_number": Spelling("1.1.1.1:443", "https://16843009/"),
    # A name of hex letters is a name: `cafe` is not 0.0.202.254.
    "a_name_of_hex_letters": Spelling("0.0.202.254:443", "https://cafe/", same=False),
    # glibc's `inet_aton` stops at whitespace and would read this as 1.1.1.1; it is no address.
    "an_ipv4_literal_with_text_after_it": Spelling("1.1.1.1:443", "https://1.1.1.1 x/", same=False),
    # The proxy writes the target a request names compressed too.
    "an_ipv6_literal_the_request_wrote_out": Spelling(
        "[2606:4700:4700:0:0:0:0:1111]:8443", "https://[2606:4700:4700::1111]:8443/"
    ),
}


Op = Literal["fetch", "batch", "fetch_all"]  # a core's routes to a page
EVERY_OP: Final[tuple[Op, ...]] = ("fetch", "batch", "fetch_all")


@dataclass(frozen=True)
class Naming:
    """A fetch through a core's proxy, what the proxy does before and meanwhile, and its routes."""

    # A path on the public origin, or ``down``: an https URL nothing serves.
    start: Literal["/page", "/go", "down"] = "/page"
    marked: Verdict | None = None  # the origin copies the proxy's header, with this verdict
    meanwhile: Verdict | None = None  # the proxy gives this verdict to another target meanwhile
    # The origin redirects to another port, over this scheme, with no place left.
    hop: Literal["http", "https"] | None = None
    full: bool = False  # every place is held before the fetch starts, so it finds none
    ops: tuple[Op, ...] = ("fetch", "batch")

    @property
    def steps(self) -> tuple[str, ...]:
        """The `Pressure` methods that make the proxy do what this row says, in order."""
        return (
            *(("refuse",) if self.meanwhile == "refused" else ()),
            *(("fill",) if self.meanwhile == "full" or self.hop else ()),
            *(("turn_away",) if self.meanwhile == "full" else ()),
            *(("queue",) if self.hop else ()),
        )


# The status an origin sends with the header it copies. None is a page with no such header.
_MARKED_STATUS: Final[dict[Verdict | None, int]] = {None: 200, "full": 503, "refused": 403}
NAMINGS: Final[dict[str, Naming]] = {
    # --- an origin cannot give the proxy's verdict ----------------------------------------------
    # The header is a response header, and the proxy relays an origin's headers as they are.
    "a_page_its_origin_marked_full_is_that_page": Naming(marked="full"),
    "a_page_its_origin_marked_refused_is_that_page": Naming(marked="refused"),
    # Nor when the proxy really did give that verdict in this time, to another target.
    "a_page_marked_full_while_another_target_is_turned_away": Naming(
        marked="full", meanwhile="full"
    ),
    "a_page_marked_refused_while_another_target_is_refused": Naming(
        marked="refused", meanwhile="refused"
    ),
    # --- nor is a fetch named for what the proxy did to another one -----------------------------
    # A host that is down fails its tunnel the way a tunnel the proxy stops does. Only the
    # proxy's own account of this fetch's host tells them apart.
    "a_host_that_is_down_while_another_target_is_turned_away": Naming(
        start="down", meanwhile="full"
    ),
    "a_host_that_is_down_while_another_target_is_refused": Naming(
        start="down", meanwhile="refused"
    ),
    # --- a redirect to a target the proxy has no place for --------------------------------------
    # Over http the proxy's own page comes back from the address it answered for, so it is named.
    "a_redirect_over_http_to_a_target_turned_away": Naming(start="/go", hop="http"),
    # Over https the browser reports a failed tunnel and not which host it was for. Naming it
    # from anything else the proxy turned away could name the wrong fetch, so it is not named.
    "a_redirect_over_https_to_a_target_turned_away": Naming(start="/go", hop="https"),
    # Nor is it called a refusal because the proxy refused some other target in that time.
    "a_redirect_over_https_to_a_target_turned_away_while_another_is_refused": Naming(
        start="/go", hop="https", meanwhile="refused"
    ),
    # --- a fetch whose own connection finds no place --------------------------------------------
    # Over http it is the proxy's 503 as a page, and over https a failed tunnel. Each route has
    # its own way to tell them, and each must name the fetch `EgressFull`.
    "a_page_the_full_proxy_turns_away": Naming(full=True, ops=EVERY_OP),
    "an_https_url_the_full_proxy_turns_away": Naming(start="down", full=True, ops=EVERY_OP),
}


@dataclass(frozen=True)
class Sizing:
    """The tabs and the open-file limit a core starts with, and the world it starts in."""

    tabs: int  # `CoreConfig.concurrency`
    soft: int  # the limit as the process finds it
    hard: int
    refused: bool = field(default=False, kw_only=True)  # the system refuses to raise the limit
    proxied: bool = field(default=True, kw_only=True)  # `CoreConfig.egress`
    own: int = field(default=0, kw_only=True)  # places of a proxy the caller passes; 0 for none
    windows: bool = field(default=False, kw_only=True)  # the core runs on Windows

    @property
    def reads(self) -> bool:
        """Whether the core reads the open-file limit: it has a proxy, and is not on Windows."""
        return self.proxied and not self.windows


# A tab gets 64 places, and a core never gives fewer than the 256 of a bare proxy. A place can
# hold 2 sockets. A connection that waits for a place holds 1 socket, and 32 can wait for each
# tab. A core leaves 256 open files for the rest of its process. So 1 tab needs 800 open
# files, 3 tabs 864, 4 tabs 896 and 10 tabs 1856.
SIZINGS: Final[dict[str, Sizing]] = {
    "1_tab_keeps_256_places": Sizing(1, 1024, 1024),
    "1_tab_under_a_limit_1_short": Sizing(1, 799, 4096),
    "3_tabs_keep_256_places": Sizing(3, 863, 4096),
    "the_default_4_tabs_fit_a_limit_of_1024": Sizing(4, 1024, 1024),
    "the_default_4_tabs_under_a_limit_1_short": Sizing(4, 895, 4096),
    "a_limit_that_is_just_enough_is_left_alone": Sizing(10, 1856, 1856),
    "a_soft_limit_too_low_is_raised_to_what_the_places_need": Sizing(10, 1024, 524288),
    "a_soft_limit_1_short_is_raised": Sizing(10, 1855, 1856),
    "a_hard_limit_of_none_allows_the_raise": Sizing(10, 1024, RLIM_INFINITY),
    "a_soft_limit_of_none_is_left_alone": Sizing(10, RLIM_INFINITY, RLIM_INFINITY),
    # A proxy the caller passes keeps its places. Its room is 2 sockets for each of them, and
    # the waiting connections of the core's tabs: 16 + 320 + 256.
    "a_proxy_of_the_caller_s_gets_its_room_too": Sizing(10, 400, 4096, own=8),
    # --- a start that cannot make room says so, and names the limit and each way out that works -
    "a_hard_limit_too_low_is_reported": Sizing(10, 1024, 1024),
    "a_hard_limit_1_short_is_reported": Sizing(10, 1024, 1855),
    # Fewer tabs is a way out only while 1 tab would fit: 1 tab needs 800.
    "a_hard_limit_no_tab_count_fits_offers_no_fewer_tabs": Sizing(10, 799, 799),
    # A refused raise fails at a cap the system sets below the hard limit (on macOS,
    # `kern.maxfilesperproc`). That cap is the limit to raise, and no call reads it. The hard limit
    # is the most the process can reach, and the 800 open files of 1 tab fit under it here. So fewer
    # tabs is a way out that can work.
    "a_raise_the_system_refuses_is_reported": Sizing(10, 256, RLIM_INFINITY, refused=True),
    "a_raise_refused_under_a_hard_limit_offers_fewer_tabs": Sizing(10, 256, 4096, refused=True),
    # 1 tab is the floor, so fewer tabs is no way out of a refused raise. The need is already
    # what 1 tab needs, so the text does not say it twice.
    "a_raise_refused_at_1_tab_offers_no_fewer_tabs": Sizing(1, 256, RLIM_INFINITY, refused=True),
    # A proxy the caller passes keeps its places whatever the tabs, so no tab takes 160 there.
    "a_proxy_of_the_caller_s_offers_fewer_tabs_alone": Sizing(10, 400, 500, own=8),
    "a_proxy_of_the_caller_s_no_tab_count_fits": Sizing(1, 400, 500, own=256),
    # --- and a core with no proxy needs no room -------------------------------------------------
    "with_the_proxy_off_no_limit_is_read": Sizing(10, 64, 64, proxied=False),
    # Windows has no open-file limit: a limit too low anywhere else is not read there.
    "on_windows_no_limit_is_read": Sizing(10, 64, 64, windows=True),
}


class Resolves:
    """The proxy's name lookups, recorded; `HOSTS_PROXY` by name, else unresolvable."""

    def __init__(self, *, rebinding: bool = False) -> None:
        """Record lookups; with `rebinding`, answer public once and private after."""
        self.calls: list[str] = []
        self._rebinding = rebinding

    def __call__(self, host: str) -> list[Any]:
        """Record the lookup, and answer it."""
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
    """The proxy's outbound connections, recorded; each goes to `port` on loopback when given.

    A held one waits for `told` first, so a place is taken by a connection still opening.
    """

    def __init__(self, port: int | None = None, *, held: bool = False) -> None:
        """Record connections; to `port` when given, and once told when `held`."""
        self.calls: list[tuple[str, int]] = []
        self._port = port
        self._held = held
        self.told = Event()

    async def __call__(self, host: str, port: int) -> tuple[StreamReader, StreamWriter]:
        """Record the connection, then open it on loopback, to `port` when given."""
        self.calls.append((host, port))
        if self._held:
            await self.told.wait()
        return await open_connection("127.0.0.1", self._port or port)


class Upstream:
    """A loopback origin: an HTTP one that answers ``ok``, or an echo one for tunnels."""

    echo: bool
    delay: float  # seconds an echo origin waits before it answers
    connections: int
    requests: list[bytes]
    port: int
    _held: set[StreamWriter]

    def __init__(self, *, echo: bool, delay: float = 0.0) -> None:
        """Build an origin that is not yet listening."""
        self.echo = echo
        self.delay = delay
        self.connections = 0
        self.requests = []
        self.port = 0
        self._held = set()

    @classmethod
    @asynccontextmanager
    async def serving(cls, kind: str, delay: float = 0.0) -> AsyncIterator[Upstream]:
        """Serve a loopback origin of `kind` ("http", "echo"), or hold a closed port ("down")."""
        origin = cls(echo=kind == "echo", delay=delay)
        if kind == "down":
            with socket.socket() as sock:  # bound for as long as it is used: never taken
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
            # A tunnel a failing test left open is cut. Since Python 3.12 `wait_closed` waits
            # for every connection, so the failure would show as a test that never ends.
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

    @property
    def open(self) -> int:
        """Connections it holds now."""
        return len(self._held)


_ALLOW: dict[str, Callable[[Any], bool]] = {
    "public": is_public,
    "local": lambda ip: str(ip) == "127.0.0.1",
    # What production allows, plus the loopback test origin. A full Chrome connects to
    # www.google.com by itself, once per tab, and that must not read as a refusal.
    "reachable": lambda ip: str(ip) == "127.0.0.1" or is_public(ip),
    "any": lambda _ip: True,
}


@dataclass(frozen=True)
class Req:
    """1 request to the proxy, and the world it runs in."""

    raw: str  # the request head ({port} is the origin's); an origin-form line is a bad request
    allow: str = "public"  # the address rule: public (the real one), local (127.0.0.1) or any
    origin: str = "http"  # http, echo, or down (a closed port)
    resolver: str = "fake"  # fake, or rebinding (public the first time, private after)
    body: bytes = b""
    tunnel: tuple[bytes, ...] = ()  # messages sent after a 200, each to come back unchanged


def _to(host: str, *, connect: bool = True) -> Req:
    """Aim a request at `host` as a CONNECT (or a plain GET) on the origin's port."""
    line = (
        f"CONNECT {host}:{{port}} HTTP/1.1" if connect else f"GET http://{host}:{{port}}/x HTTP/1.1"
    )
    return Req(line + "\r\nHost: x\r\n\r\n")


_BASE = "GET http://127.0.0.1:{port}/a/b?q=1 HTTP/1.1\r\n"
REQUESTS: Final[dict[str, Req]] = {
    # A target that is not public is refused before any connection.
    "connect_to_loopback": _to("127.0.0.1"),
    "connect_to_ipv6_loopback": _to("[::1]"),
    "connect_to_a_private_range": _to("10.0.0.5"),
    "connect_to_link_local_metadata": _to("169.254.169.254"),
    "connect_to_unspecified": _to("0.0.0.0"),  # noqa: S104  # the input under test
    "connect_to_a_name_that_resolves_private": _to("internal.test"),
    # 1 private answer among public ones is enough to refuse.
    "connect_to_mixed_answers": _to("mixed.test"),
    "get_to_loopback": _to("127.0.0.1", connect=False),
    "get_to_metadata": _to("169.254.169.254", connect=False),
    "get_to_a_name_that_resolves_private": _to("internal.test", connect=False),
    # A request that is not well formed gets an error, not a hang.
    "garbage": Req("hello there you\r\n\r\n", allow="any"),  # 3 pieces, none of them HTTP/
    "a_request_line_of_two_parts": Req("GET /\r\n\r\n", allow="any"),
    "a_request_in_origin_form": Req("GET /path HTTP/1.1\r\nHost: x\r\n\r\n", allow="any"),
    "an_unsupported_scheme": Req("GET ftp://example.com/ HTTP/1.1\r\n\r\n", allow="any"),
    "an_absolute_https_uri": Req("GET https://example.com/ HTTP/1.1\r\n\r\n", allow="any"),
    "connect_without_a_port": Req("CONNECT example.com HTTP/1.1\r\n\r\n", allow="any"),
    "connect_to_port_zero": Req("CONNECT example.com:0 HTTP/1.1\r\n\r\n", allow="any"),
    "connect_to_a_port_too_big": Req("CONNECT example.com:70000 HTTP/1.1\r\n\r\n", allow="any"),
    "a_head_too_long": Req(
        "GET http://x/ HTTP/1.1\r\nX: " + "a" * 40_000 + "\r\n\r\n", allow="any"
    ),
    "a_name_that_does_not_resolve": Req("CONNECT nx.test:443 HTTP/1.1\r\n\r\n", allow="any"),
    # A public address that is down is the origin's fault, not a refusal.
    "an_origin_that_refuses_the_connection": Req(
        "CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n", allow="local", origin="down"
    ),
    # A plain request reaches the origin in origin form, on a connection of its own.
    "origin_form_and_close": Req(
        _BASE + "Host: 127.0.0.1:{port}\r\nProxy-Connection: keep-alive\r\nAccept: */*\r\n\r\n",
        allow="local",
    ),
    "keep_alive_is_replaced_by_close": Req(
        _BASE + "Host: x\r\nConnection: keep-alive\r\n\r\n", allow="local"
    ),
    "the_fragment_is_dropped": Req(
        "GET http://127.0.0.1:{port}/p#frag HTTP/1.1\r\nHost: x\r\n\r\n", allow="local"
    ),
    "an_empty_path_is_a_slash": Req(
        "GET http://127.0.0.1:{port} HTTP/1.1\r\nHost: x\r\n\r\n", allow="local"
    ),
    "a_body_is_forwarded": Req(
        "POST http://127.0.0.1:{port}/submit HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\n",
        allow="local",
        body=b"body",
    ),
    # A protocol upgrade must keep its Connection header, or the origin never switches.
    "an_upgrade_keeps_its_connection_header": Req(
        _BASE + "Host: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n", allow="local"
    ),
    # A CONNECT is a pipe once it is answered. The second message crosses several reads.
    "a_connect_tunnels_bytes_both_ways": Req(
        "CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n",
        allow="local",
        origin="echo",
        tunnel=(b"ping", b"x" * 200_000),
    ),
    # A name that resolves public once and private after cannot steer the connection. The
    # proxy resolves once, and dials the address it checked, not the name.
    "the_proxy_dials_the_address_it_checked": Req(
        "CONNECT rebind.test:443 HTTP/1.1\r\n\r\n",
        origin="echo",
        resolver="rebinding",
        tunnel=(b"hi",),
    ),
}


@pytest.mark.parametrize("name", list(REQUESTS))
@limited_to(QUICK_S)
async def test_request(name: str) -> None:
    """A request through the proxy keeps the proxy's rules, and gives its stored outcome.

    The rules: a refused or malformed request reaches no origin, and a refusal is marked and
    counted exactly when it is 1. A tunnel carries each message back unchanged.
    """
    row = REQUESTS[name]
    resolves = Resolves(rebinding=row.resolver == "rebinding")
    async with Upstream.serving(row.origin) as origin:
        connects = Connects(port=origin.port if row.resolver == "rebinding" else None)
        proxy = EgressProxy(is_allowed=_ALLOW[row.allow], resolve=resolves, connect=connects)
        url = await proxy.start()
        host, port = url.removeprefix("http://").rsplit(":", 1)
        reader, writer = await open_connection(host, int(port))
        rest = b""
        try:
            writer.write(row.raw.replace("{port}", str(origin.port)).encode() + row.body)
            await writer.drain()
            head = await wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            status = int(head.split(b" ", 2)[1])
            for message in row.tunnel if status == 200 else ():
                writer.write(message)
                await writer.drain()
                assert await wait_for(reader.readexactly(len(message)), 5) == message
            if not row.tunnel:
                while chunk := await wait_for(reader.read(65536), 5):
                    rest += chunk  # returns only once the proxy closes the connection
        finally:
            writer.close()
            await proxy.aclose()
    marked = REFUSED_HEADER in head
    if status in (400, 403, 431):
        assert origin.connections == 0, "the origin was reached"
    assert proxy.refusals == int(marked) == int(status == 403), "a refusal unmarked or uncounted"
    own = str(origin.port)
    shown = {
        "status": status,
        "marked": marked,
        "answer": rest.decode(errors="replace")[-40:].replace(own, "{port}"),
        "origin_saw": [r.decode(errors="replace").replace(own, "{port}") for r in origin.requests],
        "dialled": [[h, "{port}" if p == origin.port else p] for h, p in connects.calls],
        "lookups": len(resolves.calls),
    }
    check_stored("c18", f"request_{name}", shown)


class Tunnel:
    """One ``CONNECT`` through the proxy to an origin, held open by the test.

    Each `within` is the longest that read may take, in seconds.
    """

    reader: StreamReader
    writer: StreamWriter
    status: int  # of the proxy's answer; 0 until it is read
    head: bytes  # the head of that answer

    def __init__(self, reader: StreamReader, writer: StreamWriter) -> None:
        """Hold the streams of a connection to the proxy."""
        self.reader = reader
        self.writer = writer
        self.status = 0
        self.head = b""

    @classmethod
    async def dial(cls, proxy: EgressProxy, port: int, host: str = "127.0.0.1") -> Self:
        """Connect and ask for the tunnel, without waiting for the proxy's answer."""
        address, listening = proxy.url.removeprefix("http://").rsplit(":", 1)
        tunnel = cls(*await open_connection(address, int(listening)))
        tunnel.writer.write(f"CONNECT {host}:{port} HTTP/1.1\r\n\r\n".encode())
        await tunnel.writer.drain()
        return tunnel

    async def answered(self, within: float = 5) -> Self:
        """Read the proxy's answer into `status` and `head`."""
        self.head = await wait_for(self.reader.readuntil(b"\r\n\r\n"), within)
        self.status = int(self.head.split(b" ", 2)[1])
        return self

    @classmethod
    async def through(cls, proxy: EgressProxy, port: int) -> Self:
        """Open a tunnel, and check that the proxy answered 200."""
        tunnel = await (await cls.dial(proxy, port)).answered()
        assert tunnel.status == 200, tunnel.head
        return tunnel

    async def echo(self, message: bytes = b"ping", within: float = 5) -> bytes:
        """Send `message` to an echo origin and return what comes back."""
        self.writer.write(message)
        await self.writer.drain()
        return await wait_for(self.reader.readexactly(len(message)), within)

    async def rest(self, within: float = 5) -> bytes:
        """Read everything up to the proxy closing this end; a reset counts as closed."""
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
    """List the proxy's tasks still alive: a connection's handler, or either of its pipes."""
    return [
        name
        for task in all_tasks()
        if (name := getattr(task.get_coro(), "__qualname__", "")).startswith(
            ("EgressProxy.", "_Connection.", "_Recorded.")
        )
    ]


def _pipes() -> list[str]:
    """List the proxy's tasks that copy a tunnel's bytes: 2 for each tunnel that is open."""
    return [name for name in _proxy_tasks() if name.endswith("pipe")]


class _Recorded(EgressProxy):
    """A proxy that keeps every socket it is handed or opens, so a test can look at each."""

    # Kept here, a socket the proxy let go of without closing stays as the proxy left it. From
    # Python 3.12 the interpreter closes a stream nothing refers to any more.
    sockets: list[StreamWriter]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.sockets = []
        connect = self.connect

        async def recorded(host: str, port: int) -> tuple[StreamReader, StreamWriter]:
            streams = await connect(host, port)
            self.sockets.append(streams[1])
            return streams

        self.connect = recorded

    async def _handle(self, reader: StreamReader, writer: StreamWriter) -> None:
        self.sockets.append(writer)
        await super()._handle(reader, writer)

    def open_sockets(self, among: list[StreamWriter] | None = None) -> list[StreamWriter]:
        """List its sockets, or those of `among`, not closed: one still flushing counts."""
        return [
            w
            for w in (self.sockets if among is None else among)
            if w.transport.get_extra_info("socket").fileno() != -1
        ]


@dataclass(frozen=True)
class Scene:
    """A proxy under pressure: its numbers, and the steps a test takes on it, in order.

    `steps` holds them apart by ``;``. A step is a verb and its words, as `_Stage` reads them.
    Tunnels are named by the steps, and each goes to an echo origin. Times are in seconds.
    """

    steps: str
    places: int = 1
    floor_s: float = EVICT_FLOOR_S  # how long a tunnel is silent before it may be closed for room
    wait_s: float = 5.0  # how long a connection waits for a place
    delay: float = 0.0  # how long the echo origin waits before it answers
    budget_ms: int = 0  # a core around the proxy, with this longest navigation budget; 0 for none
    held_dial: bool = False  # the proxy's dials wait for a `tell` step


# 2 tunnels hold both places, and 2 connections then wait for them.
_TWO_WAIT: Final = (
    "open early; open late; dial first; until waiting 1; dial second; until waiting 2"
)
_TWO_END: Final = "rest early; rest late; echo first; echo second; counts"
# A tunnel waits on a slow answer while a newcomer presses for its place: silent past the shorter
# of the 2 numbers, inside the longer. It is closed for a newcomer after 2 s, the longer.
_BUDGET_STEPS: Final = (
    "open asking; ask asking; sleep 0.5; dial turned; answer turned; reply asking; counts; "
    "sleep 1.2; open newcomer; since asking 1.7 3.0; rest asking; echo newcomer; counts"
)
SCENES: Final[dict[str, Scene]] = {
    # With every place held, a newcomer takes the place of the tunnel silent longest, at once.
    # The 3 are opened in 1 order and used in another: oldest, newest and quietest differ.
    "a_newcomer_takes_the_place_silent_longest": Scene(
        "open oldest; open quiet; open newest; echo oldest; sleep 0.6; mark t; open newcomer; "
        "since t 0 2; rest quiet; echo oldest; echo newest; echo newcomer; counts",
        places=3,
        floor_s=0.4,
    ),
    # Making room is not spent by its first use: each later newcomer gets a place the same way.
    "each_newcomer_takes_a_place_in_turn": Scene(
        "open first; mark t; open second; open third; since t 0 2; rest first; rest second; "
        "echo third; counts",
        floor_s=0.3,
        wait_s=3,
    ),
    # Connections waiting at once each get a place when both tunnels pass the floor together.
    "2_waiting_connections_whose_tunnels_ripen_together": Scene(
        f"{_TWO_WAIT}; answer first; answer second; {_TWO_END}", places=2, floor_s=0.6
    ),
    # When 1 tunnel passes the floor 0.4 s before the other, its place goes to the first to
    # wait. The second is served after it, by about the time between the 2 ripening.
    "2_waiting_connections_whose_tunnels_ripen_apart": Scene(
        f"{_TWO_WAIT}; sleep 0.4; echo late; answer first; mark t; answer second; "
        f"since t 0.2 30; {_TWO_END}",
        places=2,
        floor_s=0.6,
    ),
    # A connection that finds only younger silence waits, and gets the place once a tunnel
    # ripens: no sooner than the floor. The floor is longer than its own wait, as shipped.
    "a_waiting_connection_gets_the_place_as_it_ripens": Scene(
        "mark t; open held; sleep 1.2; open newcomer; since t 2.0 30; rest held; echo newcomer; "
        "counts",
        floor_s=2.0,
        wait_s=1.5,
    ),
    # The place is held by a connection the proxy is still opening, until `tell`. Nothing is
    # silent when the newcomer first looks, so it has to look again by itself.
    "a_place_held_by_a_tunnel_still_opening": Scene(
        "dial first; until held 1; dial newcomer; until waiting 1; tell; answer first; "
        "answer newcomer; rest first; echo newcomer; counts",
        floor_s=0.3,
        wait_s=3,
        held_dial=True,
    ),
    # Only the floor protects a tunnel that waits on an answer. At the floor the proxy ships
    # with, a 1 s answer survives a full proxy, and the newcomer is turned away.
    "a_slow_answer_survives_a_full_proxy": Scene(
        "open asking; ask asking; open idle; dial turned; answer turned; reply asking; "
        "echo idle; counts",
        places=2,
        wait_s=0.3,
        delay=1.0,
    ),
    # A core never lets its proxy close a tunnel silent for less than its longest navigation
    # budget. The answer takes 1.2 s: longer than the shorter of the 2 numbers.
    **{
        name: Scene(_BUDGET_STEPS, floor_s=floor, wait_s=1.0, delay=1.2, budget_ms=budget_ms)
        for name, (floor, budget_ms) in FLOORS.items()
    },
    # With nothing to close, the wait for a place is bounded by its 1 s, and its answer says
    # "full". A connection given the place a tunnel leaves is the control: waiting is not failing.
    "a_connection_with_no_place_is_turned_away": Scene(
        "open held; mark t; dial turned; answer turned; since t 0.9 4; rest turned; counts; "
        "echo held; dial waiting; until waiting 1; close held; answer waiting; counts",
        wait_s=1.0,
    ),
    # Eviction closes the browser's socket and the origin's, and gives back exactly 1 place. A
    # third connection still has none, and once all are gone 2 places serve again.
    "an_eviction_gives_back_1_place": Scene(
        "open silent; open busy; sleep 1.7; echo busy; open newcomer; rest silent; "
        "until origin 2; counts; dial third; answer third; close busy; close newcomer; "
        "until held 0; until origin 0; open again; open more; echo again; echo more; "
        "dial fourth; answer fourth; counts",
        places=2,
        floor_s=1.5,
        wait_s=0.3,
    ),
    # A place goes on only once the tunnel that held it runs nothing more. The open tunnel's 2
    # tasks are the control: the look does see them.
    "a_place_handed_on_once_its_tunnel_ran_out": Scene(
        "open old; pipes; dial newcomer; until waiting 1; handover; answer newcomer; rest old; "
        "counts",
        floor_s=0.3,
    ),
    # `stats`, which ``/health`` answers with, follows each count as it moves. The budget is
    # scaled down with the floor, which the core would otherwise raise to it.
    "stats_follow_the_proxy": Scene(
        "stats; open silent; open busy; stats; sleep 1.7; echo busy; open newcomer; rest silent; "
        "stats; dial waiting; until waiting 1; stats; answer waiting; stats; echo newcomer",
        places=2,
        floor_s=1.5,
        wait_s=0.5,
        budget_ms=1500,
    ),
    # Starting or closing a proxy twice is harmless, and closing stops its listener.
    "a_proxy_started_and_closed_twice": Scene("restart; aclose; aclose; listener"),
}


class _Stage:
    """A scene being played: its proxy and origin, its tunnels by name, and what each step saw.

    Each verb of a step is a method here, and each word after it an argument.
    """

    def __init__(
        self, proxy: EgressProxy, origin: Upstream, core: ServerCore | None, dials: Connects
    ) -> None:
        """Hold what the steps act on."""
        self.proxy, self.origin, self.core, self.dials = proxy, origin, core, dials
        self.tunnels: dict[str, Tunnel] = {}
        self.replies: dict[str, Task[bytes]] = {}
        self.marks: dict[str, float] = {}
        self.trace: list[str] = []

    async def take(self, step: str) -> None:
        """Take 1 step, then check that the proxy holds no more than its places."""
        verb, *words = step.split()
        await getattr(self, f"_{verb}")(*words)
        assert self.proxy.held <= self.proxy.places, f"{step}: more places held than there are"

    async def _dial(self, name: str) -> None:
        self.tunnels[name] = await Tunnel.dial(self.proxy, self.origin.port)

    async def _answer(self, name: str) -> None:
        head = (await self.tunnels[name].answered()).head.decode().strip()
        self.trace.append(f"{name} answered: {head}")

    async def _open(self, name: str) -> None:
        await self._dial(name)
        await self._answer(name)

    async def _echo(self, name: str) -> None:
        self.trace.append(f"{name} echoes: {await self.tunnels[name].echo()!r}")

    async def _ask(self, name: str) -> None:
        """Ask the slow origin a question, and stamp the time its answer arrives."""
        tunnel = self.tunnels[name]
        tunnel.writer.write(b"a question")
        await tunnel.writer.drain()

        async def reply() -> bytes:
            try:
                got = await wait_for(tunnel.reader.readexactly(10), 5)
            except IncompleteReadError:  # the tunnel closed under the answer
                return b"(cut)"
            self.marks[name] = monotonic()
            return got

        self.replies[name] = create_task(reply())

    async def _reply(self, name: str) -> None:
        self.trace.append(f"{name} replied: {await self.replies[name]!r}")

    async def _rest(self, name: str) -> None:
        self.trace.append(f"{name} rest: {await self.tunnels[name].rest()!r}")

    async def _close(self, name: str) -> None:
        self.tunnels[name].writer.close()

    async def _sleep(self, seconds: str) -> None:
        await sleep(float(seconds))

    async def _until(self, count: str, value: str) -> None:
        """Wait for a count of the proxy's, or the origin's open connections, to reach `value`."""
        await _until(
            lambda: (
                (self.origin.open if count == "origin" else getattr(self.proxy, count))
                == int(value)
            )
        )

    async def _tell(self) -> None:
        self.dials.told.set()

    async def _mark(self, label: str) -> None:
        self.marks[label] = monotonic()

    async def _since(self, label: str, least: str, most: str) -> None:
        took = monotonic() - self.marks[label]
        assert float(least) <= took < float(most), f"{took:.2f} s since {label}"

    async def _counts(self) -> None:
        proxy = self.proxy
        self.trace.append(
            f"held {proxy.held}, waiting {proxy.waiting}, evicted {proxy.evictions}, turned away"
            f" {proxy.turned_away}, refused {proxy.refusals}, dialled {len(self.dials.calls)},"
            f" floor {proxy.evict_floor_s:g} s"
        )

    async def _stats(self) -> None:
        assert self.core is not None, "a scene with stats has a core: give it a budget"
        stats = self.core.stats()
        names = ("places", "held", "waiting", "evictions", "turned_away")
        self.trace.append("stats: " + ", ".join(f"{n} {stats[f'egress_{n}']}" for n in names))

    async def _pipes(self) -> None:
        self.trace.append(f"pipes: {len(_pipes())}")

    async def _handover(self) -> None:
        """Watch every turn of the loop for the place to be handed on, and look then."""
        deadline = monotonic() + 5
        while self.proxy.waiting:
            assert monotonic() < deadline, "the newcomer was never given a place"
            await sleep(0)
        self.trace.append(f"pipes as the place is handed on: {len(_pipes())}")

    async def _restart(self) -> None:
        url = self.proxy.url
        self.trace.append(f"started again on its own address: {await self.proxy.start() == url}")

    async def _aclose(self) -> None:
        await self.proxy.aclose()

    async def _listener(self) -> None:
        host, port = self.proxy.url.removeprefix("http://").rsplit(":", 1)
        try:
            _, writer = await open_connection(host, int(port))
        except OSError:
            self.trace.append("listener: closed")
        else:
            writer.close()
            self.trace.append("listener: open")


@pytest.mark.parametrize("name", list(SCENES))
@limited_to(QUICK_S)
async def test_pressure(name: str) -> None:
    """A proxy under pressure gives its stored trace, holds no more than its places, and closes.

    The trace holds every answer, echo, count and rest the scene's steps saw; times are bounds in
    the steps. After the scene the proxy is closed: it runs no task and holds no place.
    """
    scene = SCENES[name]
    async with Upstream.serving("echo", delay=scene.delay) as origin:
        dials = Connects(held=scene.held_dial)
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"],
            connect=dials,
            places=scene.places,
            evict_floor_s=scene.floor_s,
            place_wait_s=scene.wait_s,
        )
        core = (
            ServerCore(egress=proxy, config=CoreConfig(egress=True, max_timeout_ms=scene.budget_ms))
            if scene.budget_ms
            else None
        )
        stage = _Stage(proxy, origin, core, dials)
        url = await proxy.start()
        try:
            for step in scene.steps.split("; "):
                await stage.take(step)
        finally:
            if core is not None:
                await core.aclose()
            await proxy.aclose()
        await _until(lambda: not _proxy_tasks())
        assert (proxy.held, proxy.waiting) == (0, 0), "a closed proxy holds a place"
        own = {"origin": str(origin.port), "proxy": url.rsplit(":", 1)[1]}
        check_stored("c18", f"scene_{name}", _masked(stage.trace, own))


@pytest.mark.parametrize("verdict", ["full", "refused"])
@pytest.mark.parametrize("name", list(SPELLINGS))
@limited_to(QUICK_S)
async def test_spellings(name: str, verdict: Verdict) -> None:
    """`Verdicts.gave` is true for the host and port the proxy gave that verdict to, and no other.

    A row of ``REQUESTS`` is what a request gets. This is what the proxy says about it
    afterwards. A caller uses it to tell the proxy's own verdict from an origin's page that
    copies its header. Each row is asked both ways the proxy stops a connection: turned away
    from a proxy with no place, and refused for a private address.
    """

    def private_names(_host: str) -> list[Address]:
        """Resolve an address to itself, and every name to a private address."""
        try:
            return [ip_address(_host)]
        except ValueError:
            return [ip_address("10.1.2.3")]

    row = SPELLINGS[name]
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"],
            resolve=private_names,
            places=1 if verdict == "full" else 2,
            place_wait_s=0.05,
        )
        await proxy.start()
        host, port = proxy.url.removeprefix("http://").rsplit(":", 1)
        try:
            holding = await Tunnel.through(proxy, origin.port)  # the only place, when it has 1
            verdicts = proxy.verdicts([row.url])
            # A set for a fetch of other URLs keeps this verdict among its others.
            elsewhere = proxy.verdicts([])
            reader, writer = await open_connection(host, int(port))
            writer.write(f"{row.method} {row.asked} HTTP/1.1\r\n\r\n".encode())
            await writer.drain()
            head = await wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert f"X-Onyxweb-Egress: {verdict}".encode() in head, head
            writer.close()
            assert verdicts.gave(verdict, row.url) is row.same
            assert elsewhere.gave(verdict, row.url) is row.same
            assert not verdicts.gave(_OTHER[verdict], row.url), "it is taken for the other"
            verdicts.close()
            elsewhere.close()
            with proxy.verdicts([row.url]) as later:
                assert not later.gave(verdict, row.url), "an old verdict still counts"
            assert await holding.echo() == b"ping"
        finally:
            await proxy.aclose()


@limited_to(QUICK_S)
async def test_verdict_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fetch's set keeps every verdict for its own URL, and a bounded count of the others.

    `test_spellings` asks about a single verdict. This is the memory itself, cut to 3 other
    targets so that 4 fill it. The verdict for the fetch's own URL stays however many come
    after it. Nothing is dropped for its age: a batch asks about its first URL only once its
    last is done, however long that took. A closed set answers no: what it held is the proxy's.

    The record lets go of a target once no set holds it, and not before. 2 fetches of 1 site
    at once are ordinary: the 1st to end must not drop the other's hold, whether it closes or
    is dropped. A set dropped unclosed must let go too, or its target is kept for good.
    """
    monkeypatch.setattr("onyxweb_server.egress.VERDICT_MEMORY", 3)
    proxy = EgressProxy()
    await proxy.start()
    verdicts = proxy.verdicts(["https://10.0.0.9/"])
    try:

        async def refuse(end: int) -> None:
            tunnel = await (await Tunnel.dial(proxy, 443, host=f"10.0.0.{end}")).answered()
            assert tunnel.status == 403, tunnel.head

        def remembered() -> list[int]:
            return [n for n in (1, 2, 3, 4, 9) if verdicts.gave("refused", f"https://10.0.0.{n}/")]

        await refuse(9)  # the fetch's own target, refused first
        # 2 more fetches of the same host end: 1 closes its set, 1 drops it unclosed
        with proxy.verdicts(["https://10.0.0.9/"]):
            pass
        dropped = proxy.verdicts(["https://10.0.0.9/"])
        del dropped
        collect()
        for octet in (1, 2, 3):
            await refuse(octet)
        assert remembered() == [1, 2, 3, 9], "another set's end let go of this set's target"
        await refuse(1)  # refused again, so 10.0.0.2 is the one refused longest ago
        await refuse(4)
        assert remembered() == [1, 3, 4, 9], "the memory did not let go of its oldest verdict"
        # A set dropped unclosed lets go of its target: no longer kept than any other
        forgotten = proxy.verdicts(["https://10.0.0.5/"])
        del forgotten
        collect()
        await refuse(5)
        assert verdicts.gave("refused", "https://10.0.0.5/"), "a verdict among the last 3 is lost"
        for octet in (1, 2, 3):
            await refuse(octet)
        assert not verdicts.gave("refused", "https://10.0.0.5/"), "a dropped set still holds 5"
        verdicts.close()
        assert remembered() == [], "a closed set still answers"
        assert proxy.refusals == 10
    finally:
        verdicts.close()
        await proxy.aclose()


@limited_to(QUICK_S)
async def test_verdict_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    """The proxy keeps a verdict once for all open sets, not once in each.

    No other test fits: they check what a set answers, and none measures what it holds.
    100 fetches in flight hold 100 sets: a batch, or fetches waiting in a tab queue while a page
    floods the proxy. The proxy refuses 256 targets with no set open, then 256 more with 100
    open, with `VERDICT_MEMORY` cut to 64. Kept once, the 2 floods hold the same. Kept in each
    set, the 2nd holds 6400 verdicts more, about 420 KiB, and each refusal writes 100 times.
    """
    monkeypatch.setattr("onyxweb_server.egress.VERDICT_MEMORY", 64)
    proxy = EgressProxy()
    await proxy.start()
    sets: list[Verdicts] = []

    async def flood(first: int) -> int:
        """Have the proxy refuse 256 targets; return the bytes that are still held after."""
        collect()
        start()  # tracing memory
        try:
            before = get_traced_memory()[0]
            for port in range(first, first + 256):
                refused = await (await Tunnel.dial(proxy, port, host="10.0.0.1")).answered()
                assert refused.status == 403, refused.head
                refused.writer.close()
            collect()
            return get_traced_memory()[0] - before
        finally:
            stop()  # tracing memory

    try:
        alone = await flood(20000)
        sets.extend(proxy.verdicts([f"https://example{n}.test/"]) for n in range(100))
        watched = await flood(21000)
    finally:
        for verdicts in sets:
            verdicts.close()
        await proxy.aclose()
    assert proxy.refusals == 512
    assert watched - alone < 64 * 1024, f"100 open sets held {(watched - alone) // 1024} KiB more"


@limited_to(QUICK_S)
async def test_dropped_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """A set its holder drops without closing it leaves the proxy, so it cannot leak.

    No other test fits: no other test collects a set on another thread. `watching` counts the
    sets open now. An embedder that forgets `close` drops its last reference to the set, and the
    proxy holds none of its own.

    A set dropped inside a reference cycle dies wherever the collector runs: here a worker
    thread. The record must let go of its targets on the thread that serves the proxy. Else a
    let-go can interleave with a fetch opening its own set.
    """
    proxy = EgressProxy()
    kept = proxy.verdicts(["https://example.test/"])
    dropped = proxy.verdicts(["https://example.test/"])
    assert proxy.watching == 2
    del dropped
    collect()
    assert proxy.watching == 1, "the proxy keeps a set nobody holds"
    kept.close()
    kept.close()  # twice is harmless
    assert proxy.watching == 0

    # Record each let-go: its thread, and the targets it let go of
    let_go: list[tuple[int, frozenset[Target]]] = []
    unwatch = _Record.unwatch

    def recorded(record: _Record, targets: frozenset[Target]) -> None:
        let_go.append((get_ident(), targets))
        unwatch(record, targets)

    monkeypatch.setattr(_Record, "unwatch", recorded)
    automatic = isenabled()
    disable()  # only the worker collects
    try:
        # The cycle's set has a host of its own, so only its own let-go can name that host
        cycle: list[object] = [proxy.verdicts(["https://cycle.test/"])]
        cycle.append(cycle)
        del cycle
        worker = Thread(target=collect)
        worker.start()
        worker.join()
        assert proxy.watching == 0, "the cycle was not collected"
        proxy.verdicts(["https://other.test/"]).close()  # the proxy's own thread uses the record
    finally:
        if automatic:
            enable()
    cycle_host = [thread for thread, targets in let_go if ("cycle.test", 443) in targets]
    assert cycle_host, "the collected set never let go of its target"
    assert cycle_host == [get_ident()], "a set collected on a worker let go of its target there"


@dataclass(frozen=True)
class Stall:
    """A tunnel whose `stalled` end never reads, and how the proxy comes to let go of it."""

    stalled: Literal["browser", "origin", "both"]
    # ``evict``: a newcomer takes the tunnel's place. ``aclose``: the tunnel ends, then the proxy.
    end: Literal["evict", "aclose"]


STALLS: Final[dict[str, Stall]] = {
    # More is written into the tunnel than the buffers along it take, and then it goes silent.
    "an_evicted_tunnel_that_neither_end_reads": Stall("both", "evict"),
    # Both ends finish the tunnel while the proxy still holds bytes for the stalled one.
    "a_close_with_bytes_owed_to_the_browser": Stall("browser", "aclose"),
    "a_close_with_bytes_owed_to_the_origin": Stall("origin", "aclose"),
}


@pytest.mark.parametrize("name", list(STALLS))
@limited_to(QUICK_S)
async def test_stalls(name: str) -> None:
    """A socket that owes bytes to a peer that never reads is closed when the proxy lets go.

    A close that waits for its buffer to drain never finishes on such a peer. From Python 3.12
    a server that closes waits for it too. Both ends are plain sockets the test holds.
    """
    row = STALLS[name]
    loop = get_running_loop()
    async with Upstream.serving("echo") as elsewhere:
        proxy = _Recorded(is_allowed=_ALLOW["local"], places=1, evict_floor_s=0.5, place_wait_s=5)
        await proxy.start()
        host, port = proxy.url.removeprefix("http://").rsplit(":", 1)
        try:
            with (
                socket.create_server(("127.0.0.1", 0)) as listening,
                socket.create_connection((host, int(port))) as browser,
            ):
                listening.settimeout(0)
                browser.settimeout(0)
                await loop.sock_sendall(
                    browser,
                    f"CONNECT 127.0.0.1:{listening.getsockname()[1]} HTTP/1.1\r\n\r\n".encode(),
                )
                accepted, _ = await wait_for(loop.sock_accept(listening), 5)
                with accepted as origin:
                    origin.settimeout(0)
                    answer = await wait_for(loop.sock_recv(browser, 4096), 5)
                    assert answer.startswith(b"HTTP/1.1 200"), answer
                    tunnel = list(proxy.sockets)  # the proxy's 2 sockets of this tunnel
                    if row.end == "evict":
                        await _stall(browser)
                        await sleep(0.7)  # past the floor, and both the proxy's sockets hold bytes
                        newcomer = await Tunnel.through(proxy, elsewhere.port)
                        assert await newcomer.echo() == b"ping"
                        assert (proxy.evictions, proxy.held) == (1, 1)
                        await _until(lambda: proxy.open_sockets(tunnel) == [], within=3)
                        return
                    quiet, sender = (
                        (browser, origin) if row.stalled == "browser" else (origin, browser)
                    )
                    undelivered = tunnel[1 if row.stalled == "origin" else 0].transport
                    began = monotonic()
                    while not undelivered.get_write_buffer_size():  # until it cannot be delivered
                        assert monotonic() - began < 20, f"the {row.stalled}'s end never filled"
                        await wait_for(loop.sock_sendall(sender, b"x" * 8192), 5)
                        await sleep(0.005)
                    quiet.shutdown(socket.SHUT_WR)  # the stalled end has said all it has to say
                    sender.close()  # and so has the other: the tunnel is over both ways
                    await _until(lambda: proxy.held == 0 and not _proxy_tasks())
                    # Each socket that can still flush finishes; only the one owing its peer stays.
                    await _until(lambda: len(proxy.open_sockets()) == 1)
                    async with timeout(5):  # not `wait_for`, which gives the loop turns of its own
                        await proxy.aclose()
                    assert proxy.open_sockets() == [], "a socket was left open, flushing to nobody"
        finally:
            await proxy.aclose()


async def _stall(sock: socket.socket) -> None:
    """Write into a tunnel until nothing more goes in: every buffer along it is full."""
    moved = began = monotonic()
    while monotonic() - moved < 0.3:
        assert monotonic() - began < 20, "the tunnel never filled"
        try:
            sock.send(b"x" * 65536)
            moved = monotonic()
        except BlockingIOError:
            await sleep(0.02)


# The close comes `ticks` turns of the event loop after a moment. How many turns a step takes is
# asyncio's business, and moves between Python versions. The last turn a broken proxy was caught
# on is 14 on Python 3.11 and 11 on Python 3.15. The range runs 10 turns past that.
@pytest.mark.parametrize("ticks", range(25))
@pytest.mark.parametrize("moment", ["as_it_evicts", "as_it_accepts"])
# From Python 3.13 asyncio's own destructor raises when the connection it dropped is collected.
# It reports to a server that has finished closing. The warning is asyncio's, and expected here.
@pytest.mark.filterwarnings(
    "ignore:Exception ignored.*_SelectorTransport.__del__:pytest.PytestUnraisableExceptionWarning"
)
@limited_to(QUICK_S)
async def test_shutdown(moment: Literal["as_it_evicts", "as_it_accepts"], ticks: int) -> None:
    """A proxy closed while it makes room ends every task, closes every socket, holds no place.

    A shutdown has no row. Across the cases the close lands on every step that follows a
    moment. ``as_it_evicts`` is after a tunnel was told to go: each step of its way out, and of
    the newcomer's way in. ``as_it_accepts`` is after the newcomer began to connect: each step
    of its being accepted.
    """
    async with Upstream.serving("echo") as origin:
        proxy = _Recorded(is_allowed=_ALLOW["local"], places=1, evict_floor_s=0.2, place_wait_s=5)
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
            serving = list(proxy.sockets)  # every socket the proxy holds as the close begins
            async with timeout(5):  # not `wait_for`, which gives the loop turns of its own
                await proxy.aclose()
            # Judged as `aclose` returns, and before anything is collected. Every connection the
            # proxy was serving is over, and each of their sockets is closed. The proxy under
            # test keeps them all, so none can be closed for it by being forgotten.
            assert _pipes() == [], "a tunnel's task outlived the close"
            assert proxy.open_sockets(serving) == [], "a socket of the proxy's outlived the close"
            assert (proxy.held, proxy.waiting) == (0, 0)
            assert await held.rest() == b"", "the held tunnel was left open"
            # Before Python 3.12 a connection accepted as the proxy closed can be handed to it
            # after `aclose` has returned. It must be closed there, unserved.
            await _until(lambda: not _proxy_tasks())
            await sleep(0)  # a socket closed in one turn of the loop is shut in the next
            assert proxy.open_sockets() == [], "a connection handed over late was left open"
            newcomer: Tunnel | None
            try:
                newcomer = await wait_for(dialling, 5)
            except OSError:  # closed before it could connect
                newcomer = None
            # A limit of asyncio's, not of the proxy. The event loop can take a connection off
            # the listening socket in the turn before `Server.close()`. The closed server then
            # refuses it a transport, and the loop drops that error. No handler is ever called
            # for it, so the proxy never sees it and cannot close it. Its socket stays open
            # until it is collected. Collecting is for that connection only: every socket the
            # proxy did see was judged above, while it was still referred to.
            collect()
            if newcomer is not None:
                await newcomer.rest()  # returns only once its socket is closed
            await _until(lambda: origin.open == 0)
            await sleep(0.05)  # long enough for a task the close missed to show
            assert _proxy_tasks() == []
            assert (proxy.held, proxy.waiting) == (0, 0)
        finally:
            await proxy.aclose()  # does nothing more, unless a line above failed first


# Windows has no `getrlimit` to replace, so only the rows that read no limit run there.
@pytest.mark.parametrize(
    "name",
    [
        pytest.param(
            name,
            marks=pytest.mark.skipif(
                sys.platform == "win32" and row.reads, reason="Windows has no open-file limit"
            ),
        )
        for name, row in SIZINGS.items()
    ],
)
@limited_to(QUICK_S)
async def test_sizing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    """A core sizes its proxy and its open files as stored, and a failed start changes no limit.

    The stored outcome holds the places, any raise of the limit and what the core logged about
    it. A start that cannot make room stores its error. The process's own limit is replaced,
    because a test must not raise the limit of the run it is part of. No browser is built.
    """
    row = SIZINGS[name]
    read: list[int] = []
    raised: list[tuple[int, int]] = []

    def read_limit(resource: int) -> tuple[int, int]:
        read.append(resource)
        return row.soft, row.hard

    def raise_to(_resource: int, limits: tuple[int, int]) -> None:
        if row.refused:
            raise ValueError("not allowed to raise maximum limit")
        raised.append(limits)

    # `raising=False`: on Windows the core imports neither, and a row that reads no limit runs.
    monkeypatch.setattr("onyxweb_server.core.getrlimit", read_limit, raising=False)
    monkeypatch.setattr("onyxweb_server.core.setrlimit", raise_to, raising=False)
    if row.windows:
        monkeypatch.setattr("onyxweb_server.core.sys.platform", "win32")
    caplog.set_level(DEBUG, logger="onyxweb_server")
    config = CoreConfig(concurrency=row.tabs, egress=row.proxied)
    own = EgressProxy(places=row.own) if row.own else None
    shown: dict[str, object]
    try:
        core = ServerCore(config=config, egress=own)
    except OpenFileLimit as ofl:
        assert raised == [], "a start that failed changed the limit"
        shown = {"error": type(ofl).__name__, "message": str(ofl)}
    else:
        try:
            shown = {"places": core.stats()["egress_places"], "raised": raised}
        finally:
            await core.aclose()
    assert bool(read) is row.reads, "the limit was read with no proxy or on Windows, or unread"
    shown["log"] = [
        f"{record.levelname} {record.getMessage()}"
        for record in caplog.records
        if "open-file limit" in record.getMessage() or "open files" in record.getMessage()
    ]
    check_stored("c18", f"sizing_{name}", _masked(shown, {"none": str(RLIM_INFINITY)}))


@pytest.fixture
def secret() -> Iterator[HTTPServer]:
    """Serve a stand-in on 127.0.0.2 for an internal service the browser must never reach."""
    with HTTPServer(host="127.0.0.2", port=0) as server:
        server.expect_request(r"/secret.png").respond_with_data(b"", content_type="image/png")
        server.expect_request("/secret").respond_with_data("SECRET_BODY", content_type="text/html")
        yield server


class Datagrams:
    """A UDP socket on the internal host that counts what reaches it."""

    def __init__(self) -> None:
        """Bind the socket on the internal host, and start counting."""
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
        """Stop counting, and close the socket."""
        self._open = False
        self._thread.join()
        self.sock.close()


@pytest.fixture
def datagrams() -> Iterator[Datagrams]:
    """Give the internal host's UDP side: a page's WebRTC aims here, around any proxy."""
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
    """A page the public origin serves, where the fetch starts, and how the page aims inside."""

    page: str  # html; `{secret}` is the internal origin
    start: str = "/page"  # where the fetch starts: a path on the public origin, or a full URL
    # The browser aims at the private host, so the proxy must refuse at least once.
    probes: bool = field(default=False, kw_only=True)
    wait_ms: int = 0
    # The page aims UDP at the private host, which the proxy never sees.
    udp: bool = field(default=False, kw_only=True)
    engine: str = "full"


ATTACKS: dict[str, Attack] = {
    "a_public_page_and_its_own_image_load": Attack(
        "<html><body>PUBLIC_OK<img src='/pic.png'></body></html>"
    ),
    "an_image_on_a_private_host_is_never_requested": Attack(
        "<html><body>PUBLIC_OK<img src='{secret}/secret.png'></body></html>", probes=True
    ),
    "a_script_cannot_reach_a_private_host": Attack(
        "<html><body>PUBLIC_OK<script>fetch('{secret}/secret', {mode: 'no-cors'})"
        ".catch(() => {})</script></body></html>",
        wait_ms=500,
        probes=True,
    ),
    "a_redirect_to_a_private_host_is_refused": Attack("", start="/go"),
    "a_start_url_on_a_private_host_is_refused": Attack("", start="{secret}/secret"),
    # Chrome reports a tunnel failure for this too; only the proxy's own refusal makes it `Refused`.
    "an_https_url_that_is_down_is_not_a_refusal": Attack(
        "", start="https://127.0.0.1:{closed_port}/"
    ),
    "an_https_url_on_a_private_host_is_refused": Attack(
        "", start="https://127.0.0.2:{secret_port}/"
    ),
    # Over https the browser reports a failed tunnel, and not which host it was for. The proxy
    # refused the address all the same, so the row checks that too.
    "a_redirect_over_https_to_a_private_host_is_the_browser_s_error": Attack(
        "", start="/go_tls", probes=True
    ),
    "a_page_s_webrtc_cannot_reach_a_private_host": Attack(_WEBRTC, wait_ms=2500, udp=True),
    "a_page_s_webrtc_cannot_reach_a_private_host_on_the_shell_engine": Attack(
        _WEBRTC, wait_ms=2500, udp=True, engine="shell"
    ),
}

# A route names only a navigation the proxy stopped, so a page that loads meets no code of
# its route's own. It runs through `fetch` alone; a navigation attack runs through each.
ATTACK_ROUTES: Final[list[tuple[str, Op]]] = [
    (name, op) for name, row in ATTACKS.items() for op in EVERY_OP if op == "fetch" or not row.page
]


async def _called(core: ServerCore, op: Op, url: str, options: FetchOptions) -> object:
    """Make 1 call on a core: its page, or its failure, which a batch gives in the URL's place."""
    try:
        if op == "batch":
            [item] = await core.batch([url], options)
            return item
        return await getattr(core, op)(url, options)
    except (Refused, OnyxwebError) as failure:
        return failure


def _outcome(outcome: object) -> dict[str, object]:
    """Give a fetch's outcome as stored: a page's status and text, or a failure's names and text.

    `fetch_all` gives its page inside a `FetchResult`; it is stored as the page alone, so every
    route is compared against the same file.
    """
    if isinstance(outcome, FetchResult):
        outcome = outcome.html
    if isinstance(outcome, RenderResult):
        return {"page": outcome.status_code, "text": outcome.text}
    return {
        "failure": type(outcome).__name__,
        "code": getattr(outcome, "code", None),
        "kind": getattr(outcome, "kind", None),
        "message": str(outcome),
    }


@pytest.mark.parametrize(("name", "op"), ATTACK_ROUTES)
@limited_to(BROWSER_S)
async def test_browser_attacks(  # noqa: PLR0913, PLR0917  # 4 fixtures, 2 parameters
    httpserver: HTTPServer,
    secret: HTTPServer,
    datagrams: Datagrams,
    refused_url: str,
    name: str,
    op: Op,
) -> None:
    """A page never reaches the internal host through its routes, and ends as stored.

    The stored outcome holds the page or the failure, and the paths the public origin served.
    The proxy must have refused the attempt where the page aims inside, or the row proves nothing.
    """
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
    httpserver.expect_request("/go_tls").respond_with_data(
        "", status=302, headers={"Location": f"https://127.0.0.2:{secret.port}/secret"}
    )
    start = _start_url(row, origin, secret.port, httpserver.port, refused_url)
    # The test origin (127.0.0.1) and public addresses are reachable. The guard is off, since the
    # test server is loopback. So the proxy alone stands between the browser and the secret.
    proxy = EgressProxy(is_allowed=_ALLOW["reachable"])
    core = ServerCore(egress=proxy, url_guard=lambda _url: None, config=CoreConfig(egress=True))
    try:
        outcome = await _called(
            core, op, start, FetchOptions(wait_ms=row.wait_ms, engine=row.engine)
        )
        assert core.stats()["egress_refusals"] == proxy.refusals
        assert proxy.watching == 0, "the fetch left its set of verdicts open"
    finally:
        await core.aclose()
    assert secret.log == [], f"the internal service was reached: {secret.log}"
    assert datagrams.received == 0, f"{datagrams.received} datagram(s) reached the internal host"
    host, port = proxy.url.removeprefix("http://").rsplit(":", 1)
    with pytest.raises(ConnectionRefusedError):  # closing the core closed the proxy with it
        await open_connection(host, int(port))
    if isinstance(outcome, Refused) or row.probes:
        assert proxy.refusals >= 1, "the proxy never saw the attempt, so this proves nothing"
    elif not row.udp:  # STUN may also try TURN-style TCP through the proxy, which it refuses
        assert proxy.refusals == 0
    # Full Chrome asks for an icon on its own timer, so that request is chance.
    served = sorted({request.path for request, _ in httpserver.log} - {"/favicon.ico"})
    ports = {
        "origin": str(httpserver.port),
        "secret": str(secret.port),
        "closed": str(_port(refused_url)),
    }
    check_stored("c18", f"attack_{name}", _masked(_outcome(outcome) | {"served": served}, ports))


def _port(url: str) -> int:
    """Give the port a URL names, such as the closed one `refused_url` holds bound."""
    port = urlsplit(url).port
    assert port is not None, url
    return port


def _start_url(
    row: Attack, origin: str, secret_port: int, public_port: int, refused_url: str
) -> str:
    """Give the URL a row's fetch starts at, its placeholders filled in."""
    closed = _port(refused_url)
    start = (
        row.start.replace("{secret}", origin)
        .replace("{secret_port}", str(secret_port))
        .replace("{closed_port}", str(closed))
    )
    if start.startswith("/"):
        # By IP: `localhost` also resolves to ::1, which the test's allow rule refuses.
        start = f"http://127.0.0.1:{public_port}{start}"
    return start


# A page that has the proxy refuse another target `{count}` times: a private address, on a
# port of its own each time. An IP literal needs no name lookup, so each refusal comes at once.
_FLOOD = (
    "<html><body>FLOOD_PAGE<script>"
    "Promise.allSettled(Array.from({length: {count}}, (_, n) =>"
    " fetch('http://10.0.0.1:' + (20000 + n) + '/', {mode: 'no-cors'})))"
    ".then(() => document.body.append('FLOOD_DONE'));"
    "</script></body></html>"
)


@pytest.mark.parametrize("scheme", ["http", "https"])
@limited_to(BROWSER_S)
async def test_flood(
    httpserver: HTTPServer,
    monkeypatch: pytest.MonkeyPatch,
    refused_url: str,
    scheme: Literal["http", "https"],
) -> None:
    """A page that floods the proxy with refusals cannot push out another fetch's verdict.

    A batch is judged once its last URL is done. In a session its URLs run in order, on 1 tab.
    Its first URL is turned away by a full proxy. Its second is a page that has the proxy refuse
    4 times as many targets as it keeps for others (`VERDICT_MEMORY`, cut to 8 here). The first
    URL must still fail as `EgressFull`.
    """
    memory = 8
    monkeypatch.setattr("onyxweb_server.egress.VERDICT_MEMORY", memory)
    httpserver.expect_request("/page").respond_with_data("THE_ORIGIN_S_OWN_PAGE")
    httpserver.expect_request("/flood").respond_with_data(
        _FLOOD.replace("{count}", str(4 * memory)), content_type="text/html"
    )
    closed = _port(refused_url)
    # By IP: `localhost` also resolves to ::1, which the test's allow rule refuses.
    first = (
        f"https://127.0.0.1:{closed}/"
        if scheme == "https"
        else f"http://127.0.0.1:{httpserver.port}/page"
    )
    flood = f"http://127.0.0.1:{httpserver.port}/flood"
    async with Upstream.serving("echo") as elsewhere:
        proxy = EgressProxy(is_allowed=_ALLOW["reachable"], places=2, place_wait_s=1.0)
        core = ServerCore(
            egress=proxy,
            url_guard=lambda _url: None,
            config=CoreConfig(egress=True, concurrency=1),
        )
        pressure = Pressure(proxy, elsewhere.port)
        batching: Task[list[RenderResult | Exception]] | None = None
        try:
            await proxy.start()
            await pressure.fill()
            batching = create_task(
                core.batch(
                    [first, flood], FetchOptions(engine="shell", wait_ms=5000), session="flood"
                )
            )
            await _until(lambda: proxy.turned_away >= 1, within=20)  # the first URL's connection
            for tunnel in pressure.kept:  # the places come free for the flood page
                tunnel.writer.close()
            turned, flooded = await wait_for(batching, 60)
            assert isinstance(flooded, RenderResult), repr(flooded)
            assert "FLOOD_DONE" in flooded.html, "the page never flooded the proxy"
            assert proxy.refusals >= 4 * memory, "the flood fell short, so this proves nothing"
            assert isinstance(turned, EgressFull), repr(turned)
            assert httpserver.log[0][0].path == "/flood", "the first URL reached its origin"
        finally:
            if batching is not None and not batching.done():  # a line above failed first
                batching.cancel()
                await gather(batching, return_exceptions=True)
            await core.aclose()


class Gate:
    """The proxy's outbound connections, with those to a chosen port kept waiting until told to go.

    A fetch whose connection waits here is in flight for as long as the test needs. It holds
    its place while the test makes the proxy do something to another target.
    """

    port: int  # connections to this port wait; none do while it is 0
    arrived: Event  # set once a connection waits here, and at once when none is to wait
    go: Event  # set by the test, to let the waiting connection through

    def __init__(self, port: int) -> None:
        """Keep connections to `port` waiting, or none when it is 0."""
        self.port = port
        self.arrived = Event()
        self.go = Event()
        if not port:
            self.arrived.set()

    async def __call__(self, host: str, port: int) -> tuple[StreamReader, StreamWriter]:
        """Open the connection: at once, or once told to go when it is to the gated port."""
        if port == self.port:
            self.arrived.set()
            await self.go.wait()
        return await open_connection(host, port)


class Pressure:
    """What a test makes a proxy do to other targets while a fetch of its own waits there.

    Each method is a step of a `Naming` row, and checks that the proxy did it.
    """

    kept: list[Tunnel]  # every connection opened here, so none is closed by being forgotten
    _proxy: EgressProxy
    _port: int  # of an echo origin the proxy may reach

    def __init__(self, proxy: EgressProxy, port: int) -> None:
        """Press `proxy` with connections to the echo origin on `port`."""
        self.kept = []
        self._proxy = proxy
        self._port = port

    async def refuse(self) -> None:
        """Have the proxy refuse a private address."""
        self.kept.append(await (await Tunnel.dial(self._proxy, 9, host="127.0.0.2")).answered())
        assert (self.kept[-1].status, self._proxy.refusals) == (403, 1), self.kept[-1].head

    async def fill(self) -> None:
        """Hold every place the fetch does not hold itself."""
        while self._proxy.held < self._proxy.places:
            self.kept.append(await Tunnel.through(self._proxy, self._port))

    async def turn_away(self) -> None:
        """Have the full proxy turn a connection away."""
        self.kept.append(await (await Tunnel.dial(self._proxy, self._port)).answered())
        assert (self.kept[-1].status, self._proxy.turned_away) == (503, 1), self.kept[-1].head

    async def queue(self) -> None:
        """Leave a connection waiting for a place, ahead of the browser's next."""
        # The place the first leg of a redirect gives back is then taken before the browser
        # asks for the second.
        self.kept.append(await Tunnel.dial(self._proxy, self._port))
        await _until(lambda: self._proxy.waiting == 1)


@pytest.mark.parametrize(
    ("name", "op"), [(name, op) for name, row in NAMINGS.items() for op in row.ops]
)
@limited_to(BROWSER_S)
async def test_naming(
    httpserver: HTTPServer,
    refused_url: str,
    caplog: pytest.LogCaptureFixture,
    name: str,
    op: Op,
) -> None:
    """The proxy's 2 names go to the fetch the proxy stopped, and to no other, as stored.

    ``ATTACKS`` is what a page may reach, and this is what a failure is called. A real Chrome
    runs each row, because only it shows what a marked page, a failed tunnel and a redirect
    become. Where a row needs the proxy busy with another target, the fetch's own connection
    waits at the proxy (`Gate`) until that is done. Every row then checks that the proxy did
    what the row says, so no row passes for want of the pressure it is about.
    """
    row = NAMINGS[name]
    caplog.set_level(INFO, logger="onyxweb_server")
    httpserver.expect_request("/page").respond_with_data(
        "<html><body>THE_ORIGIN_S_OWN_PAGE</body></html>",
        status=_MARKED_STATUS[row.marked],
        headers={"X-Onyxweb-Egress": row.marked} if row.marked else {},
        content_type="text/html",
    )
    closed = _port(refused_url)
    # The port of the fetch's own first connection. The URL is by IP: `localhost` also resolves
    # to ::1, which the test's allow rule refuses.
    own = closed if row.start == "down" else httpserver.port
    url = (
        f"https://127.0.0.1:{own}/" if row.start == "down" else f"http://127.0.0.1:{own}{row.start}"
    )
    gate = Gate(own if row.steps else 0)
    async with Upstream.serving("echo") as elsewhere, Upstream.serving("down") as gone:
        onward = (row.hop or "http") + f"://127.0.0.1:{gone.port}/onward"
        httpserver.expect_request("/go").respond_with_data(
            "", status=302, headers={"Location": onward}
        )
        proxy = EgressProxy(
            is_allowed=_ALLOW["reachable"], connect=gate, places=3, place_wait_s=1.0
        )
        core = ServerCore(
            egress=proxy,
            url_guard=lambda _url: None,
            config=CoreConfig(egress=True, concurrency=1),
        )
        pressure = Pressure(proxy, elsewhere.port)
        fetching: Task[object] | None = None
        seen = proxy.verdicts([url])  # the proxy's verdicts while the fetch runs
        try:
            await proxy.start()
            if row.full:
                await pressure.fill()
            began = monotonic()
            fetching = create_task(_called(core, op, url, FetchOptions(engine="shell")))
            await wait_for(gate.arrived.wait(), 20)  # the fetch is at the proxy, and waits
            for step in row.steps:
                await getattr(pressure, step)()
            gate.go.set()
            outcome = await wait_for(fetching, 40)
            took = monotonic() - began
            assert took < 15, f"{took:.1f}s: as slow as the page timing out"
            assert seen.gave("full", onward) is bool(row.hop), (
                "a redirect's target got a place, or a target nothing asked for was turned away"
            )
            assert seen.gave("full", url) is row.full, "the fetch's own host was turned away"
            assert not seen.gave("refused", url), "the fetch's own host was refused"
            assert proxy.watching == 1, "the fetch left its set of verdicts open, beside `seen`"
            failures = core.stats()["failures"]
            if row.full:
                assert httpserver.log == [], "a connection the proxy turned away reached the origin"
            if failures and op != "batch":  # a batch's log line counts its URLs, naming no failure
                lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith(op)]
                assert any(kind in line for kind in failures for line in lines), lines
        finally:
            seen.close()
            gate.go.set()
            if fetching is not None and not fetching.done():  # a line above failed first
                fetching.cancel()
                await gather(fetching, return_exceptions=True)
            await core.aclose()
    ports = {"origin": str(httpserver.port), "closed": str(closed), "onward": str(gone.port)}
    shown = _outcome(outcome) | {"failures": failures}
    check_stored("c18", f"naming_{name}", _masked(shown, ports))


@limited_to(BROWSER_S)
async def test_cancelled_fetch(httpserver: HTTPServer) -> None:
    """A fetch cancelled while its connection waits at the proxy closes its set of verdicts.

    No other test fits: every other test awaits its fetch to the end. A caller that goes away
    cancels its fetch. The set the fetch opened would otherwise stay open for good, take every
    verdict the proxy gives, and hold up to `VERDICT_MEMORY` of them. A batch closes its
    set the same way, by the `with` that opened it, so 1 route stands for both.
    """
    httpserver.expect_request("/page").respond_with_data("<html><body>PAGE</body></html>")
    # By IP: `localhost` also resolves to ::1, which the test's allow rule refuses.
    url = f"http://127.0.0.1:{httpserver.port}/page"
    gate = Gate(httpserver.port)
    proxy = EgressProxy(is_allowed=_ALLOW["reachable"], connect=gate)
    core = ServerCore(
        egress=proxy, url_guard=lambda _url: None, config=CoreConfig(egress=True, concurrency=1)
    )
    options = FetchOptions(engine="shell")
    try:
        await proxy.start()
        fetching = create_task(core.fetch(url, options))
        await wait_for(gate.arrived.wait(), 20)  # the fetch is at the proxy, and waits
        assert proxy.watching == 1, "the fetch opened no set, so this proves nothing"
        fetching.cancel()
        await gather(fetching, return_exceptions=True)
        assert fetching.cancelled()
        assert proxy.watching == 0, "the cancelled fetch left its set of verdicts open"
    finally:
        gate.go.set()
        await core.aclose()

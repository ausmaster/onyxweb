"""C18 egress guard — the server connects only to public addresses: a URL, a connection request
through the proxy, a redirect or a page's own subrequest reaches one, or is refused before any
connection is made to it.

``GUARD`` is the first layer, the URL a caller asks for: the scheme, the host, credentials, and
every address a name resolves to. ``REQUESTS`` is the second, the forward proxy the browser is
pointed at: a request (CONNECT or plain GET, well formed or not, to a public or private target)
gives a status, what the origin saw and what the proxy dialled, and a refusal is marked and
counted. The last table drives a real Chrome through a core wired to the proxy: an image, a
redirect, an https navigation and a script that each aim at a private host must never reach it.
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
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import wraps
from gc import collect, disable, enable, isenabled
from ipaddress import ip_address
from logging import DEBUG, INFO
from threading import Thread, get_ident
from time import monotonic
from tracemalloc import get_traced_memory, start, stop
from typing import Any, Final, Literal, ParamSpec, Self

import pytest
from onyxweb import FetchResult, OnyxwebError, RenderResult
from onyxweb_server.core import (
    CoreConfig,
    EgressFull,
    FetchOptions,
    OpenFileLimit,
    RaiseRefused,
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
QUICK_S: Final = 30  # seconds a test of the proxy alone may take; the slowest takes 4.4 s
BROWSER_S: Final = 120  # seconds a test that launches Chrome may take; its own waits allow 60 s
P = ParamSpec("P")
Test = Callable[P, Awaitable[None]]  # an async test function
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
    "a_name_already_in_punycode": Spelling(
        "xn--bcher-kva.test:443", "https://xn--bcher-kva.test/"
    ),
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
    "an_ipv4_literal_with_text_after_it": Spelling(
        "1.1.1.1:443", "https://1.1.1.1 x/", same=False
    ),
    # The proxy writes the target a request names compressed too.
    "an_ipv6_literal_the_request_wrote_out": Spelling(
        "[2606:4700:4700:0:0:0:0:1111]:8443", "https://[2606:4700:4700::1111]:8443/"
    ),
}


@dataclass(frozen=True)
class Naming:
    """A fetch through a core's proxy, what the proxy does meanwhile, and what the fetch is called.

    `expect` is ``page`` when the origin's own page comes back, or ``egress_full``. It is
    ``tunnel`` for the browser's own error for a failed tunnel, which is neither of the proxy's
    2 names.
    """

    expect: Literal["page", "egress_full", "tunnel"]
    # A path on the public origin, or ``down``: an https URL nothing serves.
    start: Literal["/page", "/go", "down"] = "/page"
    marked: Verdict | None = None  # the origin copies the proxy's header, with this verdict
    meanwhile: Verdict | None = None  # the proxy gives this verdict to another target meanwhile
    # The origin redirects to another port, over this scheme, with no place left.
    hop: Literal["http", "https"] | None = None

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
    "a_page_its_origin_marked_full_is_that_page": Naming("page", marked="full"),
    "a_page_its_origin_marked_refused_is_that_page": Naming("page", marked="refused"),
    # Nor when the proxy really did give that verdict in this time, to another target.
    "a_page_marked_full_while_another_target_is_turned_away": Naming(
        "page", marked="full", meanwhile="full"
    ),
    "a_page_marked_refused_while_another_target_is_refused": Naming(
        "page", marked="refused", meanwhile="refused"
    ),
    # --- nor is a fetch named for what the proxy did to another one -----------------------------
    # A host that is down fails its tunnel the way a tunnel the proxy stops does. Only the
    # proxy's own account of this fetch's host tells them apart.
    "a_host_that_is_down_while_another_target_is_turned_away": Naming(
        "tunnel", start="down", meanwhile="full"
    ),
    "a_host_that_is_down_while_another_target_is_refused": Naming(
        "tunnel", start="down", meanwhile="refused"
    ),
    # --- a redirect to a target the proxy has no place for --------------------------------------
    # Over http the proxy's own page comes back from the address it answered for, so it is named.
    "a_redirect_over_http_to_a_target_turned_away": Naming("egress_full", start="/go", hop="http"),
    # Over https the browser reports a failed tunnel and not which host it was for. Naming it
    # from anything else the proxy turned away could name the wrong fetch, so it is not named.
    "a_redirect_over_https_to_a_target_turned_away": Naming("tunnel", start="/go", hop="https"),
    # Nor is it called a refusal because the proxy refused some other target in that time.
    "a_redirect_over_https_to_a_target_turned_away_while_another_is_refused": Naming(
        "tunnel", start="/go", hop="https", meanwhile="refused"
    ),
}
# A row: what the fetch comes back as, what `stats` then counts as failed, and what its text says.
Outcome = tuple[type[object], dict[str, int], str]
_OUTCOMES: Final[dict[str, Outcome]] = {
    "page": (RenderResult, {}, "THE_ORIGIN_S_OWN_PAGE"),
    "egress_full": (EgressFull, {"egress_full": 1}, "egress proxy had no place"),
    "tunnel": (OnyxwebError, {"cdp": 1}, "ERR_TUNNEL_CONNECTION_FAILED"),
}


@dataclass(frozen=True)
class Sizing:
    """The tabs and the open-file limit a core starts with, and what it makes of them."""

    tabs: int  # `CoreConfig.concurrency`
    soft: int  # the limit as the process finds it
    hard: int
    places: int = 0  # what the core's proxy must hold; 0 when the core has no proxy
    raised_to: int | None = None  # the soft limit the core sets; None when it sets none
    says: tuple[str, ...] = ()  # fragments of the error the start raises; none when it starts
    unsaid: tuple[str, ...] = ()  # fragments that error must not carry: a way out that fails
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
    "1_tab_keeps_256_places": Sizing(1, 1024, 1024, places=256),
    "1_tab_under_a_limit_1_short": Sizing(1, 799, 4096, places=256, raised_to=800),
    "3_tabs_keep_256_places": Sizing(3, 863, 4096, places=256, raised_to=864),
    "the_default_4_tabs_fit_a_limit_of_1024": Sizing(4, 1024, 1024, places=256),
    "the_default_4_tabs_under_a_limit_1_short": Sizing(4, 895, 4096, places=256, raised_to=896),
    "a_limit_that_is_just_enough_is_left_alone": Sizing(10, 1856, 1856, places=640),
    "a_soft_limit_too_low_is_raised_to_what_the_places_need": Sizing(
        10, 1024, 524288, places=640, raised_to=1856
    ),
    "a_soft_limit_1_short_is_raised": Sizing(10, 1855, 1856, places=640, raised_to=1856),
    "a_hard_limit_of_none_allows_the_raise": Sizing(
        10, 1024, RLIM_INFINITY, places=640, raised_to=1856
    ),
    "a_soft_limit_of_none_is_left_alone": Sizing(10, RLIM_INFINITY, RLIM_INFINITY, places=640),
    # A proxy the caller passes keeps its places. Its room is 2 sockets for each of them, and
    # the waiting connections of the core's tabs: 16 + 320 + 256.
    "a_proxy_of_the_caller_s_gets_its_room_too": Sizing(
        10, 400, 4096, places=8, raised_to=592, own=8
    ),
    # --- a start that cannot make room says so, and names the limit and each way out that works -
    "a_hard_limit_too_low_is_reported": Sizing(
        10,
        1024,
        1024,
        says=(
            "640 places need 1856 open files",
            "may open 1024",
            "(RLIMIT_NOFILE); raise that limit, or lower ONYXWEB_SERVER_CONCURRENCY",
            "each tab over 4 takes 160 open files, and each of the first 4 takes 32",
        ),
    ),
    "a_hard_limit_1_short_is_reported": Sizing(10, 1024, 1855, says=("may open 1855",)),
    # Fewer tabs is a way out only while 1 tab would fit: 1 tab needs 800.
    "a_hard_limit_no_tab_count_fits_offers_no_fewer_tabs": Sizing(
        10,
        799,
        799,
        says=(
            (
                "may open 799 (RLIMIT_NOFILE); raise that limit, since 1 tab alone needs 800 open "
                "files."
            ),
        ),
        unsaid=("ONYXWEB_SERVER_CONCURRENCY",),
    ),
    # A refused raise fails at a cap the system sets below the hard limit (on macOS,
    # `kern.maxfilesperproc`). That cap is the limit to raise, and no call reads it. The hard limit
    # is the most the process can reach, and the 800 open files of 1 tab fit under it here. So fewer
    # tabs is a way out that can work.
    "a_raise_the_system_refuses_is_reported": Sizing(
        10,
        256,
        RLIM_INFINITY,
        says=(
            (
                "640 places need 1856 open files, and the system refused to raise this "
                "process's limit (RLIMIT_NOFILE) from 256 to 1856; raise the system's cap on "
                "open files per process, or lower ONYXWEB_SERVER_CONCURRENCY"
            ),
            "each tab over 4 takes 160 open files",
        ),
        unsaid=("1 tab alone", "may open"),
        refused=True,
    ),
    "a_raise_refused_under_a_hard_limit_offers_fewer_tabs": Sizing(
        10,
        256,
        4096,
        says=("from 256 to 1856", "or lower ONYXWEB_SERVER_CONCURRENCY: each tab"),
        unsaid=("1 tab alone",),
        refused=True,
    ),
    # 1 tab is the floor, so fewer tabs is no way out of a refused raise. The need is already
    # what 1 tab needs, so the text does not say it twice.
    "a_raise_refused_at_1_tab_offers_no_fewer_tabs": Sizing(
        1,
        256,
        RLIM_INFINITY,
        says=("from 256 to 800; raise the system's cap on open files per process.",),
        unsaid=("ONYXWEB_SERVER_CONCURRENCY", "1 tab alone"),
        refused=True,
    ),
    # A proxy the caller passes keeps its places whatever the tabs, so no tab takes 160 there.
    "a_proxy_of_the_caller_s_offers_fewer_tabs_alone": Sizing(
        10,
        400,
        500,
        says=("8 places need 592", "may open 500", "or lower ONYXWEB_SERVER_CONCURRENCY."),
        unsaid=("each tab",),
        own=8,
    ),
    "a_proxy_of_the_caller_s_no_tab_count_fits": Sizing(
        1,
        400,
        500,
        says=("256 places need 800 open files", "may open 500 (RLIMIT_NOFILE); raise that limit."),
        unsaid=("ONYXWEB_SERVER_CONCURRENCY", "1 tab alone"),
        own=256,
    ),
    # --- and a core with no proxy needs no room -------------------------------------------------
    "with_the_proxy_off_no_limit_is_read": Sizing(10, 64, 64, proxied=False),
    # Windows has no open-file limit: a limit too low anywhere else is not read there.
    "on_windows_no_limit_is_read": Sizing(10, 64, 64, places=640, windows=True),
}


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


def limited_to(seconds: float) -> Callable[[Test[P]], Test[P]]:
    """Give an async test a time limit, so that a hang fails and does not stall the suite."""

    def limit(test: Test[P]) -> Test[P]:
        @wraps(test)
        async def limited(*args: P.args, **kwargs: P.kwargs) -> None:
            async with timeout(seconds):
                await test(*args, **kwargs)

        return limited

    return limit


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


@limited_to(QUICK_S)
async def test_eviction() -> None:
    """With every place held, a newcomer takes the place of the tunnel silent longest.

    A row of ``REQUESTS`` is a request on an idle proxy. This needs every place held and time
    to pass, so it stands alone. The 3 tunnels are opened in one order and used in another: the
    oldest, the newest and the one silent longest are 3 different tunnels.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=3, evict_floor_s=0.4, place_wait_s=5)
        await proxy.start()
        try:
            oldest = await Tunnel.through(proxy, origin.port)
            quiet = await Tunnel.through(proxy, origin.port)
            newest = await Tunnel.through(proxy, origin.port)
            assert await oldest.echo() == b"ping"  # the oldest tunnel is now the last one used
            await sleep(0.6)  # all 3 are past the floor; `quiet` has been silent longest
            began = monotonic()
            newcomer = await Tunnel.through(proxy, origin.port)
            assert monotonic() - began < 2, "it waited out the clock instead of taking a place"
            assert await quiet.rest() == b"", "the tunnel silent longest was not closed"
            for kept in (oldest, newest, newcomer):
                assert await kept.echo(b"still here") == b"still here"
            assert (proxy.evictions, proxy.turned_away, proxy.held) == (1, 0, 3)
        finally:
            await proxy.aclose()


@limited_to(QUICK_S)
async def test_eviction_again() -> None:
    """Making room is not spent by its first use: each later newcomer gets a place the same way.

    Every test around it closes a single tunnel on its proxy, and a proxy that could do it only
    once would pass them all. Here 3 connections come in turn to a proxy with 1 place. The
    second takes the first's place, and the third takes the second's.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=1, evict_floor_s=0.3, place_wait_s=3)
        await proxy.start()
        try:
            first = await Tunnel.through(proxy, origin.port)
            began = monotonic()
            second = await Tunnel.through(proxy, origin.port)
            third = await Tunnel.through(proxy, origin.port)
            took = monotonic() - began
            assert took < 2, f"{took:.2f}s: one of them waited out the clock for its place"
            assert await first.rest() == b""
            assert await second.rest() == b""
            assert await third.echo() == b"ping"
            assert (proxy.evictions, proxy.turned_away, proxy.held) == (2, 0, 1)
        finally:
            await proxy.aclose()


@pytest.mark.parametrize("apart", [0.0, 0.4], ids=["ripe_together", "ripe_one_after_the_other"])
@limited_to(QUICK_S)
async def test_turns(apart: float) -> None:
    """Connections waiting at once each get a place, and the one that came first gets the first.

    A single waiting connection cannot show whose turn it is. Here 2 tunnels hold both places
    and 2 connections wait for them. When both tunnels pass the floor together, both are closed
    and both connections served. When one passes it `apart` seconds before the other, the place
    it frees must go to the connection that has waited longest.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=2, evict_floor_s=0.6, place_wait_s=5)
        await proxy.start()
        try:
            early = await Tunnel.through(proxy, origin.port)
            late = await Tunnel.through(proxy, origin.port)
            first = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.waiting == 1)
            second = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.waiting == 2)
            if apart:
                await sleep(apart)
                assert await late.echo() == b"ping"  # `late` is silent only from here

            async def served(tunnel: Tunnel) -> float:
                await tunnel.answered()
                return monotonic()

            at_first, at_second = await gather(served(first), served(second))
            assert (first.status, second.status) == (200, 200), (first.head, second.head)
            if apart:
                gap = at_second - at_first
                assert gap > apart / 2, f"the first to wait was served {-gap:.2f}s after the second"
            assert await early.rest() == b""
            assert await late.rest() == b""
            assert [await t.echo() for t in (first, second)] == [b"ping", b"ping"]
            assert (proxy.evictions, proxy.turned_away, proxy.held) == (2, 0, 2)
        finally:
            await proxy.aclose()


@limited_to(QUICK_S)
async def test_floor() -> None:
    """A connection that finds only younger silence waits, and gets the place when one ripens.

    This is the floor seen from the other side. The newcomer comes when the tunnel is part of
    the way to the floor. The floor is longer than the newcomer's own wait, as in the numbers
    the server ships. The newcomer is served, so the tunnel was closed: not before the floor,
    and not as late as the wait running out.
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


@limited_to(QUICK_S)
async def test_late_tunnel() -> None:
    """A connection that finds every place held, and no tunnel open yet, still gets a place.

    The wait in `test_floor` is timed from a tunnel that was already silent. Here the place is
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


@limited_to(QUICK_S)
async def test_slow_answer() -> None:
    """A tunnel silent for less than the floor survives a full proxy, and its answer arrives.

    The proxy cannot tell a tunnel that waits on an answer from an idle one, so only the floor
    protects it. This runs at the floor the proxy ships with. It asks first, so the waiting
    tunnel is the one silent longest: any eviction here would take it. The answer comes after
    1 s. The floor itself must stay above the 25 s a slow page was measured to take.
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
            assert await wait_for(asking.reader.readexactly(10), 5) == b"a question", (
                "the slow answer was cut"
            )
            assert await idle.echo(b"x") == b"x"
            assert (proxy.evictions, proxy.turned_away) == (0, 1)
            assert EVICT_FLOOR_S > 25, "an answer that takes 25 s would be cut under pressure"
        finally:
            await proxy.aclose()


@pytest.mark.parametrize("name", list(FLOORS))
@limited_to(QUICK_S)
async def test_budget_floor(name: str) -> None:
    """A core's proxy never closes a tunnel silent for less than the longest navigation budget.

    A caller may ask a core to wait longer for a page than the proxy's own floor. The tunnel
    that page's answer comes through is silent all that time. The answer here takes 1.2 s:
    longer than the shorter of the row's 2 numbers, and inside the longer. A newcomer presses
    for the place meanwhile, and the answer must arrive.

    Once the tunnel has been silent for the longer of the 2, it is closed for a newcomer like
    any other. So the floor follows the budget, and is not only out of reach. No browser is
    built, because the core is never asked to fetch.
    """
    floor, budget_ms = FLOORS[name]
    async with Upstream.serving("echo", delay=1.2) as origin:
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"], places=1, evict_floor_s=floor, place_wait_s=1.0
        )
        core = ServerCore(egress=proxy, config=CoreConfig(egress=True, max_timeout_ms=budget_ms))
        try:
            await proxy.start()
            asking = await Tunnel.through(proxy, origin.port)
            asking.writer.write(b"a question")
            await asking.writer.drain()

            async def arrival() -> float:
                assert await wait_for(asking.reader.readexactly(10), 5) == b"a question"
                return monotonic()

            arriving = create_task(arrival())
            await sleep(0.5)  # silent for longer than the shorter of the 2 numbers
            turned = await (await Tunnel.dial(proxy, origin.port)).answered()
            answered_at: float | None = None
            with suppress(IncompleteReadError):  # the tunnel closed under the answer: said below
                answered_at = await arriving
            assert answered_at is not None, "the slow answer was cut"
            assert turned.status == 503, "the newcomer was given the place of a waiting tunnel"
            assert proxy.evictions == 0

            await sleep(1.2)
            newcomer = await Tunnel.through(proxy, origin.port)  # waits for the floor, then in
            silent = monotonic() - answered_at
            assert 1.7 < silent < 3.0, f"closed after {silent:.2f}s of silence, not after 2 s"
            assert await asking.rest() == b""
            assert await newcomer.echo(within=5) == b"ping"
            assert (proxy.evictions, proxy.turned_away) == (1, 1)
        finally:
            await core.aclose()
            await proxy.aclose()


@limited_to(QUICK_S)
async def test_turn_away() -> None:
    """With nothing to close, the wait for a place is bounded, and its failure says "full".

    This is the proxy's only answer that is neither the origin's nor a refusal. A connection
    that waits and is given a place a tunnel leaves is the positive control: waiting is not
    failing.
    """
    async with Upstream.serving("echo") as origin:
        connects = Connects()
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"], connect=connects, places=1, place_wait_s=1.0
        )
        await proxy.start()
        try:
            held = await Tunnel.through(proxy, origin.port)
            target = f"https://127.0.0.1:{origin.port}/"
            verdicts = proxy.verdicts([target])
            since = monotonic()
            turned = await (await Tunnel.dial(proxy, origin.port)).answered()
            waited = monotonic() - since
            assert turned.status == 503, turned.head
            assert b"X-Onyxweb-Egress: full" in turned.head
            assert REFUSED_HEADER not in turned.head
            body = await turned.rest()
            assert b"egress proxy is full" in body
            # The condition and the way out are 1 sentence.
            assert b"got none; fetch fewer pages at once." in body, body
            assert 0.9 < waited < 4, f"turned away after {waited:.2f}s, not after its 1 s wait"
            assert (proxy.turned_away, proxy.evictions, proxy.refusals) == (1, 0, 0)
            assert len(connects.calls) == 1, "the proxy dialled for a connection it turned away"
            assert verdicts.gave("full", target)
            with proxy.verdicts([target]) as later:
                assert not later.gave("full", target), "a verdict from before counts"
            assert not verdicts.gave("full", f"https://127.0.0.2:{origin.port}/")
            assert not verdicts.gave("refused", target)
            verdicts.close()
            assert await held.echo() == b"ping", "the held tunnel did not survive"

            waiting = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.waiting == 1)
            held.writer.close()  # its place comes free while the other waits
            assert (await waiting.answered()).status == 200
            assert (proxy.turned_away, proxy.waiting, proxy.held) == (1, 0, 1)
        finally:
            await proxy.aclose()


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
            return [
                n for n in (1, 2, 3, 4, 9) if verdicts.gave("refused", f"https://10.0.0.{n}/")
            ]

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


@limited_to(QUICK_S)
async def test_one_place() -> None:
    """Eviction closes the browser's socket and the origin's, and gives back exactly 1 place.

    The place is counted from outside. After an eviction the proxy still serves as many
    connections as it has places and no more. Once they are gone, it serves as many again.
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
            # A single place came back: a third connection still has none.
            assert (await (await Tunnel.dial(proxy, origin.port)).answered()).status == 503, (
                "the eviction gave back more than its place"
            )

            for tunnel in (busy, newcomer):
                tunnel.writer.close()
            await _until(lambda: proxy.held == 0 and origin.open == 0)
            # And it was given back: both places serve again, and no third does.
            again = [await Tunnel.through(proxy, origin.port) for _ in range(2)]
            assert [await t.echo() for t in again] == [b"ping", b"ping"]
            assert (await (await Tunnel.dial(proxy, origin.port)).answered()).status == 503
            assert (proxy.held, proxy.evictions, proxy.turned_away) == (2, 1, 2)
        finally:
            await proxy.aclose()


@limited_to(QUICK_S)
async def test_stalled_eviction() -> None:
    """Eviction closes both sockets at once, also when neither peer is reading.

    A close that waits for its buffer to drain never finishes on a peer that has stopped
    reading, and the socket stays open behind it. Both ends here are plain sockets the test
    holds and never reads. More is written into the tunnel than the buffers along it take.
    """

    async def gone(sock: socket.socket, within: float = 3) -> bool:
        """Tell whether the other end of `sock` is closed within `within` seconds.

        A closed end refuses a write. An end that is only stalled queues it or leaves it waiting.
        """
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
                listening.settimeout(0)
                browser.settimeout(0)
                await loop.sock_sendall(
                    browser,
                    f"CONNECT 127.0.0.1:{listening.getsockname()[1]} HTTP/1.1\r\n\r\n".encode(),
                )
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
                    assert await gone(browser), "the browser's socket was left open, undrained"
                    assert await gone(origin), "the origin's socket was left open, undrained"
        finally:
            await proxy.aclose()


@limited_to(QUICK_S)
async def test_handover() -> None:
    """A place goes to the next connection only once the tunnel that held it runs nothing more.

    A place counts what the proxy is running. A place handed on while the old tunnel still has
    a task copying bytes is more than the count says. The hand-over is watched for on every
    turn of the event loop, and the tunnel's tasks are looked for in that same turn. The 2
    tasks of the open tunnel are the positive control: the look does see them.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(is_allowed=_ALLOW["local"], places=1, evict_floor_s=0.3, place_wait_s=5)
        await proxy.start()
        try:
            old = await Tunnel.through(proxy, origin.port)
            assert len(_pipes()) == 2, "the look does not see a tunnel's tasks"
            newcomer = await Tunnel.dial(proxy, origin.port)
            await _until(lambda: proxy.waiting == 1)
            deadline = monotonic() + 5
            while proxy.waiting:  # until the place is handed on
                assert monotonic() < deadline, "the newcomer was never given a place"
                await sleep(0)
            assert _pipes() == [], "the place was handed on while the old tunnel still ran"
            assert (await newcomer.answered()).status == 200
            assert await old.rest() == b""
            assert (proxy.evictions, proxy.turned_away) == (1, 0)
        finally:
            await proxy.aclose()


@pytest.mark.parametrize("stalled", ["browser", "origin"])
@limited_to(QUICK_S)
async def test_flushing_close(stalled: Literal["browser", "origin"]) -> None:
    """`aclose` closes the socket of a connection that is over but still owes its peer bytes.

    A connection that ends is closed gracefully, so what the proxy still holds for its peer is
    delivered first. A peer that never reads keeps that socket open for good, and from Python
    3.12 a server that closes waits for it. Both ends here are plain sockets the test holds,
    and the `stalled` one never reads. The other sends until the proxy holds bytes it cannot
    deliver. Then both ends finish the tunnel.
    """
    loop = get_running_loop()
    proxy = _Recorded(is_allowed=_ALLOW["local"])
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
                quiet, sender = (browser, origin) if stalled == "browser" else (origin, browser)
                undelivered = proxy.sockets[1 if stalled == "origin" else 0].transport
                began = monotonic()
                while not undelivered.get_write_buffer_size():  # until it cannot be delivered
                    assert monotonic() - began < 20, f"the {stalled}'s end never filled"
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


@limited_to(QUICK_S)
async def test_stats() -> None:
    """`stats` (which ``/health`` answers with) shows places held, waiting, evicted, turned away.

    The counters move only on a proxy under pressure, which no core row makes. The core is
    never asked to fetch, so no browser is built. Its longest navigation budget is scaled down
    with the proxy's floor, which the core would otherwise raise to it.
    """
    async with Upstream.serving("echo") as origin:
        proxy = EgressProxy(
            is_allowed=_ALLOW["local"], places=2, evict_floor_s=1.5, place_wait_s=0.5
        )
        core = ServerCore(egress=proxy, config=CoreConfig(egress=True, max_timeout_ms=1500))

        def counts() -> tuple[int, ...]:
            stats = core.stats()
            return tuple(
                stats[f"egress_{name}"]
                for name in ("places", "held", "waiting", "evictions", "turned_away")
            )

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
    """A core gives its proxy 64 places a tab and 256 at least, and makes room among its files.

    A row of ``REQUESTS`` is a request through a proxy. This is the proxy a core starts with,
    before any request. The process's own limit is replaced here, because a test must not
    raise the limit of the run it is part of. No browser is built, because the core is never
    asked to fetch.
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
    if row.says:
        with pytest.raises(OpenFileLimit) as told:
            ServerCore(config=config, egress=own)
        assert isinstance(told.value, RaiseRefused) is row.refused, repr(told.value)
        for fragment in row.says:
            assert fragment in str(told.value), str(told.value)
        for fragment in row.unsaid:
            assert fragment not in str(told.value), str(told.value)
        assert raised == [], "a start that failed changed the limit"
        return
    core = ServerCore(config=config, egress=own)
    try:
        assert core.stats()["egress_places"] == row.places
        assert bool(read) is row.reads, "the limit was read with no proxy or on Windows, or unread"
        assert raised == ([(row.raised_to, row.hard)] if row.raised_to else [])
        # A process that changes its own limit says so, once, and says nothing when it does not.
        assert [r.getMessage() for r in caplog.records if "open-file limit" in r.getMessage()] == (
            [
                (
                    f"raised the open-file limit from {row.soft} to {row.raised_to} "
                    f"for {row.places} egress places"
                )
            ]
            if row.raised_to
            else []
        )
        # A limit read is logged at debug with what the places need, raised or not. That is 2
        # open files for each place, 32 for each tab and 256 more.
        needed = 2 * row.places + 32 * row.tabs + 256
        fits = [r for r in caplog.records if "open files needed" in r.getMessage()]
        assert [(r.levelno, r.getMessage()) for r in fits] == (
            [
                (
                    DEBUG,
                    (
                        f"{row.places} egress places: {needed} open files needed, "
                        f"soft limit {row.soft}, hard limit {row.hard}"
                    ),
                )
            ]
            if read
            else []
        )
    finally:
        await core.aclose()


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
    # The fetch itself must raise `Refused("refused_url")`.
    refused: bool = field(default=False, kw_only=True)
    # The browser aims at the private host, and the fetch is not refused.
    probes: bool = field(default=False, kw_only=True)
    # The fetch fails as the browser's own error, and is not named a refusal.
    down: bool = field(default=False, kw_only=True)
    wait_ms: int = 0
    shows: tuple[str, ...] = ()  # fragments the fetched page must carry
    extra: dict[str, str] = field(default_factory=dict)  # more public paths: path -> html
    # The page aims UDP at the private host, which the proxy never sees.
    udp: bool = field(default=False, kw_only=True)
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
    # Over https the browser reports a failed tunnel, and not which host it was for. The proxy
    # refused the address all the same, so the row checks that too.
    "a_redirect_over_https_to_a_private_host_is_the_browser_s_error": Attack(
        "", start="/go_tls", down=True, probes=True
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
    httpserver.expect_request("/go_tls").respond_with_data(
        "", status=302, headers={"Location": f"https://127.0.0.2:{secret.port}/secret"}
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
        assert proxy.watching == 0, "the fetch left its set of verdicts open"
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


@pytest.mark.parametrize("op", ["fetch", "batch", "fetch_all"])
@pytest.mark.parametrize("scheme", ["http", "https"])
@limited_to(BROWSER_S)
async def test_full_fetch(
    httpserver: HTTPServer,
    caplog: pytest.LogCaptureFixture,
    scheme: Literal["http", "https"],
    op: Literal["fetch", "batch", "fetch_all"],
) -> None:
    """A real Chrome whose own connection is turned away fails the fetch as `EgressFull`.

    Only a real browser shows what its turned-away connection becomes. Over http that is the
    proxy's 503 as a page, and over https a tunnel failure. Neither may reach a caller as the
    origin's answer, a browser fault or a timeout. The same URL with a place free is the
    control. Over https that is the dead port's own failure, which is not the proxy being full.
    """
    caplog.set_level(INFO, logger="onyxweb_server")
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
            url_guard=lambda _url: None,
            config=CoreConfig(egress=True, concurrency=1),
        )
        options = FetchOptions(engine="shell")
        outcome: object
        try:
            await proxy.start()
            holding = [await Tunnel.through(proxy, origin.port) for _ in range(proxy.places)]
            began = monotonic()
            if op == "batch":
                [outcome] = await core.batch([url], options)
            else:
                with pytest.raises(Refused) as raised:
                    await getattr(core, op)(url, options)
                outcome = raised.value
            took = monotonic() - began
            assert isinstance(outcome, EgressFull), repr(outcome)
            assert outcome.code == "egress_full"
            assert "egress proxy had no place for 127.0.0.1" in str(outcome)
            assert "long enough to close; fetch fewer pages at once" in str(outcome), (
                "the failure names no way out, or not in the sentence of its cause"
            )
            assert took < 15, f"{took:.1f}s: as slow as the page timing out"
            assert proxy.watching == 0, "the fetch left its set of verdicts open"
            stats = core.stats()
            assert stats["failures"] == {"egress_full": 1}
            assert stats["egress_turned_away"] >= 1
            assert stats["egress_refusals"] == 0
            assert httpserver.log == [], "a connection the proxy turned away reached the origin"
            if op != "batch":  # a batch's log line counts its URLs; it names no failure of one
                calls = [r.getMessage() for r in caplog.records if r.getMessage().startswith(op)]
                assert any("egress_full" in line for line in calls), calls

            for tunnel in holding:
                tunnel.writer.close()
            await _until(lambda: origin.open == 0)
            if scheme == "http":
                assert "PUBLIC_OK" in (await core.fetch(url, options)).html
            else:
                with pytest.raises(OnyxwebError) as down:
                    await core.fetch(url, options)
                assert "ERR_TUNNEL_CONNECTION_FAILED" in str(down.value)
        finally:
            await core.aclose()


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
    httpserver: HTTPServer, monkeypatch: pytest.MonkeyPatch, scheme: Literal["http", "https"]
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
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed = sock.getsockname()[1]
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


@pytest.mark.parametrize("op", ["fetch", "batch"])
@pytest.mark.parametrize("name", list(NAMINGS))
@limited_to(BROWSER_S)
async def test_naming(httpserver: HTTPServer, name: str, op: Literal["fetch", "batch"]) -> None:
    """The proxy's 2 names go to the fetch the proxy stopped, and to no other.

    ``ATTACKS`` is what a page may reach, and this is what a failure is called. A real Chrome
    runs each row, because only it shows what a marked page, a failed tunnel and a redirect
    become. Where a row needs the proxy busy with another target, the fetch's own connection
    waits at the proxy (`Gate`) until that is done. Every row then checks that the proxy did
    what the row says, so no row passes for want of the pressure it is about.
    """
    row = NAMINGS[name]
    httpserver.expect_request("/page").respond_with_data(
        "<html><body>THE_ORIGIN_S_OWN_PAGE</body></html>",
        status=_MARKED_STATUS[row.marked],
        headers={"X-Onyxweb-Egress": row.marked} if row.marked else {},
        content_type="text/html",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed = sock.getsockname()[1]
    onward = (row.hop or "http") + f"://127.0.0.1:{closed}/onward"
    httpserver.expect_request("/go").respond_with_data("", status=302, headers={"Location": onward})
    # The port of the fetch's own first connection. The URL is by IP: `localhost` also resolves
    # to ::1, which the test's allow rule refuses.
    own = closed if row.start == "down" else httpserver.port
    url = (
        f"https://127.0.0.1:{own}/"
        if row.start == "down"
        else f"http://127.0.0.1:{own}{row.start}"
    )
    gate = Gate(own if row.steps else 0)
    async with Upstream.serving("echo") as elsewhere:
        proxy = EgressProxy(
            is_allowed=_ALLOW["reachable"], connect=gate, places=3, place_wait_s=1.0
        )
        core = ServerCore(
            egress=proxy,
            url_guard=lambda _url: None,
            config=CoreConfig(egress=True, concurrency=1),
        )
        options = FetchOptions(engine="shell")
        pressure = Pressure(proxy, elsewhere.port)
        outcome: object
        fetching: Task[object] | None = None
        seen = proxy.verdicts([url])  # the proxy's verdicts while the fetch runs
        try:
            await proxy.start()
            fetching = create_task(
                core.batch([url], options) if op == "batch" else core.fetch(url, options)
            )
            await wait_for(gate.arrived.wait(), 20)  # the fetch is at the proxy, and waits
            for step in row.steps:
                await getattr(pressure, step)()
            gate.go.set()
            try:
                outcome = await wait_for(fetching, 40)
            except (Refused, OnyxwebError) as err:
                outcome = err
            outcome = outcome[0] if isinstance(outcome, list) else outcome  # a batch's only item

            assert seen.gave("full", onward) is bool(row.hop), (
                "a redirect's target got a place, or a target nothing asked for was turned away"
            )
            assert not seen.gave("full", url), "the fetch's own host was turned away"
            assert not seen.gave("refused", url), "the fetch's own host was refused"
            kind, counted, says = _OUTCOMES[row.expect]
            assert isinstance(outcome, kind), repr(outcome)
            assert says in getattr(outcome, "html", str(outcome))
            assert core.stats()["failures"] == counted
            assert proxy.watching == 1, "the fetch left its set of verdicts open, beside `seen`"
            if row.expect == "page":
                assert getattr(outcome, "status_code", None) == _MARKED_STATUS[row.marked]
        finally:
            seen.close()
            gate.go.set()
            if fetching is not None and not fetching.done():  # a line above failed first
                fetching.cancel()
                await gather(fetching, return_exceptions=True)
            await core.aclose()


@pytest.mark.parametrize("op", ["fetch", "batch"])
@limited_to(BROWSER_S)
async def test_cancelled_fetch(httpserver: HTTPServer, op: Literal["fetch", "batch"]) -> None:
    """A fetch cancelled while its connection waits at the proxy closes its set of verdicts.

    No other test fits: every other test awaits its fetch to the end. A caller that goes away
    cancels its fetch. The set the fetch opened would otherwise stay open for good, take every
    verdict the proxy gives, and hold up to `VERDICT_MEMORY` of them.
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
        fetching = create_task(
            core.batch([url], options) if op == "batch" else core.fetch(url, options)
        )
        await wait_for(gate.arrived.wait(), 20)  # the fetch is at the proxy, and waits
        assert proxy.watching == 1, "the fetch opened no set, so this proves nothing"
        fetching.cancel()
        await gather(fetching, return_exceptions=True)
        assert fetching.cancelled()
        assert proxy.watching == 0, "the cancelled fetch left its set of verdicts open"
    finally:
        gate.go.set()
        await core.aclose()

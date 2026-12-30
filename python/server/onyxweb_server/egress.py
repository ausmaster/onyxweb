"""Egress guard: the address rule, and the forward proxy that applies it to the browser.

The URL guard checks the address a caller asked for. It cannot see a redirect, a name that
resolves differently a second time, or a request a page's own script makes. The proxy closes all
three: the browser is pointed at it, so every connection Chrome makes, for any reason, is resolved
here, checked here, and made here to the address that was checked.

It speaks the two forms an HTTP proxy is asked for. ``CONNECT host:port`` is checked, connected,
answered ``200`` and then relayed as bytes (TLS runs end to end through it). A plain
``GET http://host/path`` is checked, rewritten to origin form with ``Connection: close`` so the
connection carries that one request and no later one can reach another host, and relayed.
A target that resolves to any non-public address is refused with a ``403`` marked
``X-Onyxweb-Egress: refused``, before a socket to it is opened.
"""

from __future__ import annotations

import socket
from asyncio import (
    FIRST_COMPLETED,
    CancelledError,
    Future,
    IncompleteReadError,
    LimitOverrunError,
    Server,
    StreamReader,
    StreamWriter,
    Task,
    WriteTransport,
    create_task,
    current_task,
    gather,
    get_running_loop,
    open_connection,
    sleep,
    start_server,
    timeout,
    to_thread,
    wait,
)
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from http import HTTPStatus
from ipaddress import IPv4Address, IPv6Address, ip_address
from logging import getLogger
from operator import attrgetter
from queue import Empty, SimpleQueue
from time import monotonic
from typing import Final, Literal, Self, get_args
from urllib.parse import urlsplit
from weakref import WeakSet, finalize

log = getLogger("onyxweb_server")

Address = IPv4Address | IPv6Address
Streams = tuple[StreamReader, StreamWriter]
Verdict = Literal["refused", "full"]  # the proxy's verdicts, as `REFUSED_HEADER` carries them
Given = tuple[Verdict, str, int]  # a verdict, and the host and port the proxy gave it for
Target = tuple[str, int]  # a host as `spelled` writes it, and a port
Note = Callable[[Verdict, str, int], None]  # records a verdict the proxy gave a host and port
Closer = Callable[["Verdicts"], None]  # takes a set of verdicts off its proxy
Track = Callable[[WriteTransport], None]  # adds a socket to those the proxy closes
Waiter = Future[None]  # a connection waiting for a place: done once it is handed one

REFUSED_HEADER: Final = "X-Onyxweb-Egress"
MAX_HEAD: Final = 16 * 1024  # bytes of request line and headers
HEAD_TIMEOUT_S: Final = 10  # to receive that head
CONNECT_TIMEOUT_S: Final = 10  # to open the outbound connection
GRACE_S: Final = 5  # the other direction of a relay may drain this long after one ends
CHUNK: Final = 64 * 1024
MAX_CONNECTIONS: Final = 256  # places of a proxy built bare, and the fewest a core gives its own
# A tunnel silent for less than this is never closed to make room. A tunnel waiting on a slow
# answer and one a browser keeps for reuse both carry nothing, so silence is all the proxy sees.
# A fetch waits 30 s for its page by default, so a tunnel silent that long holds no answer.
# Whoever lets a fetch wait longer raises `EgressProxy.evict_floor_s` to match, as the core does.
EVICT_FLOOR_S: Final = 30  # seconds
# Longest a connection waits for a place when no tunnel may be closed. It is shorter than a
# fetch's 30 s, so the fetch fails as the proxy being full, not as its page timing out.
PLACE_WAIT_S: Final = 10  # seconds
# The proxy keeps every verdict for a target an open set holds as its own. Of the verdicts for
# any other target, a redirect's or another page's request, it keeps the last this many, once
# for all sets.
VERDICT_MEMORY: Final = 1024  # verdicts; 1024 take about 290 KiB (tracemalloc)
# The characters of an IPv4 host in any form a URL parser reads: `[0-9a-fx.]+`.
_IPV4_FORMS: Final = frozenset("0123456789abcdefx.")

REASONS: Final = {
    200: "Connection Established",
    400: "Bad Request",
    403: "Forbidden",
    431: "Request Header Fields Too Large",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


def is_public(address: Address) -> bool:
    """Whether `address` is one the server may connect to: global, and none of the special kinds."""
    # Before Python 3.11.10 a mapped ::ffff:a.b.c.d escaped the IPv4 private ranges; judge the
    # embedded IPv4. No test can show it here, because this interpreter already does.
    address = getattr(address, "ipv4_mapped", None) or address
    return not (
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or address.is_loopback
        or address.is_link_local
    )


def resolve_host(host: str) -> list[Address]:
    """Every address `host` names; a name that is not an IP literal is resolved.

    Raises:
        OSError: If the name cannot be resolved.
    """
    try:
        return [ip_address(host)]
    except ValueError:
        pass
    # Decimal (2130706433) and octal (0177.0.0.1) forms are names to Python but 127.0.0.1
    # to Chrome, so anything that is not a plain literal goes through the resolver.
    found = socket.getaddrinfo(host, None)
    return [ip_address(str(info[4][0]).split("%")[0]) for info in found]


def spelled(host: str) -> str:
    """Write `host` the one way the proxy compares hosts: lower case, no trailing dot, IDNA.

    An IP address is written as a browser sends it. An IPv6 literal is compressed, and an
    IPv4-mapped one is written dotted on every Python. An IPv4 host in a short, octal, hex or
    1-number form is read as a URL parser reads it (`inet_aton`), and written in full. The
    standard codec follows IDNA 2003. The few names later rules map differently (``ß``, a final
    sigma) stay apart, and a name the codec cannot carry stays as it is written.
    """
    host = host.lower().rstrip(".")
    with suppress(ValueError):
        address = ip_address(host)
        mapped = getattr(address, "ipv4_mapped", None)
        return f"::ffff:{mapped}" if mapped else address.compressed
    if host and set(host) <= _IPV4_FORMS:
        with suppress(OSError):  # a name of hex letters, such as `cafe`, is no address
            return str(IPv4Address(socket.inet_aton(host)))
    with suppress(UnicodeError):
        host = host.encode("idna").decode("ascii")
    return host


def _target(url: str) -> Target | None:
    """Return the host and port a connection for `url` goes to; None without a host or a port."""
    try:
        parts = urlsplit(url)
        port = parts.port or (80 if parts.scheme == "http" else 443)
    except ValueError:
        return None
    return (spelled(parts.hostname), port) if parts.hostname else None


class _Record:
    """The proxy's verdicts, kept once for every set open on it.

    Each verdict is numbered as it is given. A verdict for a target some open set holds as its
    own is kept for as long as one does. Of the rest, the last `VERDICT_MEMORY` are kept. A set
    reads the record and counts only what was numbered after its opening, so a verdict costs 1
    write however many sets are open.
    """

    given: int  # verdicts given so far; a verdict's number is this count once it is noted
    _watched: Counter[Target]  # targets open sets hold as their own, with how many sets do
    _own: dict[Given, int]  # the last number of each verdict for a watched target
    _recent: dict[Given, int]  # the last number of each of the last verdicts, oldest first
    # Targets of sets closed or collected, to let go of on the proxy's own thread. The collector
    # runs a set's finalizer in whichever thread it runs in, so the finalizer only queues.
    _released: SimpleQueue[frozenset[Target]]

    def __init__(self) -> None:
        """Start with nothing given and nothing watched."""
        self.given = 0
        self._watched = Counter()
        self._own = {}
        self._recent = {}
        self._released = SimpleQueue()

    def __let_go(self) -> None:
        """Let go of the targets of each set closed or collected since the last call."""
        with suppress(Empty):
            while True:
                self.unwatch(self._released.get_nowait())

    def note(self, given: Given) -> None:
        """Give `given` the next number, and keep it.

        It first lets go of the targets of sets closed or collected since the last use.
        """
        # Let go of what closed or collected sets held
        self.__let_go()
        # Number it, and keep it for as long as a set holds its target
        self.given += 1
        if given[1:] in self._watched:
            self._own[given] = self.given
        # Keep it among the last, entered again at the end so the oldest stays first
        self._recent.pop(given, None)
        self._recent[given] = self.given
        # Drop the oldest past the bound
        while len(self._recent) > VERDICT_MEMORY:
            del self._recent[next(iter(self._recent))]

    def watch(self, targets: frozenset[Target]) -> None:
        """Keep every verdict for `targets` from now on, until `unwatch`.

        It first lets go of the targets of sets closed or collected since the last use.
        """
        self.__let_go()
        self._watched.update(targets)

    def unwatch(self, targets: frozenset[Target]) -> None:
        """Let go of `targets` once no open set holds them."""
        self._watched.subtract(targets)
        for target in targets:
            if self._watched[target] <= 0:
                self._watched.pop(target, None)
                for verdict in get_args(Verdict):
                    self._own.pop((verdict, *target), None)

    def release(self, targets: frozenset[Target]) -> None:
        """Queue the targets of a set closed or collected; any thread may call this."""
        self._released.put(targets)

    def number(self, given: Given) -> int:
        """Return the last number `given` had, or 0 when it is not kept.

        It first lets go of the targets of sets closed or collected since the last use.
        """
        self.__let_go()
        return self._own.get(given) or self._recent.get(given, 0)


class Verdicts:
    """The proxy's verdicts while one fetch runs: each refusal and turn-away, from its opening.

    `EgressProxy.verdicts` opens one for the URLs of a fetch, and `close` ends it. A verdict for
    the target of one of those URLs is kept until then. Of the verdicts for any other target,
    the last `VERDICT_MEMORY` the proxy gave are kept. A page that has the proxy refuse more
    pushes out the oldest of them, and never a verdict for the fetch's own URLs. The proxy
    keeps each verdict once for all its sets (`_Record`), so a set costs it no work per
    verdict. Only the proxy's loop thread may call `EgressProxy.verdicts` and `gave`, while
    `close` is safe on any thread.
    """

    _own: frozenset[Target]  # the targets of the fetch's own URLs
    _since: int  # the record's count of verdicts when the set opened
    _record: _Record
    _close: Closer  # takes the set off its proxy
    _unwatch: finalize[[frozenset[Target]], Verdicts]  # lets go of `_own` once: closed or collected

    def __init__(self, urls: list[str], record: _Record, close: Closer) -> None:
        """Read `record` for a fetch of `urls`; `close` takes this set off its proxy."""
        self._own = frozenset(target for url in urls if (target := _target(url)) is not None)
        self._since = record.given
        self._record = record
        self._close = close
        record.watch(self._own)
        # A set its holder drops unclosed lets go of its targets as it is collected.
        self._unwatch = finalize(self, record.release, self._own)

    def __enter__(self) -> Self:
        """Return the set, open."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the set."""
        self.close()

    def gave(self, verdict: Verdict, url: str) -> bool:
        """Tell whether the proxy gave `verdict` to a connection for `url`'s host and port.

        Hosts compare as `spelled` writes them. A closed set answers no: what it read is the
        proxy's, and is let go.

        Args:
            verdict: ``refused`` (an address it refuses to connect to) or ``full`` (no place).
            url: The URL whose own host and port are meant.

        Returns:
            False also for a URL with no host, or with a port that is no number.

        Security:
            Trust this, never the header a page carries. An origin can send the proxy's header
            on a page of its own, and a browser reports every tunnel the proxy stopped alike.
        """
        if not self._unwatch.alive or (target := _target(url)) is None:
            return False
        return self._record.number((verdict, *target)) > self._since

    def close(self) -> None:
        """Stop reading the proxy's verdicts; twice is harmless."""
        self._close(self)
        self._unwatch()


class _Bad(Exception):
    """A request the proxy answers with `status` and closes."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class EgressProxy:
    """A local forward proxy that connects only to public addresses.

    Bind it to loopback, start it, and give `url` to the browser as its proxy together with
    ``proxy_bypass_list="<-loopback>"``: without that Chrome skips a proxy for loopback and
    link-local addresses and connects to them directly.

    It serves `places` connections at once. A browser keeps the connections of pages it left,
    so the places fill with tunnels that carry nothing. A connection that finds none free
    closes the tunnel silent longest, once that tunnel is past `evict_floor_s`. The freed place
    goes to the connection that has waited longest. With no tunnel past the floor, a connection
    waits `place_wait_s` and is then answered ``503`` marked ``X-Onyxweb-Egress: full``.

    Attributes:
        places: Connections it serves at once.
        evict_floor_s: A tunnel silent for less than this is never closed to make room. Raise it
            to the longest a fetch through this proxy may wait for its page.
        place_wait_s: Longest a connection waits for a place before it is turned away.
        refusals: Requests refused for their address since it started.
        evictions: Tunnels closed to make room since it started.
        turned_away: Connections that waited for a place and got none, since it started.
    """

    is_allowed: Callable[[Address], bool]
    resolve: Callable[[str], list[Address]]
    connect: Callable[[str, int], Awaitable[Streams]]
    places: int
    evict_floor_s: float
    place_wait_s: float
    refusals: int
    evictions: int
    turned_away: int
    _host: str
    _server: Server | None
    _url: str
    _free: int  # places nobody holds
    _queue: deque[Waiter]  # connections waiting, oldest first
    _serving: set[_Connection]  # connections holding a place
    _closing: int  # tunnels closed to make room whose place is not yet given back
    _open: WeakSet[Verdicts]  # the sets open now, as long as their holders keep them
    _record: _Record  # the verdicts they read
    _tasks: set[Task[None]]
    # Every socket it was handed or opened, for as long as the event loop still holds it.
    _transports: WeakSet[WriteTransport]

    # 7 arguments: each is a knob or a seam a caller sets by name, and none goes with another.
    def __init__(  # noqa: PLR0913
        self,
        *,
        is_allowed: Callable[[Address], bool] = is_public,
        resolve: Callable[[str], list[Address]] = resolve_host,
        connect: Callable[[str, int], Awaitable[Streams]] | None = None,
        host: str = "127.0.0.1",
        places: int = MAX_CONNECTIONS,
        evict_floor_s: float = EVICT_FLOOR_S,
        place_wait_s: float = PLACE_WAIT_S,
    ) -> None:
        """Build a proxy that is not yet listening.

        Args:
            is_allowed: Whether an address may be connected to. Default: `is_public`. Tests
                widen it because their servers listen on loopback; a real server never does.
            resolve: Every address of a host name. Default: `resolve_host`.
            connect: Opens an outbound connection to an address. Default: asyncio's.
            host: The address to listen on.
            places: Connections served at once. Default: `MAX_CONNECTIONS`.
            evict_floor_s: A tunnel silent for less than this is never closed to make room.
                Default: `EVICT_FLOOR_S`.
            place_wait_s: Longest a connection waits for a place before it is turned away.
                Default: `PLACE_WAIT_S`.
        """
        self.is_allowed = is_allowed
        self.resolve = resolve
        self.connect = connect or open_connection
        self.places = places
        self.evict_floor_s = evict_floor_s
        self.place_wait_s = place_wait_s
        self.refusals = 0
        self.evictions = 0
        self.turned_away = 0
        self._host = host
        self._server = None
        self._url = ""
        self._free = places
        self._queue = deque()
        self._serving = set()
        self._closing = 0
        self._open = WeakSet()
        self._record = _Record()
        self._tasks = set()
        self._transports = WeakSet()

    async def _handle(self, reader: StreamReader, writer: StreamWriter) -> None:
        """Serve one accepted connection in a place of its own, or turn it away when none comes."""
        task = current_task()
        assert task is not None
        if self._server is None:  # accepted as the proxy closed: `aclose` never saw this task
            writer.transport.abort()
            return
        self._tasks.add(task)
        self._transports.add(writer.transport)
        connection = _Connection(self, (reader, writer), task, self.__note, self._transports.add)
        try:
            if not await self.__take_place():
                await connection.turn_away()
                return
            self._serving.add(connection)
            try:
                await connection.serve()
            finally:
                # The only line that gives a place back, so each is given back once.
                self._serving.discard(connection)
                self._closing -= connection.evicted
                self.__release()
        except CancelledError:
            connection.cut()  # evicted, or the proxy is closing: nothing is left to drain
            raise
        except (ConnectionError, OSError):
            pass  # the browser went away; nothing to answer
        finally:
            self._tasks.discard(task)
            writer.close()

    async def __take_place(self) -> bool:
        """Take a place, closing silent tunnels to free one.

        Returns:
            False when no place came within `place_wait_s`.

        Raises:
            CancelledError: When cancelled while it waits. A place handed over at that moment
                is passed on first, so none is lost.
        """
        if self._free:
            self._free -= 1
            return True
        loop = get_running_loop()
        deadline = loop.time() + self.place_wait_s
        waiter: Waiter = loop.create_future()
        self._queue.append(waiter)
        log.debug(
            f"egress: no place free, {self.held} of {self.places} held and {self.waiting} "
            f"waiting up to {self.place_wait_s:g}s"
        )
        try:
            while not waiter.done() and (left := deadline - loop.time()) > 0:
                # Woken by a place or by the deadline. It also looks again when a tunnel can
                # next be past the floor: the one `__make_room` named, else one that opens now.
                await wait(
                    {waiter}, timeout=min(left, self.__make_room() or self.evict_floor_s or left)
                )
        except CancelledError:
            if waiter.done():  # handed a place as it was cancelled: pass it on
                self.__release()
            raise
        finally:
            self._queue.remove(waiter)
        return waiter.done()

    def __make_room(self) -> float | None:
        """Close the tunnels silent longest until every waiting connection has a place coming.

        Returns:
            Seconds until the next tunnel crosses the floor. None when every waiter is provided
            for, or no tunnel is left to wait on.
        """
        now = monotonic()
        for tunnel in sorted(
            (c for c in self._serving if c.relaying and not c.evicted),
            key=attrgetter("last_active"),
        ):
            if self.waiting <= self._closing:
                break
            if (silent := now - tunnel.last_active) < self.evict_floor_s:
                return self.evict_floor_s - silent
            self.evictions += 1
            self._closing += 1
            tunnel.evict()
            log.info(f"egress full: closed the tunnel to {tunnel.target}, silent {silent:.0f}s")
        return None

    def __release(self) -> None:
        """Give a place back: to the connection that has waited longest, else to the free ones."""
        for waiter in self._queue:
            if not waiter.done():
                waiter.set_result(None)
                return
        self._free += 1

    def __note(self, verdict: Verdict, host: str, port: int) -> None:
        """Keep `verdict`, given to a connection for `host`:`port`, for every open set."""
        self._record.note((verdict, spelled(host), port))

    @property
    def url(self) -> str:
        """The proxy's address, ``http://127.0.0.1:port``; empty until it is started."""
        return self._url

    @property
    def held(self) -> int:
        """Places taken now."""
        return self.places - self._free

    @property
    def waiting(self) -> int:
        """Connections waiting for a place now."""
        return sum(not waiter.done() for waiter in self._queue)

    @property
    def watching(self) -> int:
        """Sets of verdicts open now: 1 for each fetch in flight, and each a caller holds."""
        return len(self._open)

    def verdicts(self, urls: list[str]) -> Verdicts:
        """Open a set of the verdicts the proxy gives from now on, for a fetch of `urls`.

        Close it when the fetch is judged. A verdict for one of `urls` is kept until then, and
        nothing outside the set pushes it out. A set dropped unclosed is let go as it is collected.
        """
        opened = Verdicts(urls, self._record, self._open.discard)
        self._open.add(opened)
        return opened

    async def start(self) -> str:
        """Listen on a free port and return `url`; starting a started proxy changes nothing."""
        if self._server is None:
            self._server = await start_server(self._handle, self._host, 0, limit=MAX_HEAD)
            self._url = f"http://{self._host}:{self._server.sockets[0].getsockname()[1]}"
            log.info(f"egress proxy listening on {self._url}")
        return self._url

    async def aclose(self) -> None:
        """Stop listening, end every connection and close every socket; twice is harmless.

        A connection that already ended may still be flushing its last bytes to a peer that has
        stopped reading. Nothing waits on those bytes any more, so its socket is closed as well.

        One connection is beyond its reach: one asyncio has accepted but not yet handed over
        when this is called. The loop drops it without calling a handler, and its socket stays
        open until it is garbage collected.
        """
        server, self._server = self._server, None
        # Skip a proxy never started, or closed already
        if server is None:
            return
        # Stop listening, then end each connection's task
        server.close()
        for task in list(self._tasks):
            task.cancel()
        await gather(*self._tasks, return_exceptions=True)
        # Close each socket left, flushing or not
        for transport in list(self._transports):
            transport.abort()
        await sleep(0)  # the loop closes an aborted socket on its next turn
        await server.wait_closed()


class _Connection:
    """One connection from the browser: its request, the address check, and the relay.

    It holds the browser's own streams for its whole life, and the proxy for the address
    policy, so nothing below passes them along.
    """

    target: str  # host:port, once the request names it
    relaying: bool  # copying bytes: only then is silence the tunnel's own
    last_active: float  # `monotonic` when bytes last moved, either way
    evicted: bool
    _proxy: EgressProxy
    _reader: StreamReader
    _writer: StreamWriter
    _task: Task[None]
    _note: Note  # records a verdict in the proxy's own account
    _track: Track
    _origin: StreamWriter | None

    def __init__(
        self,
        proxy: EgressProxy,
        streams: Streams,
        task: Task[None],
        note: Note,
        track: Track,
    ) -> None:
        self._proxy = proxy
        self._reader, self._writer = streams
        self._task = task
        self._note = note
        self._track = track
        self._origin = None
        self.target = "?"
        self.relaying = False
        self.last_active = 0.0
        self.evicted = False

    async def _head(self) -> tuple[str, str, list[tuple[str, str]]]:
        """The request line and headers, as (method, target, [(name, value)])."""
        try:
            # Not `wait_for`. Before Python 3.12 it swallows a cancellation that lands as the
            # read completes, and the connection would then outlive the proxy's close.
            async with timeout(HEAD_TIMEOUT_S):
                raw = await self._reader.readuntil(b"\r\n\r\n")
        except LimitOverrunError as loe:
            raise _Bad(431, "the request head is too long") from loe
        except (IncompleteReadError, TimeoutError) as err:
            raise _Bad(400, "the request head never finished") from err
        lines = raw.decode("latin-1").split("\r\n")
        pieces = lines[0].split(" ")
        if len(pieces) != 3 or not pieces[2].startswith("HTTP/"):
            raise _Bad(400, "not an HTTP request line")
        headers = [
            (name.strip(), value.strip())
            for line in lines[1:]
            if line and ":" in line
            for name, _, value in [line.partition(":")]
        ]
        return pieces[0], pieces[1], headers

    @staticmethod
    def _authority(target: str) -> tuple[str, int]:
        """The host and port of a ``CONNECT host:port`` target."""
        parts = urlsplit(f"//{target}")
        try:
            port = parts.port
        except ValueError as ve:
            raise _Bad(400, "CONNECT needs host:port with a valid port") from ve
        if not parts.hostname or not port or not 0 < port < 65536:
            raise _Bad(400, "CONNECT needs host:port with a valid port")
        return parts.hostname, port

    async def _dial(self, host: str, port: int) -> Streams:
        """Resolve `host` once, refuse unless every answer is allowed, connect to one that is."""
        proxy = self._proxy
        try:
            addresses = await to_thread(proxy.resolve, host)
        except OSError as oe:
            raise _Bad(502, f"cannot resolve {host}") from oe
        if not addresses:
            raise _Bad(502, f"cannot resolve {host}")
        if not all(proxy.is_allowed(a) for a in addresses):
            proxy.refusals += 1
            self._note("refused", host, port)
            log.warning(f"egress refused {host}:{port}")
            raise _Bad(
                403, f"{host} is a private or internal address; only public addresses are fetched."
            )
        self.target = f"{host}:{port}"
        for address in addresses:
            # Connect to the address that was checked, never to the name again.
            try:
                async with timeout(CONNECT_TIMEOUT_S):
                    streams = await proxy.connect(str(address), port)
            except (OSError, TimeoutError):
                continue
            self._origin = streams[1]  # held from here, so every way out of `serve` closes it
            self._track(streams[1].transport)
            return streams
        raise _Bad(502, f"cannot connect to {host}:{port}")

    @staticmethod
    def _origin_head(method: str, path: str, headers: list[tuple[str, str]]) -> bytes:
        """The request as the origin should see it: origin form, one request per connection."""
        upgrade = any(name.lower() == "upgrade" for name, _ in headers)
        kept = [
            f"{name}: {value}"
            for name, value in headers
            if name.lower() not in ("proxy-connection", "proxy-authorization")
            and not (name.lower() == "connection" and not upgrade)
        ]
        if not upgrade:
            kept.append("Connection: close")
        return "\r\n".join([f"{method} {path} HTTP/1.1", *kept, "", ""]).encode("latin-1")

    async def _relay(self, origin_r: StreamReader, origin_w: StreamWriter) -> None:
        """Copy both ways until one side ends and the other has had `GRACE_S` to drain."""

        async def pipe(source: StreamReader, sink: StreamWriter) -> None:
            """Copy `source` to `sink` until it ends, then tell the sink nothing more is coming."""
            try:
                while data := await source.read(CHUNK):
                    self.last_active = monotonic()
                    sink.write(data)
                    await sink.drain()
                if sink.can_write_eof():
                    sink.write_eof()
            except (ConnectionError, OSError):
                pass

        self.last_active = monotonic()
        self.relaying = True
        up = create_task(pipe(self._reader, origin_w))
        down = create_task(pipe(origin_r, self._writer))
        try:
            _, pending = await wait({up, down}, return_when=FIRST_COMPLETED)
            if pending:
                await wait(pending, timeout=GRACE_S)
        finally:
            self.relaying = False
            up.cancel()
            down.cancel()
            # Waited for, so a connection that is over leaves no task of its own running. A
            # cancelled pipe ends at its next step, also behind a peer that is not reading.
            await wait({up, down})

    async def _reply(self, status: int, message: str, *, verdict: Verdict | None = None) -> None:
        """Answer the browser with `status` and close.

        `verdict` is the proxy's own verdict, sent as `REFUSED_HEADER`.
        """
        body = f"{message}\n".encode()
        marked = f"{REFUSED_HEADER}: {verdict}\r\n" if verdict else ""
        head = (
            f"HTTP/1.1 {status} {REASONS[status]}\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n{marked}Connection: close\r\n\r\n"
        )
        try:
            self._writer.write(head.encode() + body)
            await self._writer.drain()
        except (ConnectionError, OSError):
            pass

    async def serve(self) -> None:
        """Read the request, connect where it is allowed to, and relay; else answer the refusal."""
        try:
            method, target, headers = await self._head()
            if method == "CONNECT":
                host, port = self._authority(target)
                origin_r, origin_w = await self._dial(host, port)
                self._writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await self._writer.drain()
                await self._relay(origin_r, origin_w)
                return
            parts = urlsplit(target)
            if parts.scheme != "http" or not parts.hostname:
                raise _Bad(400, "send an absolute http:// URI, or CONNECT host:port")
            origin_r, origin_w = await self._dial(parts.hostname, parts.port or 80)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            origin_w.write(self._origin_head(method, path, headers))
            await origin_w.drain()
            await self._relay(origin_r, origin_w)
        except _Bad as bad:
            await self._reply(
                bad.status,
                str(bad),
                # 403 is the one status of its own that is a verdict: an address it refused.
                verdict="refused" if bad.status == HTTPStatus.FORBIDDEN else None,
            )
        finally:
            if self._origin is not None:
                self._origin.close()

    async def turn_away(self) -> None:
        """Answer that the proxy is full, and count the connection as turned away."""
        host, port = "?", 0
        # The request is read first. Its target is what a set of verdicts keeps, and closing on
        # unread bytes would reset the connection before the browser reads the reply.
        with suppress(_Bad, ValueError):
            method, target, _ = await self._head()
            parts = urlsplit(f"//{target}" if method == "CONNECT" else target)
            port = parts.port or (80 if parts.scheme == "http" else 443)
            host = parts.hostname or host
        proxy = self._proxy
        proxy.turned_away += 1
        self._note("full", host, port)
        log.warning(
            f"egress full: turned away {host}:{port} after {proxy.place_wait_s:g}s, {proxy.held} "
            f"of {proxy.places} places held and none silent {proxy.evict_floor_s:g}s; fetch fewer "
            "pages at once"
        )
        await self._reply(
            503,
            f"the egress proxy is full: {proxy.places} connections are open and none has been "
            f"silent for {proxy.evict_floor_s:g} s, so this one waited {proxy.place_wait_s:g} s "
            "for a place and got none; fetch fewer pages at once.",
            verdict="full",
        )

    def evict(self) -> None:
        """End this tunnel so that another connection can have its place."""
        self.evicted = True
        self._task.cancel()

    def cut(self) -> None:
        """Close both sockets now, dropping what they still hold."""
        # A close that waits to drain can wait for ever on a peer that is not reading.
        for writer in (self._origin, self._writer):
            if writer is not None:
                writer.transport.abort()


__all__ = ["REFUSED_HEADER", "EgressProxy", "Verdicts", "is_public", "resolve_host"]

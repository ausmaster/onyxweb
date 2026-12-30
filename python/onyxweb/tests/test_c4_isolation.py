"""C4 isolation — a fetch after any earlier fetches gives what a fresh client gives.

Pooled tabs are reused. A per-fetch setting changes the tab's CDP state: extra headers,
init scripts, blocked URLs, the Fetch domain for navigation blocking, a screenshot's
viewport. Each must be undone before the tab serves again.

General checks, each over a corpus:

- ``LEAKS``: earlier fetches with 1 setting on a 1-tab client, then a control fetch, give
  what the same fetch gives on a fresh client. The 2 agree on the requests the server saw,
  the beacons that loaded, status, final URL, redirects, HTML, console, in-page state, size
  and screen. 1 input of each kind of tab state runs twice more. Its earlier fetch times
  out, or its caller cuts it while its request is at the server. Both run on a tab that
  has fetched before; the plain input also runs on a fresh tab. A tab goes back to the pool
  settled, whatever ended its fetch, so the control fetch never clears a navigation an
  earlier fetch left open.

- ``SCENARIOS``: however a fetch ends, it leaves nothing behind. A fetch may be cut while
  its tab is made, sent, closed or navigating, may fail, or may run beside other callers.
  The pool keeps its page targets and slots, a cut page sends nothing more, and a session
  reads only what its own pages stored. Each input gives its readings, written beside it.
"""

from __future__ import annotations

from asyncio import CancelledError, create_task, run, timeout, to_thread
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from itertools import count
from json import dumps, load
from os import environ
from random import Random
from socket import socket
from struct import unpack
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, Literal
from urllib.request import urlopen

import pytest
from conftest import NEEDS_SEAMS, seam
from onyxweb import AsyncClient, Click, Client, OnyxwebError, RenderResult, _onyxweb
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

cleared_navigations = _onyxweb._cleared_navigations  # noqa: SLF001  # the extension's test seam

# Full Chrome asks for `/favicon.ico` on its own timer after `load`, so whether that request
# falls inside a fetch's span is chance. A page that names its own icon asks for none.
_NO_ICON = "<link rel='icon' href='data:,'>"
_LEAK_PAGE = (
    f"<html><head>{_NO_ICON}</head><body><p id='state'>fresh</p>"
    "<img src='/beacon/leak.png'><img src='/beacon/client.png'>"
    "<button id='go' onclick=\"document.getElementById('state').textContent = 'clicked';"
    " location.href = '/elsewhere'\">go</button>"
    "<script>console.error('PAGE_' + 'LOG'); window.__visits = (window.__visits || 0) + 1;"
    "</script></body></html>"
)
# Read after load on every observed fetch: state a setting may have left behind.
_READ = (
    "({state: document.getElementById('state') && document.getElementById('state').textContent,"
    " visits: window.__visits || 0, leak: window.__leak || null,"
    " size: [innerWidth, innerHeight, screen.width, screen.height]})"
)
_MUTATE = "document.getElementById('state').textContent = 'MUTATED'; window.__leak = 'pls'"
# `load` waits for the image, so a fetch at `domcontentloaded` leaves its navigation open.
_HELD_PAGE = f"<html><head>{_NO_ICON}</head><body><p>held</p><img src='/held.png'></body></html>"
# The same, and 50 ms after `DOMContentLoaded` the page's main thread is busy for 3 s.
_BUSY_PAGE = (
    f"<html><head>{_NO_ICON}</head><body><p>busy</p><img src='/held.png'><script>"
    "addEventListener('DOMContentLoaded', () => setTimeout(() => {"
    " const end = Date.now() + 3000; while (Date.now() < end) {} }, 50))</script></body></html>"
)
# Once a click gives it user activation, it asks to stay when the tab leaves it or closes.
_GUARDED_PAGE = (
    f"<html><head>{_NO_ICON}</head><body>"
    "<button id='stay' onclick=\"new Image().src = '/clicked'\">stay</button><script>"
    "addEventListener('beforeunload', e => { e.preventDefault(); e.returnValue = ''; })"
    "</script></body></html>"
)
# Holds its thread for 1 s as it is left, past the blank hop's 250 ms, as a page sending a
# beacon from `pagehide` can.
_SLOW_TO_LEAVE_PAGE = (
    f"<html><head>{_NO_ICON}</head><body>slow<script>addEventListener('pagehide', () => {{"
    " const end = Date.now() + 1000; while (Date.now() < end) {} });</script></body></html>"
)
TIMEOUT_MS = 400  # earlier fetch's budget when it must time out
SLOW_S = 1.0  # the slow page, past TIMEOUT_MS plus the tab reset
HELD_S = 1.5  # how long the held image takes, past the control fetch
CUT_WAIT_S = 5.0  # longest a cancelled fetch may take to reach the server
# The cut page's own request, which its document asks for once the stalled response lands.
_CUT_PAGE = "<html><body><img src='/beacon/cut.png'></body></html>"
CUTS = 5  # fetches cut while their tab is being made
COUNT_SETTLE_S = 0.3  # how long the page target count must hold before it is read
SCENARIO_S = 60  # longest one scenario may take, so a hang fails
# A timed-out or cancelled request, or a click's, may reach the server during a later fetch.
_IGNORED = ("/slow", "/stall", "/held.png", "/clicked")
Engine = Literal["shell", "full"]
ENGINES: tuple[Engine, ...] = ("shell", "full")


@dataclass
class Gauge:
    """Counts requests the /who page is serving at once."""

    now: int = 0
    peak: int = 0
    lock: Lock = field(default_factory=Lock)


@pytest.fixture(scope="module")
def gauge() -> Gauge:
    return Gauge()


@pytest.fixture(scope="module")
def stalled() -> Event:
    """Set when a request for ``/stall`` reaches the server."""
    return Event()


@pytest.fixture(scope="module")
def beaconed() -> Event:
    """Set when the cut page's own request, or the guarded page's click, reaches the server."""
    return Event()


@pytest.fixture(scope="module")
def server(gauge: Gauge, stalled: Event, beaconed: Event) -> Iterator[HTTPServer]:
    """Serve every page this file fetches, on threads, so a slow page holds up no other."""

    def slow(_request: Request) -> Response:
        sleep(SLOW_S)
        return Response("<html><body>late</body></html>", content_type="text/html")

    def stall(_request: Request) -> Response:
        stalled.set()
        sleep(SLOW_S)
        return Response("<html><body>late</body></html>", content_type="text/html")

    def stall_then_ask(_request: Request) -> Response:
        stalled.set()
        sleep(SLOW_S)
        return Response(_CUT_PAGE, content_type="text/html")

    def asked(_request: Request) -> Response:
        beaconed.set()
        return Response(b"", content_type="image/png")

    def held(_request: Request) -> Response:
        sleep(HELD_S)
        return Response(b"", content_type="image/png")

    def who(request: Request) -> Response:
        with gauge.lock:
            gauge.now += 1
            gauge.peak = max(gauge.peak, gauge.now)
        sleep(0.3)  # long enough for the other fetch to arrive meanwhile
        with gauge.lock:
            gauge.now -= 1
        return Response(f"<html><body>{request.args['id']}</body></html>", content_type="text/html")

    # Threaded, so a slow or overlapping request doesn't hold up the next fetch.
    with HTTPServer(threaded=True) as s:
        s.expect_request("/leak").respond_with_data(_LEAK_PAGE, content_type="text/html")
        for beacon in ("leak", "client"):
            s.expect_request(f"/beacon/{beacon}.png").respond_with_data(b"")
        s.expect_request("/elsewhere").respond_with_data(
            f"{_NO_ICON}<p>left</p>", content_type="text/html"
        )
        s.expect_request("/redirect").respond_with_response(
            Response(status=302, headers={"Location": "/leak"})
        )
        s.expect_request("/slow").respond_with_handler(slow)
        s.expect_request("/stall").respond_with_handler(stall)
        s.expect_request("/held").respond_with_data(_HELD_PAGE, content_type="text/html")
        s.expect_request("/busy").respond_with_data(_BUSY_PAGE, content_type="text/html")
        s.expect_request("/guarded").respond_with_data(_GUARDED_PAGE, content_type="text/html")
        s.expect_request("/held.png").respond_with_handler(held)
        s.expect_request("/who").respond_with_handler(who)
        s.expect_request("/cut_page").respond_with_handler(stall_then_ask)
        s.expect_request("/beacon/cut.png").respond_with_handler(asked)
        s.expect_request("/clicked").respond_with_handler(asked)
        s.expect_request("/mark").respond_with_data(_SESSION_MARK, content_type="text/html")
        s.expect_request("/read").respond_with_data(_SESSION_READ, content_type="text/html")
        s.expect_request("/read_held").respond_with_data(
            _SESSION_READ_HELD, content_type="text/html"
        )
        yield s


def _observe(
    fetch: Callable[..., RenderResult], server: HTTPServer, url: str, **kwargs: Any
) -> dict[str, object]:
    """Fetch and record everything a leftover setting could change."""
    seen = len(server.log)
    scripts = [*kwargs.pop("post_load_scripts", []), _READ]
    r = fetch(url, post_load_scripts=scripts, **kwargs)
    requests = [req for req, _ in server.log[seen:] if req.path not in _IGNORED]
    return {
        "requests": [
            (
                req.path,
                req.headers.get("X-Leak"),
                req.headers.get("X-Other"),
                req.headers.get("Referer"),
            )
            for req in requests
            if not req.path.startswith("/beacon/")
        ],
        "beacons": sorted(req.path for req in requests if req.path.startswith("/beacon/")),
        "status": r.status_code,
        "final_url": r.final_url,
        "redirects": [(hop.url, hop.status) for hop in r.metadata.redirect_chain],
        "html": r.html,
        "console": [(m.type, m.text) for m in r.console_messages],
        "js": r.post_load_results[-1],
    }


@dataclass(frozen=True)
class Leak:
    """Earlier fetches on one tab, then the control fetch of ``/leak`` + ``then``."""

    earlier: tuple[dict[str, Any], ...]  # fetch kwargs of each earlier fetch
    client: dict[str, Any] = field(default_factory=dict)
    path: str = "/leak"  # where the earlier fetches go
    slow: str = "/slow"  # where each earlier fetch goes when it must time out
    then: str = ""  # appended to the control fetch's URL
    times_out: bool = True  # also run with each earlier fetch timing out, and cancelled
    engines: tuple[Engine, ...] = ("shell",)  # where the completing and timing-out runs go
    fails_undo: bool = False  # each earlier fetch's undo of its headers fails
    shot: bool = False  # each earlier call is a screenshot, with `earlier` as its kwargs
    held_console: bool = False  # the control's first console event reaches its listener late
    stalled_driver: bool = False  # the control's blank page ends before its events are handed on


LEAKS: dict[str, Leak] = {
    # No setting: only the navigation the earlier fetch left can reach the control.
    "another_page": Leak(({},), path="/elsewhere"),
    "extra_headers": Leak(({"extra_headers": {"X-Leak": "call"}},)),
    "header_over_the_clients": Leak(
        ({"extra_headers": {"X-Leak": "call"}},),
        client={"extra_headers": {"X-Leak": "client"}},
        times_out=False,
    ),
    "referer": Leak(({"extra_headers": {"Referer": "http://foo.bar/leak"}},), times_out=False),
    "one_script": Leak(({"scripts": ["window.__leak = 'script'; console.error('LEAK_SCRIPT')"]},)),
    "three_scripts": Leak(
        ({"scripts": ["console.error('LEAK_" + tag + "')" for tag in "ABC"]},), times_out=False
    ),
    "different_scripts_in_turn": Leak(
        tuple({"scripts": [f"window.__leak = 'turn{turn}'"]} for turn in range(3)),
        times_out=False,
    ),
    "block_urls": Leak(({"block_urls": ["*://*:*/beacon/leak.png"]},)),
    "block_urls_over_the_clients": Leak(
        ({"block_urls": ["*://*:*/beacon/leak.png"]},),
        client={"block_urls": ["*://*:*/beacon/client.png"]},
        times_out=False,
    ),
    "block_navigation": Leak(
        ({"block_navigation": True, "actions": [Click(selector="#go", wait_after_ms=300)]},)
    ),
    # The fetch completes and its undo fails, so only replacing its tab takes the header off.
    "extra_headers_whose_undo_fails": Leak(
        ({"extra_headers": {"X-Leak": "call"}},), times_out=False, engines=ENGINES, fails_undo=True
    ),
    # Its main thread is busy once `DOMContentLoaded` fires, so after its timeout the tab does
    # not reset, and only replacing the tab hands the control a settled one.
    "page_that_will_not_reset": Leak(({},), slow="/busy", times_out=False, engines=()),
    # A screenshot sizes the tab, and the screen its emulation reports, to its viewport.
    "screenshot_viewport": Leak(({"viewport": (640, 360)},), shot=True, engines=ENGINES),
    "page_that_asks_to_stay": Leak(
        ({"actions": [Click(selector="#stay")]},), path="/guarded", times_out=False, engines=ENGINES
    ),
    "clients_script_on_the_blank_page": Leak(
        ({},),
        client={"scripts": {"on_new_document": ["console.error('CLIENT_' + 'SCRIPT')"]}},
        path="/elsewhere",
        times_out=False,
        held_console=True,
    ),
    "clients_script_handed_on_late": Leak(
        ({},),
        client={"scripts": {"on_new_document": ["console.error('CLIENT_' + 'SCRIPT')"]}},
        path="/elsewhere",
        times_out=False,
        stalled_driver=True,
    ),
    "redirect_chain": Leak(({},), path="/redirect", times_out=False),
    "same_page_then_hash_only": Leak(
        ({"post_load_scripts": [_MUTATE]},), then="#after", times_out=False
    ),
    # A fetch that returns before `load` leaves its navigation open in the tab.
    "left_open_at_domcontentloaded": Leak(
        ({"wait_until": "domcontentloaded"},), path="/held", times_out=False, engines=ENGINES
    ),
    "busy_after_domcontentloaded": Leak(
        ({"wait_until": "domcontentloaded"},), path="/busy", times_out=False, engines=ENGINES
    ),
}
_SOAK_PICKS = [
    kwargs
    for row in LEAKS.values()
    if not row.client
    and row.path == "/leak"
    and row.slow == "/slow"
    and not row.then
    and not row.fails_undo
    and not row.shot
    for kwargs in row.earlier
]
LEAKS["mixed_soak"] = Leak(tuple(Random(1234).choices(_SOAK_PICKS, k=30)), times_out=False)

LEAK_CASES = [
    *(
        pytest.param(
            name,
            earlier,
            engine,
            marks=[NEEDS_SEAMS]
            if row.fails_undo or row.held_console or row.stalled_driver
            else [],
        )
        for name, row in LEAKS.items()
        for earlier in (("completes", "times_out") if row.times_out else ("completes",))
        for engine in row.engines
    ),
    *(
        (name, "cancelled", engine)
        for name, row in LEAKS.items()
        if row.times_out
        for engine in ENGINES
    ),
    *(("another_page", "cancelled_on_a_fresh_tab", engine) for engine in ENGINES),
    *(("page_that_will_not_reset", "times_out", engine) for engine in ENGINES),
]


@pytest.fixture(scope="module")
def fresh() -> dict[str, dict[str, object]]:
    """The control fetch on a fresh client, cached by client kwargs and URL."""
    return {}


async def _cut(
    fetch: Callable[..., Coroutine[Any, Any, object]],
    reached: Event,
    url: str,
    kwargs: dict[str, Any],
) -> None:
    """Fetch `url`, and cancel the fetch once the server sets `reached`.

    `stalled` is set by the fetch's own request, so the cut lands mid-navigation.
    """
    reached.clear()
    fetching = create_task(fetch(url, **kwargs))
    assert await to_thread(reached.wait, CUT_WAIT_S), "the cut fetch never reached the server"
    fetching.cancel()
    with suppress(CancelledError):
        await fetching
    assert fetching.cancelled(), "the fetch ended before its cut, so this proves nothing"


def _after_cuts(
    server: HTTPServer, stalled: Event, row: Leak, engine: Engine, *, used: bool
) -> tuple[dict[str, object], int]:
    """Cut each earlier fetch, then observe the control fetch and count what it cleared."""
    client = AsyncClient(concurrency=1, engine=engine, **row.client)
    try:
        if used:
            run(client.fetch(server.url_for("/elsewhere")))
        call = client.screenshot if row.shot else client.fetch
        for turn, kwargs in enumerate(row.earlier):
            run(_cut(call, stalled, server.url_for("/stall") + f"?turn={turn}", kwargs))
        cleared = cleared_navigations()
        observed = _observe(
            lambda url, **kwargs: run(client.fetch(url, **kwargs)),
            server,
            server.url_for("/leak") + row.then,
        )
        return observed, cleared_navigations() - cleared
    finally:
        run(client.aclose())


@pytest.mark.parametrize(("name", "earlier", "engine"), LEAK_CASES)
def test_leaks(  # noqa: PLR0913  # 3 fixtures, 3 parameters
    server: HTTPServer,
    stalled: Event,
    fresh: dict[str, dict[str, object]],
    *,
    name: str,
    earlier: str,
    engine: Engine,
) -> None:
    """The control fetch after the input's earlier fetches is the same fetch on a fresh client."""
    row = LEAKS[name]
    control = server.url_for("/leak") + row.then
    key = dumps([row.client, control, engine], sort_keys=True)
    if key not in fresh:
        with Client(concurrency=1, engine=engine, **row.client) as new:
            fresh[key] = _observe(new.fetch, server, control)
    expected = fresh[key]
    if earlier.startswith("cancelled"):
        used = earlier == "cancelled"
        assert _after_cuts(server, stalled, row, engine, used=used) == (expected, 0)
        return
    with Client(concurrency=1, engine=engine, **row.client) as client:
        for turn, kwargs in enumerate(row.earlier):
            if earlier == "times_out":
                # A distinct URL each turn: Chrome's cache holds a repeat until the first ends.
                slow = server.url_for(row.slow) + f"?turn={turn}"
                with pytest.raises(TimeoutError):
                    (client.screenshot if row.shot else client.fetch)(
                        slow, timeout_ms=TIMEOUT_MS, **kwargs
                    )
            elif row.shot:
                png = client.screenshot(server.url_for(row.path), **kwargs)
                # A PNG's header holds its width and height at bytes 16 to 24.
                assert unpack(">II", png[16:24]) == kwargs["viewport"], "the viewport did not apply"
            else:
                if row.fails_undo:
                    seam("_fail_next_undo")()
                seen = _observe(client.fetch, server, server.url_for(row.path), **kwargs)
                assert seen != expected, "the earlier fetch showed nothing of its setting"
        if row.held_console:
            seam("_hold_next_console")()
        if row.stalled_driver:
            seam("_stall_driver")(on=True)
        cleared = cleared_navigations()
        try:
            observed = _observe(client.fetch, server, control)
        finally:
            if row.stalled_driver:
                seam("_stall_driver")(on=False)
        assert (observed, cleared_navigations() - cleared) == (expected, 0)


# Each test worker draws DevTools ports from 1000 of its own, below the ports the system hands
# out, so no other worker or listener takes one between the check and Chrome's own bind.
_PORTS = count(20_000 + 1_000 * int(environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw")))


def _free_port() -> int:
    """Pick a port for Chrome's DevTools that no other test worker picks."""
    for port in _PORTS:
        with socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:  # a process outside the suite holds it
                continue
            return port
    raise AssertionError("unreachable: the counter never ends")


def _page_targets(port: int) -> set[str]:
    """List the ids of the browser's web page targets, as its DevTools port gives them."""
    with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as listed:
        targets = load(listed)
    return {t["id"] for t in targets if t["type"] == "page" and not t["url"].startswith("chrome:")}


async def _settled_targets(port: int) -> set[str]:
    """Read the page targets once their count holds for `COUNT_SETTLE_S`, within `CUT_WAIT_S`."""
    held, since, deadline = (
        await to_thread(_page_targets, port),
        monotonic(),
        monotonic() + CUT_WAIT_S,
    )
    while monotonic() - since < COUNT_SETTLE_S and monotonic() < deadline:
        now = await to_thread(_page_targets, port)
        if len(now) != len(held):
            held, since = now, monotonic()
    return held


async def _cut_once_listed(port: int, fetch: Coroutine[Any, Any, object]) -> bool:
    """Cut a fetch once the tab it makes is listed; give whether the cut landed.

    The browser gives no event a test can await for a tab it makes. The list is therefore read
    until the tab is in it, and each read is a request to the browser.
    """
    known = await to_thread(_page_targets, port)
    fetching = create_task(fetch)
    deadline = monotonic() + CUT_WAIT_S
    while monotonic() < deadline and not (await to_thread(_page_targets, port)) - known:
        continue
    fetching.cancel()
    with suppress(CancelledError):
        await fetching
    return fetching.cancelled()


@dataclass(frozen=True)
class Kit:
    """What a scenario may use: the module's server and the events its routes set."""

    server: HTTPServer
    stalled: Event  # set when a request for /stall or /cut_page reaches the server
    beaconed: Event  # set when the cut page's request, or the guarded page's click, arrives
    gauge: Gauge
    refused_url: str

    def url(self, path: str) -> str:
        """Give the server's URL for `path`."""
        return self.server.url_for(path)


def _debug_client(engine: Engine) -> tuple[AsyncClient, int]:
    """Give a 1-tab async client whose DevTools port lists its page targets, and the port."""
    port = _free_port()
    client = AsyncClient(
        concurrency=1, engine=engine, chrome_args=[f"remote-debugging-port={port}"]
    )
    return client, port


async def _cut_while_made(kit: Kit, engine: Engine) -> dict[str, object]:
    """Cut each fetch as a config change makes the pool make its tab again."""
    client, port = _debug_client(engine)
    async with client:
        await client.fetch(kit.url("/elsewhere"))
        before = await _settled_targets(port)
        landed = 0
        for turn in range(CUTS):
            client.update_config(viewport=(1201 + turn, 800))  # each a change from the last
            landed += await _cut_once_listed(port, client.fetch(kit.url("/elsewhere")))
        await client.fetch(kit.url("/elsewhere"))
        added = len(await _settled_targets(port)) - len(before)
    return {"cuts_landed": landed, "targets_added": added}


async def _failed_while_made(kit: Kit, engine: Engine) -> dict[str, object]:
    """Fail each fetch as its tab is made, then make the tab again with an accepted config.

    The browser refuses the timezone once the tab's page is open.
    """
    client, port = _debug_client(engine)
    async with client:
        await client.fetch(kit.url("/elsewhere"))
        before = await _settled_targets(port)
        client.update_config(timezone="Not/A_Zone")
        named = 0
        for _ in range(CUTS):
            try:
                await client.fetch(kit.url("/elsewhere"))
            except OnyxwebError as error:
                named += "timezone" in str(error)
        client.update_config(timezone=None)
        await client.fetch(kit.url("/elsewhere"))
        added = len(await _settled_targets(port)) - len(before)
    return {"failures_naming_the_timezone": named, "targets_added": added}


async def _cut_while_closed(kit: Kit, engine: Engine) -> dict[str, object]:
    """Cut each fetch at its click's request, so its tab is closed while the page asks to stay.

    Each fetch clicks a button that makes the page ask to stay.
    """
    click = {"actions": [Click(selector="#stay", wait_after_ms=int(SLOW_S * 1000))]}
    client, port = _debug_client(engine)
    async with client:
        await client.fetch(kit.url("/elsewhere"))
        before = await _settled_targets(port)
        for turn in range(CUTS):
            await _cut(client.fetch, kit.beaconed, kit.url("/guarded") + f"?turn={turn}", click)
        await client.fetch(kit.url("/elsewhere"))
        added = len(await _settled_targets(port)) - len(before)
    return {"targets_added": added}


async def _cut_while_session_remakes(kit: Kit, engine: Engine) -> dict[str, object]:
    """Cut a session's fetch mid-navigation, then cut its next fetch as it makes the tab again.

    The first cut leaves the session's tab to be made again.
    """
    client, port = _debug_client(engine)
    async with client, client.session() as session:
        await session.fetch(kit.url("/elsewhere"))
        before = await _settled_targets(port)
        landed = 0
        for _ in range(CUTS):
            await _cut(session.fetch, kit.stalled, kit.url("/stall"), {})
            landed += await _cut_once_listed(port, session.fetch(kit.url("/elsewhere")))
        await session.fetch(kit.url("/elsewhere"))
        added = len(await _settled_targets(port)) - len(before)
    return {"cuts_landed": landed, "targets_added": added}


async def _cut_once_sent(kit: Kit, engine: Engine) -> dict[str, object]:
    """Cut a fetch once its remade tab is sent to it, before it reads it.

    The pool has 1 tab, so the next fetch gets one only if the cut gave its slot back.
    """
    hold_handover, handover_held = seam("_hold_handover"), seam("_handover_held")
    async with AsyncClient(concurrency=1, engine=engine) as client:
        await client.fetch(kit.url("/elsewhere"))
        client.update_config(viewport=(1201, 800))  # so the next fetch makes its tab again
        hold_handover(hold=True)
        try:
            fetching = create_task(client.fetch(kit.url("/elsewhere")))
            deadline = monotonic() + CUT_WAIT_S
            while monotonic() < deadline and not await to_thread(handover_held):
                continue
            held = handover_held()
            fetching.cancel()
            with suppress(CancelledError):
                await fetching
        finally:
            hold_handover(hold=False)
        async with timeout(CUT_WAIT_S):
            after = await client.fetch(kit.url("/elsewhere"))
    return {"held_at_handover": held, "cut_landed": fetching.cancelled(), "next": after.status_code}


async def _cut_page(kit: Kit, engine: Engine) -> dict[str, object]:
    """Fetch a beacon page whole, then cut it before its document lands.

    The page's document asks for `/beacon/cut.png`. Left to run, the cut tab would send that
    request with the cut fetch's header.
    """
    async with AsyncClient(concurrency=1, engine=engine) as client:
        kit.beaconed.clear()
        await client.fetch(kit.url("/cut_page"))
        uncut = kit.beaconed.is_set()
        kit.beaconed.clear()
        header = {"extra_headers": {"X-Leak": "call"}}
        await _cut(client.fetch, kit.stalled, kit.url("/cut_page"), header)
        cut = await to_thread(kit.beaconed.wait, SLOW_S + 1.0)
    return {"whole_page_asks": uncut, "cut_page_asks": cut}


async def _slow_to_leave(kit: Kit, engine: Engine) -> dict[str, object]:
    """Leave a page that holds its thread for 1 s as it is left, past the blank hop's 250 ms."""
    kit.server.expect_request("/slow_to_leave").respond_with_data(
        _SLOW_TO_LEAVE_PAGE, content_type="text/html"
    )
    async with AsyncClient(concurrency=1, engine=engine) as client:
        await client.fetch(kit.url("/slow_to_leave"))
        after = await client.fetch(kit.url("/elsewhere"))
    return {"next_page_left": "left" in after}


# Logs once its held request lands, after the fetch that loaded it has returned.
_LOGS_LATER = (
    f"<html><head>{_NO_ICON}</head><body><p>kept</p><script>"
    "fetch('/held.png').then(() => console.error('BETWEEN'))"
    "</script></body></html>"
)


def _line_between_fetches(kit: Kit, engine: Engine) -> dict[str, object]:
    """Fetch a page that logs between fetches, then continue it with a hash-only fetch."""
    kit.server.expect_request("/logs_later").respond_with_data(
        _LOGS_LATER, content_type="text/html"
    )
    with Client(concurrency=1, engine=engine, hash_navigation="continue") as client:
        first = client.fetch(kit.url("/logs_later"))
        sleep(HELD_S + 0.5)
        second = client.fetch(kit.url("/logs_later") + "#after")
    return {
        "first": [m.text for m in first.console_messages],
        "second": [m.text for m in second.console_messages],
    }


# `localStorage` belongs to 1 tab's browser context and survives a fetch, so a page that reads
# it names the tab it landed on. Written by 1 page, read by the next.
_SESSION_MARK = (
    "<html><body><script>localStorage.setItem('probe','from-this-tab')</script>marked</body></html>"
)
_SESSION_READ = (
    "<html><body><script>"
    "document.title = localStorage.getItem('probe') || 'none'"
    "</script>read</body></html>"
)
# The same, held open by its image for `HELD_S`, so the tab it lands on stays taken meanwhile.
_SESSION_READ_HELD = (
    "<html><body><script>"
    "document.title = localStorage.getItem('probe') || 'none'"
    "</script>read<img src='/held.png'></body></html>"
)


async def _session_cut(kit: Kit, engine: Engine) -> dict[str, object]:
    """Cut a session's fetch mid-navigation with a header, then fetch with the session again."""
    async with AsyncClient(concurrency=1, engine=engine) as client, client.session() as session:
        await session.fetch(kit.url("/mark"))
        header = {"extra_headers": {"X-Leak": "call"}}
        await _cut(session.fetch, kit.stalled, kit.url("/stall"), header)
        seen = len(kit.server.log)
        read = await session.fetch(kit.url("/read"))
        sent = [req for req, _ in kit.server.log[seen:] if req.path == "/read"]
    return {"session_reads": read.title, "header_sent": sent[0].headers.get("X-Leak")}


async def _session_cut_with_every_tab_in_use(kit: Kit, engine: Engine) -> dict[str, object]:
    """Cut a session's fetch while every tab is in use and another caller waits for one."""
    async with AsyncClient(concurrency=2, engine=engine) as client, client.session() as session:
        await session.fetch(kit.url("/mark"))
        kit.stalled.clear()
        holding = create_task(client.fetch(kit.url("/stall") + "?turn=hold"))
        assert await to_thread(kit.stalled.wait, CUT_WAIT_S), "the other tab was never taken"
        waiting = create_task(client.fetch(kit.url("/read_held")))
        await _cut(session.fetch, kit.stalled, kit.url("/stall") + "?turn=cut", {})
        busy = not holding.done()
        mine = await session.fetch(kit.url("/read"))
        theirs = await waiting
        await holding
    return {
        "every_tab_in_use": busy,
        "session_reads": mine.title,
        "other_caller_reads": theirs.title,
    }


def _session_beside_a_caller(kit: Kit, engine: Engine) -> dict[str, object]:
    """2 tabs, 1 leased to a session, so the other caller's fetch cannot land on the session's."""
    with Client(concurrency=2, engine=engine) as client, client.session() as session:
        session.fetch(kit.url("/mark"))
        theirs = client.fetch(kit.url("/read")).title
        mine = [session.fetch(kit.url("/read")).title for _ in range(2)]
    return {"other_caller_reads": theirs, "session_reads": mine}


async def _async_session_beside_a_caller(kit: Kit, engine: Engine) -> dict[str, object]:
    """Repeat the session check on the async session, its own pair of methods in the extension."""
    async with AsyncClient(concurrency=2, engine=engine) as client, client.session() as session:
        await session.fetch(kit.url("/mark"))
        theirs = await client.fetch(kit.url("/read"))
        mine = await session.fetch(kit.url("/read"))
    return {"other_caller_reads": theirs.title, "session_reads": mine.title}


def _two_sessions(kit: Kit, engine: Engine) -> dict[str, object]:
    """2 sessions on 1 client."""
    with (
        Client(concurrency=2, engine=engine) as client,
        client.session() as first,
        client.session() as second,
    ):
        first.fetch(kit.url("/mark"))
        return {
            "first_reads": first.fetch(kit.url("/read")).title,
            "second_reads": second.fetch(kit.url("/read")).title,
        }


def _session_through(fail: Callable[[Kit], str]) -> Callable[[Kit, Engine], dict[str, object]]:
    """Give a scenario: a session's fetch fails with what ``fail`` fetches, then it reads again.

    A session gives its tab up only when the tab is gone.
    """

    def scenario(kit: Kit, engine: Engine) -> dict[str, object]:
        with Client(concurrency=1, engine=engine) as client, client.session() as session:
            session.fetch(kit.url("/mark"))
            try:
                session.fetch(fail(kit), timeout_ms=TIMEOUT_MS)
            except Exception as error:  # noqa: BLE001  # the failure's type is the reading
                failed = type(error).__name__
            else:
                failed = "nothing"
            return {"failed_with": failed, "session_reads": session.fetch(kit.url("/read")).title}

    return scenario


def _at_once(kit: Kit, engine: Engine) -> dict[str, object]:
    """2 fetches in flight at once on a 2-tab client, 3 times, each with its own settings."""
    kit.gauge.peak = 0
    seen = len(kit.server.log)
    with Client(concurrency=2, engine=engine) as client, ThreadPoolExecutor(max_workers=2) as pool:
        read: list[object] = []
        for _ in range(3):
            futures = {
                who: pool.submit(
                    client.fetch,
                    kit.url("/who") + f"?id={who}",
                    extra_headers={"X-Leak": who},
                    scripts=[f"window.__leak = '{who}'"],
                    post_load_scripts=["window.__leak"],
                )
                for who in ("A", "B")
            }
            read += [futures[who].result().post_load_results for who in ("A", "B")]
    sent = [
        (req.args["id"], req.headers.get("X-Leak"))
        for req, _ in kit.server.log[seen:]
        if req.path == "/who"
    ]
    return {"reads": read, "headers_sent": sorted(sent), "overlapped": kit.gauge.peak == 2}


def _profiles_at_once(_kit: Kit, engine: Engine) -> dict[str, object]:
    """2 full-engine clients open at once.

    Real Chrome's ProcessSingleton refuses a profile directory already open.
    """
    page = "data:text/html,<html><body>x</body></html>"
    with Client(concurrency=1, engine=engine) as first:
        with Client(concurrency=1, engine=engine) as second:
            together = second.fetch(page).status_code
        return {"statuses": [together, first.fetch(page).status_code]}


@dataclass(frozen=True)
class Scenario:
    """A scenario, the readings it must give, and where it runs."""

    run: Callable[[Kit, Engine], dict[str, object] | Coroutine[Any, Any, dict[str, object]]]
    expected: dict[str, object]
    engines: tuple[Engine, ...] = ENGINES
    seams: bool = False  # drives a fault injector of a build with the cargo feature test-seams


_KEPT: dict[str, object] = {"targets_added": 0}
SCENARIOS: dict[str, Scenario] = {
    "cut_while_its_tab_is_made": Scenario(_cut_while_made, {"cuts_landed": CUTS, **_KEPT}),
    "failed_while_its_tab_is_made": Scenario(
        _failed_while_made, {"failures_naming_the_timezone": CUTS, **_KEPT}
    ),
    "cut_while_a_page_asks_to_stay": Scenario(_cut_while_closed, _KEPT),
    "cut_while_a_session_remakes_its_tab": Scenario(
        _cut_while_session_remakes, {"cuts_landed": CUTS, **_KEPT}
    ),
    "cut_once_its_tab_is_sent": Scenario(
        _cut_once_sent, {"held_at_handover": True, "cut_landed": True, "next": 200}, seams=True
    ),
    "cut_before_the_document_lands": Scenario(
        _cut_page, {"whole_page_asks": True, "cut_page_asks": False}
    ),
    "page_slow_to_leave": Scenario(_slow_to_leave, {"next_page_left": True}),
    "line_logged_between_fetches": Scenario(_line_between_fetches, {"first": [], "second": []}),
    "session_cut": Scenario(_session_cut, {"session_reads": "from-this-tab", "header_sent": None}),
    "session_cut_with_every_tab_in_use": Scenario(
        _session_cut_with_every_tab_in_use,
        {"every_tab_in_use": True, "session_reads": "from-this-tab", "other_caller_reads": "none"},
    ),
    "session_beside_a_caller": Scenario(
        _session_beside_a_caller,
        {"other_caller_reads": "none", "session_reads": ["from-this-tab", "from-this-tab"]},
        ("shell",),
    ),
    "async_session_beside_a_caller": Scenario(
        _async_session_beside_a_caller,
        {"other_caller_reads": "none", "session_reads": "from-this-tab"},
        ("shell",),
    ),
    "two_sessions": Scenario(
        _two_sessions, {"first_reads": "from-this-tab", "second_reads": "none"}, ("shell",)
    ),
    "session_through_a_timeout": Scenario(
        _session_through(lambda kit: kit.url("/slow")),
        {"failed_with": "TimeoutError", "session_reads": "from-this-tab"},
        ("shell",),
    ),
    "session_through_a_refusal": Scenario(
        _session_through(lambda kit: kit.refused_url),
        {"failed_with": "OnyxwebError", "session_reads": "from-this-tab"},
        ("shell",),
    ),
    "fetches_at_once": Scenario(
        _at_once,
        {
            "reads": [["A"], ["B"]] * 3,
            "headers_sent": [("A", "A")] * 3 + [("B", "B")] * 3,
            "overlapped": True,
        },
        ("shell",),
    ),
    "full_profiles_at_once": Scenario(_profiles_at_once, {"statuses": [200, 200]}, ("full",)),
}


@pytest.mark.parametrize(
    ("name", "engine"),
    [
        pytest.param(name, engine, marks=[NEEDS_SEAMS] if scenario.seams else [])
        for name, scenario in SCENARIOS.items()
        for engine in scenario.engines
    ],
)
def test_scenario(  # noqa: PLR0913  # 4 fixtures, 2 parameters
    server: HTTPServer,
    stalled: Event,
    beaconed: Event,
    gauge: Gauge,
    refused_url: str,
    *,
    name: str,
    engine: Engine,
) -> None:
    """However a fetch ends, it leaves nothing behind: the scenario gives its readings."""
    scenario = SCENARIOS[name]
    kit = Kit(server, stalled, beaconed, gauge, refused_url)
    assert _limited(lambda: scenario.run(kit, engine)) == scenario.expected


def _limited(
    scenario: Callable[[], dict[str, object] | Coroutine[Any, Any, dict[str, object]]],
) -> dict[str, object]:
    """Run a scenario within `SCENARIO_S`, so a hang fails, sync or async.

    It runs on a daemon thread. A sync call that hangs inside the extension cannot be
    interrupted, and a daemon thread lets the test worker exit all the same.
    """
    readings: list[dict[str, object]] = []
    raised: list[BaseException] = []

    def body() -> None:
        try:
            made = scenario()
            readings.append(made if isinstance(made, dict) else run(_awaited(made)))
        except BaseException as error:  # noqa: BLE001  # raised again on the test's thread
            raised.append(error)

    worker = Thread(target=body, daemon=True)
    worker.start()
    worker.join(SCENARIO_S)
    if worker.is_alive():
        pytest.fail(f"the scenario did not finish within {SCENARIO_S} s")
    if raised:
        raise raised[0]
    return readings[0]


async def _awaited(scenario: Coroutine[Any, Any, dict[str, object]]) -> dict[str, object]:
    """Await an async scenario."""
    return await scenario

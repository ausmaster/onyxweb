"""C4 isolation — a fetch after any earlier fetches gives what a fresh client gives.

Pooled tabs are reused, and a per-fetch setting changes the tab's CDP state: extra
headers, init scripts, blocked URLs, the Fetch domain for navigation blocking, a
screenshot's viewport. Each must be undone before the tab serves again. ``LEAKS``
runs earlier fetches with one setting on a one-tab client, then a control fetch,
and compares the control with the same fetch on a fresh client: the requests the
server saw, the beacons that loaded, status, final URL, redirects, HTML, console,
in-page state, and the page's size and screen. Every row
also runs with the earlier fetch timing out, where the setting applies before
navigation, and checks the earlier fetch really differed from the fresh one.

Such a row also runs with the earlier fetch cancelled by its caller while its
request is at the server, on both engines, on a tab that has fetched before; the
plain row also runs on a fresh tab. A tab goes back to the pool settled,
whatever ended its fetch, so the control fetch never has to clear a navigation an
earlier fetch left open: `_cleared_navigations` counts each one it clears.

A cut leaves nothing else either. A session's next fetch carries none of the cut
fetch's settings, and keeps what the session's pages stored, even with every tab in use,
and no other caller meets it. A session's fetch cut while the session makes its tab again
leaves no tab. The cut page sends no
request once it is cut. A fetch cut while its tab is being made leaves no tab: the
pool holds the page targets a fresh client holds, counted on Chrome's DevTools port. A fetch
cut once its remade tab is sent to it gives the pool back its slot and its permit. A fetch
whose undo fails, or that ended uncleanly, has its tab replaced, so the next fetch meets none of
its settings and no navigation it left open.
A page that asks to stay is left and closed all the same. A tab the pool fails to make
leaves no page target either.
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
from threading import Event, Lock
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, Literal
from urllib.request import urlopen

import pytest
from onyxweb import AsyncClient, Click, Client, OnyxwebError, RenderResult, _onyxweb
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

cleared_navigations = _onyxweb._cleared_navigations  # noqa: SLF001  # the extension's test seam
# The fault injectors exist only in a build with the cargo feature `test-seams`, as CI's and
# the gate's builds are. A release build leaves them out, and the rows that drive them skip.
SEAMS = hasattr(_onyxweb, "_hold_handover")
# The gate and CI set it, so a build without the injectors fails there instead of skipping.
SEAMS_REQUIRED = bool(environ.get("REQUIRE_TEST_SEAMS"))
_NEEDS_SEAMS = pytest.mark.skipif(
    not SEAMS and not SEAMS_REQUIRED,
    reason="needs a build with the cargo feature test-seams",
)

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
SCENARIO_S = 60  # longest one cut scenario may take, so a hang fails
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
        s.expect_request("/timer").respond_with_data(
            "<html><body><script>setInterval(() => console.error('TIMER_' + 'LEAK'), 5)"
            "</script></body></html>",
            content_type="text/html",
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


LEAKS: dict[str, Leak] = {
    # No setting: only the navigation the earlier fetch left can reach the control.
    "another_page": Leak(({},), path="/elsewhere"),
    "extra_headers": Leak(({"extra_headers": {"X-Leak": "call"}},)),
    "header_over_the_clients": Leak(
        ({"extra_headers": {"X-Leak": "call"}},), client={"extra_headers": {"X-Leak": "client"}}
    ),
    "referer": Leak(({"extra_headers": {"Referer": "http://foo.bar/leak"}},)),
    "clients_referer_after_a_per_call_header": Leak(
        ({"extra_headers": {"X-Other": "call"}},),
        client={"extra_headers": {"Referer": "http://foo.bar/base"}},
    ),
    "one_script": Leak(({"scripts": ["window.__leak = 'script'; console.error('LEAK_SCRIPT')"]},)),
    "three_scripts": Leak(
        ({"scripts": ["console.error('LEAK_" + tag + "')" for tag in "ABC"]},),
    ),
    "different_scripts_in_turn": Leak(
        tuple({"scripts": [f"window.__leak = 'turn{turn}'"]} for turn in range(3))
    ),
    "block_urls": Leak(({"block_urls": ["*://*:*/beacon/leak.png"]},)),
    "block_urls_over_the_clients": Leak(
        ({"block_urls": ["*://*:*/beacon/leak.png"]},),
        client={"block_urls": ["*://*:*/beacon/client.png"]},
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
    "action_error": Leak(({"actions": [Click(selector="#missing_LEAK")]},), times_out=False),
    "post_load_script_mutation": Leak(({"post_load_scripts": [_MUTATE]},), times_out=False),
    "prior_page_timers": Leak(({},), path="/timer", times_out=False),
    "redirect_chain": Leak(({},), path="/redirect", times_out=False),
    # A URL differing only by fragment used to continue the loaded page on the same tab.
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
            marks=[
                mark
                for mark in (_NEEDS_SEAMS if row.fails_undo else None,)
                if mark is not None
            ],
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


def _seam(name: str) -> Callable[..., Any]:
    """Look up a fault injector of a build with the cargo feature `test-seams`."""
    if not SEAMS:
        pytest.fail("REQUIRE_TEST_SEAMS is set, but this build lacks the cargo feature test-seams")
    seam: Callable[..., Any] = getattr(_onyxweb, name)
    return seam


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
def test_fetch_after_earlier_fetches_matches_a_fresh_client(  # noqa: PLR0913  # 3 fixtures, 3 parameters
    server: HTTPServer,
    stalled: Event,
    fresh: dict[str, dict[str, object]],
    *,
    name: str,
    earlier: str,
    engine: Engine,
) -> None:
    """The control fetch after the row's earlier fetches is the same fetch on a fresh client."""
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
                    _seam("_fail_next_undo")()
                seen = _observe(client.fetch, server, server.url_for(row.path), **kwargs)
                assert seen != expected, "the earlier fetch showed nothing of its setting"
        cleared = cleared_navigations()
        observed = _observe(client.fetch, server, control)
        assert (observed, cleared_navigations() - cleared) == (expected, 0)


@pytest.mark.parametrize("engine", ENGINES)
def test_session_cut(server: HTTPServer, stalled: Event, engine: Engine) -> None:
    """A session's fetch cut mid-navigation leaves its settings off the session's next fetch.

    The session keeps its tab's browser context, so what its pages stored is still there. No
    existing test fits: a session holds its tab across fetches, and every ``LEAKS`` row leases a
    tab from the pool for each fetch.
    """

    async def scenario() -> tuple[str | None, str | None]:
        async with (
            timeout(SCENARIO_S),
            AsyncClient(concurrency=1, engine=engine) as client,
            client.session() as session,
        ):
            await session.fetch(server.url_for("/mark"))
            header = {"extra_headers": {"X-Leak": "call"}}
            await _cut(session.fetch, stalled, server.url_for("/stall"), header)
            seen = len(server.log)
            read = await session.fetch(server.url_for("/read"))
            sent = [req for req, _ in server.log[seen:] if req.path == "/read"]
            return read.title, sent[0].headers.get("X-Leak")

    assert run(scenario()) == ("from-this-tab", None)


async def _contexts_after_cut(
    server: HTTPServer, stalled: Event, engine: Engine
) -> tuple[bool, dict[str, str | None]]:
    """Cut a session's fetch while every tab is in use and another caller waits for one.

    Returns whether every tab was in use at the cut, and what each caller's page then read.
    """
    async with (
        timeout(SCENARIO_S),
        AsyncClient(concurrency=2, engine=engine) as client,
        client.session() as session,
    ):
        await session.fetch(server.url_for("/mark"))
        stalled.clear()
        holding = create_task(client.fetch(server.url_for("/stall") + "?turn=hold"))
        assert await to_thread(stalled.wait, CUT_WAIT_S), "the other tab was never taken"
        waiting = create_task(client.fetch(server.url_for("/read_held")))
        await _cut(session.fetch, stalled, server.url_for("/stall") + "?turn=cut", {})
        busy = not holding.done()
        mine = await session.fetch(server.url_for("/read"))
        theirs = await waiting
        await holding
        return busy, {"session": mine.title, "other_caller": theirs.title}


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("whose", "reads"), [("session", "from-this-tab"), ("other_caller", "none")]
)
def test_session_context(
    server: HTTPServer, stalled: Event, engine: Engine, whose: str, reads: str
) -> None:
    """A session's fetch cut while every tab is in use leaves the session its own context.

    Another caller waits for a tab when the cut lands, and its page reads none of what the
    session's pages stored. No existing test fits: `test_session_cut` has a tab free, so no
    caller can take the session's tab before the session fetches again.
    """
    busy, read = run(_contexts_after_cut(server, stalled, engine))
    assert (busy, read[whose]) == (True, reads)


@pytest.mark.parametrize("engine", ENGINES)
def test_cut_page(server: HTTPServer, stalled: Event, beaconed: Event, engine: Engine) -> None:
    """A page cut before its document lands never asks for what that document names.

    Its response lands `SLOW_S` after the cut, and asks for `/beacon/cut.png`. Left to run, the
    tab would send that request with the cut fetch's own header. Fetched uncut first, the page
    asks for it, so the route can show what the cut page must not send. No existing test fits:
    a ``LEAKS`` row compares a later fetch, and this one watches the cut page itself.
    """

    async def scenario() -> tuple[bool, bool]:
        async with timeout(SCENARIO_S), AsyncClient(concurrency=1, engine=engine) as client:
            beaconed.clear()
            await client.fetch(server.url_for("/cut_page"))
            uncut = beaconed.is_set()
            beaconed.clear()
            header = {"extra_headers": {"X-Leak": "call"}}
            await _cut(client.fetch, stalled, server.url_for("/cut_page"), header)
            return uncut, await to_thread(beaconed.wait, SLOW_S + 1.0)

    assert run(scenario()) == (True, False)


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


@pytest.mark.parametrize("engine", ENGINES)
def test_cut_remake(server: HTTPServer, engine: Engine) -> None:
    """A fetch cut while the pool makes its tab leaves the pool's page targets as they were.

    A config change makes the pool make each tab again on its next fetch. Each fetch is cut once
    the tab it is making is listed, so the cut lands after the browser was asked for the tab.
    No existing test fits: it counts the browser's page targets, which no fetch's output shows.
    """
    port = _free_port()

    async def scenario() -> tuple[int, int, int]:
        args = [f"remote-debugging-port={port}"]
        async with (
            timeout(SCENARIO_S),
            AsyncClient(concurrency=1, engine=engine, chrome_args=args) as client,
        ):
            await client.fetch(server.url_for("/elsewhere"))
            before = await _settled_targets(port)
            landed = 0
            for turn in range(CUTS):
                client.update_config(viewport=(1201 + turn, 800))  # each a change from the last
                known = await to_thread(_page_targets, port)
                fetching = create_task(client.fetch(server.url_for("/elsewhere")))
                # The browser gives no event a test can await for a tab it makes, so the list is
                # read until the tab is in it; each read is a request to the browser.
                deadline = monotonic() + CUT_WAIT_S
                while monotonic() < deadline and not (await to_thread(_page_targets, port)) - known:
                    continue
                fetching.cancel()
                with suppress(CancelledError):
                    await fetching
                landed += fetching.cancelled()
            await client.fetch(server.url_for("/elsewhere"))
            return len(before), len(await _settled_targets(port)), landed

    before, after, landed = run(scenario())
    assert landed == CUTS, "a fetch ended before its cut, so it proves nothing"
    assert after == before


@pytest.mark.parametrize("engine", ENGINES)
def test_failed_remake(server: HTTPServer, engine: Engine) -> None:
    """A tab the pool fails to make leaves the pool's page targets as they were.

    The browser refuses the timezone once the tab's page is open, so each fetch fails while
    its tab is being made. A config the browser accepts then makes the tab again.
    No existing test fits: every other test makes its tabs with a config the browser accepts.
    """
    port = _free_port()
    args = [f"remote-debugging-port={port}"]
    with Client(concurrency=1, engine=engine, chrome_args=args) as client:
        client.fetch(server.url_for("/elsewhere"))
        before = run(_settled_targets(port))
        client.update_config(timezone="Not/A_Zone")
        for _ in range(CUTS):
            with pytest.raises(OnyxwebError, match="timezone"):
                client.fetch(server.url_for("/elsewhere"))
        client.update_config(timezone=None)
        client.fetch(server.url_for("/elsewhere"))
        assert len(run(_settled_targets(port))) == len(before)


@pytest.mark.parametrize("engine", ENGINES)
def test_page_slow_to_leave(server: HTTPServer, engine: Engine) -> None:
    """A page slow to leave delays the next fetch on its tab, and fails none.

    No existing test fits: every other page here leaves its tab at once.
    """
    server.expect_request("/slow_to_leave").respond_with_data(
        _SLOW_TO_LEAVE_PAGE, content_type="text/html"
    )
    with Client(concurrency=1, engine=engine) as client:
        client.fetch(server.url_for("/slow_to_leave"))
        assert "left" in client.fetch(server.url_for("/elsewhere"))


@pytest.mark.parametrize("engine", ENGINES)
def test_cut_guarded_page(server: HTTPServer, beaconed: Event, engine: Engine) -> None:
    """A fetch cut on a page that asks to stay leaves the pool's page targets as they were.

    Each fetch clicks the page's button, which gives the page user activation, and is cut once
    the click's request reaches the server. Its tab is then closed while the page asks to stay.
    No existing test fits: `test_cut_remake` counts tabs cut while they are made, not closed.
    """
    port = _free_port()
    click = {"actions": [Click(selector="#stay", wait_after_ms=int(SLOW_S * 1000))]}

    async def scenario() -> tuple[int, int]:
        args = [f"remote-debugging-port={port}"]
        async with (
            timeout(SCENARIO_S),
            AsyncClient(concurrency=1, engine=engine, chrome_args=args) as client,
        ):
            await client.fetch(server.url_for("/elsewhere"))
            before = await _settled_targets(port)
            for turn in range(CUTS):
                url = server.url_for("/guarded") + f"?turn={turn}"
                await _cut(client.fetch, beaconed, url, click)
            await client.fetch(server.url_for("/elsewhere"))
            return len(before), len(await _settled_targets(port))

    before, after = run(scenario())
    assert after == before


@pytest.mark.parametrize("engine", ENGINES)
def test_cut_session_remake(server: HTTPServer, stalled: Event, engine: Engine) -> None:
    """A session's fetch cut while the session makes its tab again leaves no tab behind.

    Each turn cuts a session fetch mid-navigation, so its tab is to be made again, then cuts the
    session's next fetch once the tab it is making is listed. No existing test fits:
    `test_cut_remake` has the pool make a tab, and a session makes its own, in place.
    """
    port = _free_port()

    async def scenario() -> tuple[int, int, int]:
        args = [f"remote-debugging-port={port}"]
        async with (
            timeout(SCENARIO_S),
            AsyncClient(concurrency=1, engine=engine, chrome_args=args) as client,
            client.session() as session,
        ):
            await session.fetch(server.url_for("/elsewhere"))
            before = await _settled_targets(port)
            landed = 0
            for _ in range(CUTS):
                await _cut(session.fetch, stalled, server.url_for("/stall"), {})
                known = await to_thread(_page_targets, port)
                fetching = create_task(session.fetch(server.url_for("/elsewhere")))
                deadline = monotonic() + CUT_WAIT_S
                while monotonic() < deadline and not (await to_thread(_page_targets, port)) - known:
                    continue
                fetching.cancel()
                with suppress(CancelledError):
                    await fetching
                landed += fetching.cancelled()
            await session.fetch(server.url_for("/elsewhere"))
            return len(before), len(await _settled_targets(port)), landed

    before, after, landed = run(scenario())
    assert landed == CUTS, "a fetch ended before its cut, so it proves nothing"
    assert after == before


@_NEEDS_SEAMS
@pytest.mark.parametrize("engine", ENGINES)
def test_cut_handover(server: HTTPServer, engine: Engine) -> None:
    """A fetch cut once its remade tab is sent to it, before it reads it, leaves the pool whole.

    The pool has 1 tab, so the client's next fetch gets one only if the cut gave its slot back.
    No existing test fits: `test_cut_remake` cuts while the browser makes the tab, and only a
    seam holds a fetch in the moment after the tab is sent.
    """
    hold_handover, handover_held = _seam("_hold_handover"), _seam("_handover_held")

    async def scenario() -> tuple[bool, bool, int]:
        async with timeout(SCENARIO_S), AsyncClient(concurrency=1, engine=engine) as client:
            await client.fetch(server.url_for("/elsewhere"))
            client.update_config(viewport=(1201, 800))  # so the next fetch makes its tab again
            hold_handover(hold=True)
            try:
                fetching = create_task(client.fetch(server.url_for("/elsewhere")))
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
                after = await client.fetch(server.url_for("/elsewhere"))
            return held, fetching.cancelled(), after.status_code

    assert run(scenario()) == (True, True, 200)


# `localStorage` belongs to one tab's browser context and survives a fetch, so a page that reads
# it names the tab it landed on. Written by one page, read by the next.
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


def _probe_server() -> HTTPServer:
    server = HTTPServer(threaded=True)
    server.expect_request("/mark").respond_with_data(_SESSION_MARK, content_type="text/html")
    server.expect_request("/read").respond_with_data(_SESSION_READ, content_type="text/html")
    server.start()
    return server


def test_a_session_keeps_its_tab_while_other_tabs_are_in_use() -> None:
    """A session's fetches share one tab, and so share what the first one left in it.

    New test: every other fetch resets its tab to about:blank first, so it cannot depend on what
    an earlier fetch left there — which makes a session the only way to follow a page whose next
    step depends on state the page above it set. Two tabs are in the pool and one is leased to the
    session, so the sessionless fetch below cannot land on the session's tab: the reading says
    which tab was used, not merely that a tab was reused.
    """
    server = _probe_server()
    try:
        with Client(concurrency=2) as client, client.session() as session:
            assert session.fetch(server.url_for("/mark")).status_code == 200
            # Another caller's fetch runs on the other tab and sees nothing of that state.
            assert client.fetch(server.url_for("/read")).title == "none"
            # The session's own fetches stay on its tab, with the state the first one left.
            assert session.fetch(server.url_for("/read")).title == "from-this-tab"
            assert session.fetch(server.url_for("/read")).title == "from-this-tab"
    finally:
        server.clear()
        server.stop()


def test_an_async_session_keeps_its_tab_too() -> None:
    """The async shape leases its tab the same way — a separate entry point in the extension.

    New test: the async session is its own pair of methods, so the sync case above cannot vouch
    for it.
    """
    server = _probe_server()

    async def probe() -> tuple[str | None, str | None]:
        async with AsyncClient(concurrency=2) as client, client.session() as session:
            await session.fetch(server.url_for("/mark"))
            theirs = await client.fetch(server.url_for("/read"))
            mine = await session.fetch(server.url_for("/read"))
            return theirs.title, mine.title

    try:
        assert run(probe()) == ("none", "from-this-tab")
    finally:
        server.clear()
        server.stop()


def test_two_sessions_are_two_tabs() -> None:
    """Sessions do not share a tab with each other: what one leaves behind is not the other's.

    New test: the counterpart of the case above — a session isolates a caller's state from other
    callers as firmly as a sessionless fetch does, so a session cannot be used to read another's
    page.
    """
    server = _probe_server()
    try:
        with Client(concurrency=2) as client, client.session() as first, client.session() as second:
            assert first.fetch(server.url_for("/mark")).status_code == 200
            assert first.fetch(server.url_for("/read")).title == "from-this-tab"
            assert second.fetch(server.url_for("/read")).title == "none"
    finally:
        server.clear()
        server.stop()


def test_simultaneous_fetches_keep_their_own_settings(server: HTTPServer, gauge: Gauge) -> None:
    """Two fetches in flight at once on a two-tab client each see only their own settings.

    Every ``LEAKS`` row is a sequence on one tab, so none can overlap two fetches.
    """
    gauge.peak = 0
    seen = len(server.log)
    with Client(concurrency=2) as client, ThreadPoolExecutor(max_workers=2) as pool:
        for _ in range(3):
            futures = {
                who: pool.submit(
                    client.fetch,
                    server.url_for("/who") + f"?id={who}",
                    extra_headers={"X-Leak": who},
                    scripts=[f"window.__leak = '{who}'"],
                    post_load_scripts=["window.__leak"],
                )
                for who in ("A", "B")
            }
            for who, future in futures.items():
                assert future.result().post_load_results == [who]
    requests = [req for req, _ in server.log[seen:] if req.path == "/who"]
    assert len(requests) == 6
    assert all(req.headers.get("X-Leak") == req.args["id"] for req in requests)
    assert gauge.peak == 2, "the fetches never overlapped, so this proves nothing"


def _full_client() -> Client:
    """A full-engine Client; skips the test when full Chrome is absent."""
    try:
        return Client(engine="full", concurrency=1, navigation_timeout_ms=20_000)
    except OnyxwebError as e:
        if "not found" in str(e).lower():
            pytest.skip(f"full Chrome unavailable: {e}")
        raise


@pytest.mark.parametrize("how", ["timeout", "refused"])
def test_a_session_keeps_its_tab_through_a_failure_that_is_not_the_browsers(
    how: str, refused_url: str
) -> None:
    """A fetch that fails inside a session does not cost the session its tab, or its own outcome.

    A session gives its tab up only when the tab is gone. A timeout leaves the tab on about:blank
    with its browser context intact, so what the session's pages stored is still there for its
    next fetch; handing the tab back would lease a recreated one, and a caller working through a
    run of requests would lose that state with no error to tell it so. The reading fetch after the
    failure must also be its own page: the failed fetch's cause is not the next fetch's, which is
    what a held tab reads back if it keeps the per-fetch staging the pool clears on hand-out.
    """

    def slow(_r: Request) -> Response:
        sleep(6)  # past the failing fetch's budget, so it fails as a navigation timeout
        return Response("late", content_type="text/html")

    server = _probe_server()
    server.expect_request("/slow").respond_with_handler(slow)
    try:
        with Client(concurrency=1) as client, client.session() as session:
            session.fetch(server.url_for("/mark"))
            assert session.fetch(server.url_for("/read")).title == "from-this-tab"
            if how == "timeout":
                with pytest.raises(TimeoutError):
                    session.fetch(server.url_for("/slow"), timeout_ms=1000)
            else:
                with pytest.raises(OnyxwebError):
                    session.fetch(refused_url)
            assert session.fetch(server.url_for("/read")).title == "from-this-tab"
    finally:
        server.clear()
        server.stop()


@pytest.mark.parametrize("together", [True, False], ids=["at_once", "one_after_another"])
def test_full_engine_clients_keep_separate_profiles(together: bool) -> None:
    """Real Chrome's ProcessSingleton refuses a profile dir already open or left locked.

    Each Client gets its own temporary profile, so two run at once and a second
    starts cleanly after the first closes. The shell engine has no ProcessSingleton,
    which is why a shared default dir once hid this.
    """
    page = "data:text/html,<html><body>x</body></html>"
    first = _full_client()
    try:
        if together:
            second = _full_client()
            try:
                assert second.fetch(page).status_code == 200
            finally:
                second.close()
        assert first.fetch(page).status_code == 200
    finally:
        first.close()
    if not together:
        again = _full_client()
        try:
            assert again.fetch(page).status_code == 200
        finally:
            again.close()

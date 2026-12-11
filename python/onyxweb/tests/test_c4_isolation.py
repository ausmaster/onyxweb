"""C4 isolation — a fetch after any earlier fetches gives what a fresh client gives.

Pooled tabs are reused, and a per-fetch setting changes the tab's CDP state: extra
headers, init scripts, blocked URLs, the Fetch domain for navigation blocking. Each
must be undone before the tab serves again. ``LEAKS`` runs earlier fetches with one
setting on a one-tab client, then a control fetch, and compares the control with
the same fetch on a fresh client: the requests the server saw, the beacons that
loaded, status, final URL, redirects, HTML, console and in-page state. Every row
also runs with the earlier fetch timing out, where the setting applies before
navigation, and checks the earlier fetch really differed from the fresh one.

Such a row also runs with the earlier fetch cancelled by its caller while its
request is at the server, on both engines, on a tab that has fetched before; the
plain row also runs on a fresh tab. A tab goes back to the pool settled,
whatever ended its fetch, so the control fetch never has to clear a navigation an
earlier fetch left open: `_cleared_navigations` counts each one it clears.
"""

from __future__ import annotations

from asyncio import CancelledError, create_task, run, to_thread
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from json import dumps
from random import Random
from threading import Event, Lock
from time import sleep
from typing import TYPE_CHECKING, Any, Literal

import pytest
from onyxweb import AsyncClient, Click, Client, OnyxwebError, RenderResult, _onyxweb
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

if TYPE_CHECKING:
    from collections.abc import Callable

cleared_navigations = _onyxweb._cleared_navigations  # noqa: SLF001  # the extension's test seam

_LEAK_PAGE = (
    "<html><body><p id='state'>fresh</p>"
    "<img src='/beacon/leak.png'><img src='/beacon/client.png'>"
    "<button id='go' onclick=\"document.getElementById('state').textContent = 'clicked';"
    " location.href = '/elsewhere'\">go</button>"
    "<script>console.error('PAGE_' + 'LOG'); window.__visits = (window.__visits || 0) + 1;"
    "</script></body></html>"
)
# Read after load on every observed fetch: state a setting may have left behind.
_READ = (
    "({state: document.getElementById('state') && document.getElementById('state').textContent,"
    " visits: window.__visits || 0, leak: window.__leak || null})"
)
_MUTATE = "document.getElementById('state').textContent = 'MUTATED'; window.__leak = 'pls'"
# `load` waits for the image, so a fetch at `domcontentloaded` leaves its navigation open.
_HELD_PAGE = "<html><body><p>held</p><img src='/held.png'></body></html>"
# The same, and 50 ms after `DOMContentLoaded` the page's main thread is busy for 3 s.
_BUSY_PAGE = (
    "<html><body><p>busy</p><img src='/held.png'><script>"
    "addEventListener('DOMContentLoaded', () => setTimeout(() => {"
    " const end = Date.now() + 3000; while (Date.now() < end) {} }, 50))</script></body></html>"
)
TIMEOUT_MS = 400  # earlier fetch's budget when it must time out
SLOW_S = 1.0  # the slow page, past TIMEOUT_MS plus the tab reset
HELD_S = 1.5  # how long the held image takes, past the control fetch
CUT_WAIT_S = 5.0  # longest a cancelled fetch may take to reach the server
# A timed-out or cancelled request may finish during a later fetch.
_IGNORED = ("/slow", "/stall", "/held.png")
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
def server(gauge: Gauge, stalled: Event) -> Iterator[HTTPServer]:
    """Serve every page this file fetches, on threads, so a slow page holds up no other."""

    def slow(_request: Request) -> Response:
        sleep(SLOW_S)
        return Response("<html><body>late</body></html>", content_type="text/html")

    def stall(_request: Request) -> Response:
        stalled.set()
        sleep(SLOW_S)
        return Response("<html><body>late</body></html>", content_type="text/html")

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
        s.expect_request("/elsewhere").respond_with_data("<p>left</p>", content_type="text/html")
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
        s.expect_request("/held.png").respond_with_handler(held)
        s.expect_request("/who").respond_with_handler(who)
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
    then: str = ""  # appended to the control fetch's URL
    times_out: bool = True  # also run with each earlier fetch timing out, and cancelled
    engines: tuple[Engine, ...] = ("shell",)  # where the completing and timing-out runs go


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
    if not row.client and row.path == "/leak" and not row.then
    for kwargs in row.earlier
]
LEAKS["mixed_soak"] = Leak(tuple(Random(1234).choices(_SOAK_PICKS, k=30)), times_out=False)

LEAK_CASES = [
    *(
        (name, earlier, engine)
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
]


@pytest.fixture(scope="module")
def fresh() -> dict[str, dict[str, object]]:
    """The control fetch on a fresh client, cached by client kwargs and URL."""
    return {}


async def _cut(client: AsyncClient, stalled: Event, url: str, kwargs: dict[str, Any]) -> None:
    """Fetch `url`, and cancel the fetch once its request is at the server: mid-navigation."""
    stalled.clear()
    fetching = create_task(client.fetch(url, **kwargs))
    assert await to_thread(stalled.wait, CUT_WAIT_S), "the cut fetch never reached the server"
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
        for turn, kwargs in enumerate(row.earlier):
            run(_cut(client, stalled, server.url_for("/stall") + f"?turn={turn}", kwargs))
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
                slow = server.url_for("/slow") + f"?turn={turn}"
                with pytest.raises(TimeoutError):
                    client.fetch(slow, timeout_ms=TIMEOUT_MS, **kwargs)
            else:
                seen = _observe(client.fetch, server, server.url_for(row.path), **kwargs)
                assert seen != expected, "the earlier fetch showed nothing of its setting"
        cleared = cleared_navigations()
        observed = _observe(client.fetch, server, control)
        assert (observed, cleared_navigations() - cleared) == (expected, 0)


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

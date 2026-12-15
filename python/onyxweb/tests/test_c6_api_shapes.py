"""C6 API shapes — 1 input through any call shape gives the same result.

Sync and async methods share 1 Rust implementation per operation, and the module-level
functions, ``batch`` and ``fetch_all`` wrap the same capture. 3 general checks:

- ``SHAPES``: every shape gives ``Client.fetch``'s page, read through every view, and every
  shape that captures an image gives a viewport-sized PNG. A result saved and loaded again is
  1 more shape.

- ``PARALLEL``: calls driven at once through 1 client reach the client's ``concurrency`` and
  never pass it. Each gives its own result or its own failure. The server counts requests in
  flight.

- An awaited fetch leaves the event loop free.

A case is an input. A capture mode ``batch`` refuses is a written test.
"""

from __future__ import annotations

from asyncio import gather, run, sleep, timeout  # noqa: TID251  # the ticker's sleeps are the input
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from struct import unpack
from threading import Lock
from time import perf_counter
from time import sleep as time_sleep
from typing import Any, Final, Literal, cast

import pytest
from conftest import PNG_MAGIC, reloaded
from onyxweb import (
    AsyncClient,
    Client,
    FetchConfig,
    FetchResult,
    OnyxwebError,
    RenderResult,
    afetch,
    afetch_all,
    ascreenshot,
    fetch,
    fetch_all,
    screenshot,
)
from onyxweb.records import PAGE_BUCKETS
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

VIEWPORT: Final[tuple[int, int]] = (1200, 800)  # ViewportConfig's default, so every image's size
SLOW_S: Final[float] = 0.3  # how long the slow page takes, so requests overlap
DEFAULT_CONCURRENCY: Final[int] = 16  # ClientConfig's default, which the module functions use
LIMIT_S: Final[float] = 30.0  # the most an async test may take
# The console text is put together at run time, so the script's source cannot supply it.
_PAGE: Final[str] = (
    "<html><head><title>Shape Page</title></head><body><p>one</p><p>two</p>"
    "<script>console.error('SHAPE_' + 'ERROR')</script></body></html>"
)
CONFIG: Final[FetchConfig] = FetchConfig(
    post_load_scripts=["document.title + '/' + document.querySelectorAll('p').length"]
)

Result = RenderResult | FetchResult | bytes | Exception
Kind = Literal["sync", "async"]
PoolFor = Callable[[Kind, int], Any]  # a client of this kind with this concurrency


@dataclass
class Gauge:
    """Counts the requests the slow page is serving at once."""

    now: int = 0
    peak: int = 0
    lock: Lock = field(default_factory=Lock)

    def handle(self, _request: Request) -> Response:
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        try:
            time_sleep(SLOW_S)
        finally:
            with self.lock:
                self.now -= 1
        return Response("<html><body>SLOW_PAGE</body></html>", content_type="text/html")


@pytest.fixture(scope="module")
def gauge() -> Gauge:
    """Give the gauge the slow page reports to."""
    return Gauge()


@pytest.fixture(scope="module")
def server(gauge: Gauge) -> Iterator[HTTPServer]:
    """Serve the shape page and the slow page, on threads so slow requests overlap."""
    with HTTPServer(threaded=True) as s:
        s.expect_request("/shape").respond_with_response(
            Response(
                _PAGE,
                content_type="text/html",
                headers=[("X-Bw", "shape"), ("Set-Cookie", "sid=xyz; Path=/")],
            )
        )
        s.expect_request("/slow").respond_with_handler(gauge.handle)
        yield s


@pytest.fixture(scope="module")
def pool_for() -> Iterator[PoolFor]:
    """Give the client of a kind and a concurrency, launched once a module."""
    made: dict[tuple[Kind, int], Client | AsyncClient] = {}

    def _pool(kind: Kind, concurrency: int) -> Client | AsyncClient:
        if (kind, concurrency) not in made:
            made[kind, concurrency] = (Client if kind == "sync" else AsyncClient)(
                concurrency=concurrency
            )
        return made[kind, concurrency]

    yield _pool
    for client in made.values():
        if isinstance(client, Client):
            client.close()
        else:
            run(client.aclose())


def _signature(r: RenderResult) -> dict[str, object]:
    """Give everything a fetch reports that does not vary between 2 fetches of 1 page."""
    m = r.metadata
    return {
        "html": r.html,
        "title": r.title,
        "status": (r.status_code, m.status_code, m.status_text),
        "urls": (r.final_url, m.final_url, m.request_url),
        "headers": {k: v for k, v in r.headers.items() if k.lower() != "date"},
        "cookies": r.headers.cookies,
        "console": [(msg.type, msg.text) for msg in r.console_messages],
        "errors": r.errors,
        "post_load_results": r.post_load_results,
        "body": (m.content_length, m.body_hashes),
        "anti_bot": r.anti_bot,
        # What the page holds, read through every bucket, the text and search.
        "text": r.text,
        "overview": repr(r.overview()),
        "buckets": {name: getattr(r, name).asdict() for name in PAGE_BUCKETS},
        "search": {name: b.asdict() for name, b in r.search("SHAPE").items()},
    }


@pytest.fixture(scope="module")
def baseline(pool_for: PoolFor, server: HTTPServer) -> dict[str, object]:
    """Give ``Client.fetch``'s signature of the page, which every shape must reproduce."""
    r = pool_for("sync", 1).fetch(server.url_for("/shape"), config=CONFIG)
    # The signature carries each thing a shape could drop.
    assert r.title == "Shape Page"
    assert r.headers["x-bw"] == "shape"
    assert r.headers.cookies == {"sid": "xyz"}
    assert [(m.type, m.text) for m in r.console_messages] == [("error", "SHAPE_ERROR")]
    assert r.post_load_results == ["Shape Page/2"]
    return _signature(r)


def _png_size(data: bytes) -> tuple[int, int]:
    """Give a PNG's width and height, read from its header."""
    assert data[:8] == PNG_MAGIC
    width, height = unpack(">II", data[16:24])
    return width, height


async def _ready(value: Result) -> Result:
    return value


async def _only(results: Awaitable[list[Result]]) -> Result:
    [one] = await results
    return one


# A shape takes the client maker and the page's URL, and gives what a caller gets back.
Shape = Callable[[PoolFor, str], Awaitable[Result]]
SHAPES: Final[dict[str, Shape]] = {
    "client_fetch": lambda c, url: _ready(c("sync", 1).fetch(url, config=CONFIG)),
    "client_fetch_all": lambda c, url: _ready(c("sync", 1).fetch_all(url, config=CONFIG)),
    "client_screenshot": lambda c, url: _ready(c("sync", 1).screenshot(url)),
    "client_batch_html": lambda c, url: _ready(c("sync", 1).batch([url], config=CONFIG)[0]),
    "client_batch_both": lambda c, url: _ready(
        c("sync", 1).batch([url], capture="both", config=CONFIG)[0]
    ),
    "client_batch_png": lambda c, url: _ready(c("sync", 1).batch([url], capture="png")[0]),
    "client_batch_generator": lambda c, url: _ready(
        c("sync", 1).batch((u for u in [url]), config=CONFIG)[0]
    ),
    "client_batch_tuple": lambda c, url: _ready(c("sync", 1).batch((url,), config=CONFIG)[0]),
    "snapshot_round_trip": lambda c, url: _ready(reloaded(c("sync", 1).fetch(url, config=CONFIG))),
    "async_client_fetch": lambda c, url: c("async", 1).fetch(url, config=CONFIG),
    "async_client_fetch_all": lambda c, url: c("async", 1).fetch_all(url, config=CONFIG),
    "async_client_screenshot": lambda c, url: c("async", 1).screenshot(url),
    "async_client_batch_html": lambda c, url: _only(c("async", 1).batch([url], config=CONFIG)),
    "async_client_batch_both": lambda c, url: _only(
        c("async", 1).batch([url], capture="both", config=CONFIG)
    ),
    "async_client_batch_png": lambda c, url: _only(c("async", 1).batch([url], capture="png")),
    "async_client_batch_generator": lambda c, url: _only(
        c("async", 1).batch((u for u in [url]), config=CONFIG)
    ),
    "module_fetch": lambda _c, url: _ready(fetch(url, config=CONFIG)),
    "module_fetch_all": lambda _c, url: _ready(fetch_all(url, config=CONFIG)),
    "module_screenshot": lambda _c, url: _ready(screenshot(url)),
    "module_afetch": lambda _c, url: afetch(url, config=CONFIG),
    "module_afetch_all": lambda _c, url: afetch_all(url, config=CONFIG),
    "module_ascreenshot": lambda _c, url: ascreenshot(url),
}


@pytest.mark.parametrize("name", list(SHAPES))
async def test_shapes(
    pool_for: PoolFor, server: HTTPServer, baseline: dict[str, object], name: str
) -> None:
    """Every shape gives ``Client.fetch``'s page, and a viewport-sized PNG when it captures 1.

    A ``FetchResult`` forwards its page's fields rather than keeping copies.
    """
    async with timeout(LIMIT_S):
        out = await SHAPES[name](pool_for, server.url_for("/shape"))
    assert isinstance(out, RenderResult | FetchResult | bytes), repr(out)
    if isinstance(out, FetchResult):
        page = out.html
        assert (out.errors, out.console_messages) == (page.errors, page.console_messages)
        assert (out.final_url, out.status_code) == (page.final_url, page.status_code)
        assert out.elapsed_s == page.elapsed_s
        assert out.metadata is page.metadata and out.headers is page.headers
        assert out.anti_bot == page.anti_bot
        assert _png_size(out.png) == VIEWPORT
        out = page
    if isinstance(out, bytes):
        assert _png_size(out) == VIEWPORT
    else:
        assert _signature(out) == baseline


@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_capture_refused(pool_for: PoolFor, server: HTTPServer, kind: Kind) -> None:
    """A capture mode ``batch`` does not know is refused, and the error names the known ones."""
    client, url = pool_for(kind, 1), server.url_for("/shape")

    async def refuse() -> None:
        """Ask ``batch`` for the unknown capture, and await what the async client gives."""
        got = client.batch([url], capture="invalid")
        if kind == "async":
            await got

    async with timeout(LIMIT_S):
        with pytest.raises(ValueError, match=r"capture must be 'html'\|'png'\|'both'"):
            await refuse()


@dataclass(frozen=True)
class Parallel:
    """Calls driven at once through 1 client, and how."""

    drive: Literal["threads", "gather", "batch", "abatch", "module_gather"]
    calls: int
    concurrency: int = DEFAULT_CONCURRENCY
    workers: int = 0  # Python threads, for the "threads" drive
    one_fails: bool = False  # 1 call goes to a refused port
    queue_ms: int | None = None  # the client's queue timeout, well under a queued URL's wait

    @property
    def peak(self) -> int:
        """Give the requests in flight at once: the callers, capped by the pool."""
        callers = self.workers if self.drive == "threads" else self.calls
        return min(callers, self.calls - self.one_fails, self.concurrency)


PARALLEL: Final[dict[str, Parallel]] = {
    "threads_1_on_1": Parallel("threads", calls=2, concurrency=1, workers=1),
    "threads_4_on_4": Parallel("threads", calls=8, concurrency=4, workers=4),
    # 8 overlapping fetches from 8 threads: the GIL is released while 1 runs.
    "threads_8_on_8": Parallel("threads", calls=8, concurrency=8, workers=8),
    "threads_16_capped_at_4": Parallel("threads", calls=16, concurrency=4, workers=16),
    "threads_one_failure": Parallel("threads", 12, concurrency=4, workers=12, one_fails=True),
    "gather_4": Parallel("gather", calls=4, concurrency=4),
    "batch_4": Parallel("batch", calls=4, concurrency=4),
    "abatch_4": Parallel("abatch", calls=4, concurrency=4),
    "abatch_8_capped_at_4": Parallel("abatch", calls=8, concurrency=4),
    "module_afetch_gather_3": Parallel("module_gather", calls=3),
    # A batch queues every URL on purpose, so a queue timeout must not fail its tail.
    "batch_ignores_the_queue_timeout": Parallel("batch", calls=8, concurrency=2, queue_ms=100),
    "abatch_ignores_the_queue_timeout": Parallel("abatch", calls=8, concurrency=2, queue_ms=100),
    "empty_batch": Parallel("batch", calls=0, concurrency=1),
    "empty_abatch": Parallel("abatch", calls=0, concurrency=1),
}


def _settle(fetch: Callable[[str], RenderResult], url: str) -> Result:
    try:
        return fetch(url)
    except Exception as e:  # a failed call is its exception, as in a batch
        return e


async def _drive(row: Parallel, client: Client | AsyncClient, urls: list[str]) -> list[Any]:
    """Make the row's calls at once, the way it names, and give their results in order."""
    if row.drive == "module_gather":
        return list(await gather(*map(afetch, urls), return_exceptions=True))
    if row.drive == "abatch":
        return list(await cast("AsyncClient", client).batch(urls))
    if row.drive == "gather":
        aio = cast("AsyncClient", client)
        return list(await gather(*map(aio.fetch, urls), return_exceptions=True))
    sync = cast("Client", client)
    if row.drive == "batch":
        return list(sync.batch(urls))
    with ThreadPoolExecutor(max_workers=row.workers) as pool:
        return list(pool.map(lambda u: _settle(sync.fetch, u), urls))


@pytest.mark.parametrize("name", list(PARALLEL))
async def test_parallel(
    pool_for: PoolFor, server: HTTPServer, gauge: Gauge, refused_url: str, name: str
) -> None:
    """Calls at once fill the pool and never pass it, and each gives its own result."""
    row = PARALLEL[name]
    urls = [server.url_for("/slow")] * row.calls
    if row.one_fails:
        urls[row.calls // 2] = refused_url
    client = pool_for("async" if row.drive in ("gather", "abatch") else "sync", row.concurrency)
    before = client.config.snapshot()
    client.update_config(queue_timeout_ms=row.queue_ms)
    gauge.peak = 0
    try:
        async with timeout(LIMIT_S):
            results = await _drive(row, client, urls)
    finally:
        client.update_config(config=before)
    assert len(results) == row.calls
    for url, r in zip(urls, results, strict=True):
        if url == refused_url:
            assert isinstance(r, OnyxwebError), repr(r)
            assert r.kind == "connection_refused"  # a closed port, not "the browser broke"
        else:
            assert isinstance(r, RenderResult), repr(r)
            assert "SLOW_PAGE" in r
    assert gauge.peak == row.peak


async def test_event_loop(pool_for: PoolFor, server: HTTPServer) -> None:
    """An awaited fetch yields the loop: other coroutines keep running meanwhile."""
    stamps: list[float] = []

    async def ticker() -> None:
        for _ in range(10):
            await sleep(0.05)
            stamps.append(perf_counter())

    async def timed_fetch() -> float:
        await pool_for("async", 1).fetch(server.url_for("/slow"), wait_after_ms=300)
        return perf_counter()

    async with timeout(LIMIT_S):
        _, done = await gather(ticker(), timed_fetch())
    # A blocked loop would let the ticks run only after the fetch returned.
    during = sum(stamp < done for stamp in stamps)
    assert during >= 5, f"only {during} of 10 ticks ran while the fetch was in flight"

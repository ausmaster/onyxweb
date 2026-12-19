"""C14 server core — a core call, on any input and any limits, gives 1 outcome and its effects.

A fake client stands in for the browser, so nothing here launches Chrome.

General checks, each over a corpus:

- ``CALLS``: a call with its options, the limits in force and how the browser behaves gives
  its stored outcome. The call is ``fetch``, ``screenshot``, ``fetch_all`` or ``batch``; the
  first and last may select views. The outcome is what came back, the clients built, the URLs
  that reached them and the overrides each carried, the counters, and the log. Whatever the
  input, each call is counted once and each failure once. A batch's result lands in its own
  URL's place, and nothing is held. The log names no query string, credential or failure
  message.

- ``STORES``: pages held and used on a store with caps leave the stored pages held, ids and
  refusals.

- ``LIMITS``: ``ONYXWEB_SERVER_*``, or keyword arguments, give the stored limits or refusal.

- ``SCENARIOS``: clients and sessions over a run of calls give their stored readings. Clients
  are built per engine and replaced when dead; a session's tab is held, closed, expired, capped
  and ended.

- ``VIEWS``: each name a caller may select is the page's own view, encoded as its snapshot is.
"""

from __future__ import annotations

from asyncio import gather, sleep
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from functools import cached_property, partial
from inspect import get_annotations
from json import dumps, loads
from logging import INFO
from os import environ
from re import sub
from typing import Any, Final
from urllib.parse import urlsplit

import onyxweb
import pytest
from conftest import PUBLIC, check_stored
from onyxweb import (
    AntiBot,
    ConsoleMessage,
    FetchResult,
    Hashes,
    OnyxwebError,
    RenderResult,
    ResponseHeaders,
)
from onyxweb.records import PAGE_BUCKETS
from onyxweb.testing import FakeClient, FakeClientFactory
from onyxweb_server.core import (
    ALWAYS,
    PAGE_KEY,
    PAGE_VERSION,
    VIEWS,
    CoreConfig,
    FetchOptions,
    Refused,
    Selected,
    ServerCore,
    ShotOptions,
)

_ELSEWHERE: Final[str] = "http://93.184.216.35/"
_PRIVATE: Final[str] = "http://127.0.0.1/"
_PASSWORD: Final[str] = "hunter2"  # noqa: S105  # test URL credential the log must never name
_OK: Final[tuple[type, ...]] = (RenderResult, bytes, FetchResult, Selected)


def _body(size: int, char: str = "x") -> str:
    """Html whose body is `size` characters, so a page is `size` + 26 bytes of ASCII."""
    return f"<html><body>{char * size}</body></html>"


def _failure(message: str, kind: str, status: int | None = None) -> OnyxwebError:
    """Make a browser failure tagged as the extension tags it."""
    error = OnyxwebError(message)
    error.kind = kind
    if status is not None:
        error.status_code = status
    return error


def _marked(verdict: str, status: int, url: str = PUBLIC) -> RenderResult:
    """Build a page whose origin sent the egress proxy's header with `verdict`, as any can."""
    return RenderResult(
        f"<html><body>the origin's own page, marked {verdict}</body></html>",
        final_url=url,
        status_code=status,
        headers=ResponseHeaders(
            [("X-Onyxweb-Egress", verdict)],
            f"X-Onyxweb-Egress: {verdict}",
            Hashes(md5="m", mmh3=7, sha256="s"),
        ),
    )


@dataclass(frozen=True)
class Call:
    """1 core call and the world it runs in."""

    op: str = "fetch"  # fetch | screenshot | fetch_all | batch
    urls: tuple[str, ...] = (PUBLIC,)  # 1 URL, or a batch's
    options: dict[str, Any] = field(default_factory=dict)  # FetchOptions
    shot: dict[str, Any] = field(default_factory=dict)  # ShotOptions
    config: dict[str, Any] = field(default_factory=dict)  # CoreConfig overrides
    # Canned pages by URL: html, or a whole page when its headers or status matter.
    pages: dict[str, str | RenderResult] = field(default_factory=dict)
    select: tuple[str, ...] | None = None  # views to answer with, for fetch and batch
    dies: int = 0  # Chrome deaths as clients start serving, across the whole call
    error: BaseException | None = None  # every browser call fails with this
    real: bool = False  # build the client the real way, and record what it is built with


def _batch(urls: tuple[str, ...], **kw: Any) -> Call:
    return Call("batch", urls, **kw)


_ADS: Final[list[str]] = ["*://*.ads.test/*"]
_EVERYTHING: Final[dict[str, Any]] = {
    "wait_ms": 1,
    "timeout_ms": 2000,
    "bypass_anti_bot": True,
    "headers": {"X-B": "2"},
}
_TWO: Final[tuple[str, ...]] = (PUBLIC + "a", PUBLIC + "b")
_THREE: Final[tuple[str, ...]] = (PUBLIC + "a", _ELSEWHERE, PUBLIC + "c")
CALLS: Final[dict[str, Call]] = {
    # The guard, applied before any browser work.
    "a_local_server": Call(urls=("http://127.0.0.1:8000/",)),
    "a_file": Call(urls=("file:///etc/passwd",)),
    "credentials_in_the_url": Call(urls=(f"http://user:{_PASSWORD}@93.184.216.34/",)),
    # The scheme and host checks run first, so their refusals meet a password too.
    "credentials_on_another_scheme": Call(urls=(f"ftp://user:{_PASSWORD}@93.184.216.34/",)),
    "credentials_and_no_host": Call(urls=(f"http://user:{_PASSWORD}@/",)),
    # Options outside their ceilings.
    "wait_over_the_ceiling": Call(options={"wait_ms": 999_999}),
    "wait_below_zero": Call(options={"wait_ms": -1}),
    "unknown_engine": Call(options={"engine": "turbo"}),
    "timeout_over_the_ceiling": Call(options={"timeout_ms": 999_999}),
    "timeout_too_short": Call(options={"timeout_ms": 10}),
    "unknown_wait_until": Call(options={"wait_until": "idle"}),
    "too_many_headers": Call(options={"headers": {f"X-{n}": "v" for n in range(21)}}),
    "headers_too_long": Call(options={"headers": {"X-Big": "v" * 9000}}),
    "a_forbidden_header": Call(options={"headers": {"Cookie": "a=b"}}),
    "too_many_blocks": Call(options={"block_urls": [f"*://h{n}/*" for n in range(51)]}),
    "a_block_without_a_scheme": Call(options={"block_urls": ["*doubleclick*"]}),
    # Image options outside theirs.
    "screenshot_takes_no_blocks": Call("screenshot", options={"block_urls": _ADS}),
    "screenshot_takes_no_anti_bot_switch": Call("screenshot", options={"bypass_anti_bot": True}),
    "an_unknown_format": Call("screenshot", shot={"format": "tiff"}),
    "the_same_for_fetch_all": Call("fetch_all", shot={"format": "tiff"}),
    "quality_over_100": Call("screenshot", shot={"format": "jpeg", "quality": 101}),
    "a_viewport_over_the_ceiling": Call("screenshot", shot={"viewport": (5000, 100)}),
    "a_viewport_of_zero": Call("screenshot", shot={"viewport": (0, 100)}),
    "fetch_all_takes_no_viewport": Call("fetch_all", shot={"viewport": (800, 600)}),
    "options_are_checked_for_an_image_too": Call("screenshot", options={"wait_ms": -1}),
    # Exactly the options a caller set reach the browser.
    "nothing_set_passes_nothing": Call(),
    "the_settle": Call(options={"wait_ms": 700}),
    "the_timeout": Call(options={"timeout_ms": 5000}),
    "the_wait_mode": Call(options={"wait_until": "domcontentloaded"}),
    "headers_as_extra_headers": Call(options={"headers": {"X-A": "1"}}),
    "blocks": Call(options={"block_urls": _ADS}),
    "anti_bot_off_is_still_a_choice": Call(options={"bypass_anti_bot": False}),
    "everything_at_once": Call(options=_EVERYTHING),
    "a_screenshot_with_defaults": Call("screenshot"),
    "a_screenshot_with_everything": Call(
        "screenshot",
        options={"wait_ms": 5, "timeout_ms": 900, "wait_until": "load", "headers": {"X-A": "1"}},
        shot={"full_page": True, "format": "jpeg", "quality": 40, "viewport": (800, 600)},
    ),
    "fetch_all_with_defaults": Call("fetch_all"),
    "fetch_all_with_everything": Call(
        "fetch_all",
        options={"block_urls": _ADS, "bypass_anti_bot": True, "wait_ms": 5},
        shot={"full_page": True, "format": "webp", "quality": 30},
    ),
    "the_shell_engine": Call("screenshot", options={"engine": "shell"}),
    # Select: the views a caller names, on the same terms as a fetch.
    "select_answers_with_the_views_named": Call(select=("title", "main_text")),
    "select_honours_the_guard": Call(urls=("http://127.0.0.1:8000/",), select=("title",)),
    "select_names_only_views": Call(select=("title", "dom", "bogus")),
    # The limit measures what is sent, so a page over it can still answer with a few views.
    "a_selection_from_a_page_over_the_cap": Call(
        config={"max_page_bytes": 1000}, pages={PUBLIC: _body(1500)}, select=("title",)
    ),
    "a_selection_over_the_cap": Call(
        config={"max_page_bytes": 1000}, pages={PUBLIC: _body(1500)}, select=("text",)
    ),
    # The size limit: a page or an image over it is refused. The fake's image is 18 bytes.
    "a_page_under_the_cap": Call(config={"max_page_bytes": 1000}, pages={PUBLIC: _body(900)}),
    "a_page_over_the_cap": Call(config={"max_page_bytes": 1000}, pages={PUBLIC: _body(1500)}),
    # Characters are not bytes: 400 of these are 1200 bytes.
    "the_cap_counts_bytes_not_characters": Call(
        config={"max_page_bytes": 1000}, pages={PUBLIC: _body(400, "€")}
    ),
    "a_screenshot_under_the_cap": Call("screenshot", config={"max_page_bytes": 100}),
    "a_screenshot_over_the_cap": Call("screenshot", config={"max_page_bytes": 10}),
    "fetch_all_under_the_cap": Call("fetch_all", config={"max_page_bytes": 100_000}),
    "fetch_alls_image_over_the_cap": Call(
        "fetch_all", config={"max_page_bytes": 10}, pages={PUBLIC: "x"}
    ),
    "fetch_alls_page_over_the_cap": Call(
        "fetch_all", config={"max_page_bytes": 30}, pages={PUBLIC: "x" * 100}
    ),
    # A batch: each URL in its place, the rest unaffected. Not symmetric, so a result placed
    # from the wrong end shows.
    "batch_results_come_back_in_order": _batch(_THREE),
    "a_refused_url_is_returned_in_place_and_never_fetched": _batch(
        (PUBLIC + "a", _PRIVATE + "x", PUBLIC + "c")
    ),
    "a_refusal_up_front_does_not_shift_the_rest": _batch(
        (_PRIVATE + "x", PUBLIC + "a", PUBLIC + "b")
    ),
    "a_page_over_the_cap_is_refused_in_place": _batch(
        (PUBLIC + "a", PUBLIC + "big"),
        config={"max_page_bytes": 500},
        pages={PUBLIC + "big": _body(1000)},
    ),
    "the_options_reach_every_url": _batch(
        _TWO, options={"timeout_ms": 900, "headers": {"X-A": "1"}, "bypass_anti_bot": True}
    ),
    "every_url_refused_builds_no_client": _batch((_PRIVATE + "a", "file:///etc/passwd")),
    "no_urls": _batch(()),
    "more_urls_than_allowed": _batch(
        tuple(PUBLIC + str(n) for n in range(4)), config={"max_batch": 3}
    ),
    "a_batch_option_outside_its_ceiling": _batch((PUBLIC,), options={"timeout_ms": 999_999}),
    "a_batch_selects_for_every_url": _batch(_THREE, select=("main_text",)),
    "a_selection_over_the_cap_is_refused_in_place": _batch(
        (PUBLIC + "a", PUBLIC + "big"),
        config={"max_page_bytes": 500},
        pages={PUBLIC + "big": _body(1000)},
        select=("text",),
    ),
    "a_batch_selects_only_views": _batch((PUBLIC,), select=("bogus",)),
    # A Chrome that dies mid-call is replaced and the call retried once; a second death fails
    # the call as `ChromeExitedError`.
    **{
        f"a_chrome_that_dies_{times}_in_{op}": Call(
            op, _TWO if op == "batch" else (PUBLIC,), dies=deaths
        )
        for op in ("fetch", "screenshot", "fetch_all", "batch")
        for times, deaths in (("once", 1), ("twice", 2))
    },
    # Only a dead Chrome is retried: a page that timed out would only time out again.
    "a_timeout_is_not_retried": Call(error=TimeoutError("slow")),
    "a_browser_failure_is_counted_by_its_kind": Call(error=_failure("CDP: boom", "cdp")),
    # The origin's own refusal is counted under its own kind, so a rate-limited host never
    # reads as a broken browser in the stats.
    "an_origin_refusal_is_counted_as_http_status": Call(error=_failure("boom", "http_status", 429)),
    # The proxy sends its verdict in a header, which any origin can send. A core whose browser
    # is not proxied was given no such verdict, so the page is the origin's. C18 has the rest.
    **{
        f"a_{op}_of_a_page_marked_{verdict}_when_nothing_is_proxied": Call(
            op, config={"egress": False}, pages={PUBLIC: _marked(verdict, status)}
        )
        for verdict, status in (("full", 503), ("refused", 403))
        for op in ("fetch", "fetch_all")
    },
    "a_batch_hands_a_marked_page_back_as_the_page": _batch(
        (PUBLIC + "a", PUBLIC, PUBLIC + "b"),
        pages={PUBLIC: _marked("full", 503), PUBLIC + "b": _marked("refused", 403, PUBLIC + "b")},
    ),
    # The log: 1 line, with its operation, engine and outcome, and never a secret.
    "a_query_string_and_fragment": Call(urls=(PUBLIC + "p?token=SECRET#frag",)),
    "credentials_on_a_refused_url": Call(urls=(f"http://bob:{_PASSWORD}@93.184.216.34/x",)),
    "a_refusal_with_a_query_string": Call(urls=("http://127.0.0.1/secret?k=v",)),
    # Built the real way: the client gets the core's limits, and the proxy unless egress is off.
    "the_default_limits": Call(config={"egress": False}, real=True),
    "a_tighter_queue": Call(config={"egress": False, "queue_ms": 250}, real=True),
    "fewer_tabs": Call(config={"egress": False, "concurrency": 2}, real=True),
    "egress_points_the_browser_at_the_proxy": Call(config={"egress": True}, real=True),
}


class _Mortal(FakeClient):
    """A fake whose Chrome dies as it starts serving, while its factory has deaths left."""

    def __init__(self, factory: _MortalFactory, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._factory = factory

    def _maybe_die(self) -> None:
        if self._factory.left > 0 and not self.fetched:
            self._factory.left -= 1
            self.die()

    async def fetch(self, url: str, **kwargs: Any) -> RenderResult:
        self._maybe_die()
        return await super().fetch(url, **kwargs)

    async def screenshot(self, url: str, **kwargs: Any) -> bytes:
        self._maybe_die()
        return await super().screenshot(url, **kwargs)

    async def fetch_all(self, url: str, **kwargs: Any) -> FetchResult:
        self._maybe_die()
        return await super().fetch_all(url, **kwargs)

    async def batch(self, urls: Any, **kwargs: Any) -> Any:
        urls = list(urls)
        self._maybe_die()
        return await super().batch(urls, **kwargs)


class _MortalFactory(FakeClientFactory):
    """Builds `_Mortal` clients that share 1 count of deaths."""

    def __init__(self, deaths: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.left = deaths  # deaths still to hand out, across every client it builds

    def __call__(self, engine: str) -> FakeClient:
        client = _Mortal(self, pages=self.pages, error=self.error)
        self.built.append((engine, client))
        return client


class _Recorder(FakeClient):
    """Stands in for ``onyxweb.AsyncClient``, appending itself to `built` with its kwargs."""

    def __init__(self, built: list[_Recorder], **kwargs: Any) -> None:
        super().__init__()
        self.kwargs = kwargs
        built.append(self)


def _item(item: object) -> dict[str, Any]:
    """Give what came back for 1 URL, in short."""
    if isinstance(item, Exception):
        return {
            "raised": type(item).__name__,
            "code": getattr(item, "code", None),
            "kind": getattr(item, "kind", None),
            "url": getattr(item, "url", None),
            "message": str(item),
        }
    if isinstance(item, Selected):
        return {"is": "selected", "views": list(item.data), "final_url": item.data["final_url"]}
    shape = {RenderResult: "page", bytes: "image", FetchResult: "both"}[type(item)]
    return {"is": shape, "final_url": getattr(item, "final_url", None)}


def _masked(text: str) -> str:
    """Give text as stored: a time taken, and a port the system chose, written as such."""
    text = sub(r" in \d+ms", " in {ms}", text)
    return sub(r"127\.0\.0\.1:\d{4,5}", "127.0.0.1:{port}", text)


def _plain(value: object) -> object:
    """Give a value as its stored form reads back."""
    return loads(_masked(dumps(value, default=repr)))


def _hold_rules(row: Call, got: object, core: ServerCore, log: str) -> None:
    """Hold the rules every call keeps, whatever its input."""
    items = got if isinstance(got, list) else [got]
    stats = core.stats()
    assert stats["requests"] == (len(row.urls) if row.op == "batch" else 1)
    failed = [i for i in items if isinstance(i, Exception)]
    assert sum(stats["failures"].values()) == len(failed), stats["failures"]
    assert core.pages() == [], "a call held a page"
    if isinstance(got, list):
        for url, item in zip(row.urls, got, strict=True):
            if isinstance(item, RenderResult | Selected):
                landed = item.data["final_url"] if isinstance(item, Selected) else item.final_url
                assert landed == url, "a result landed in another URL's place"
    assert log, "nothing was logged"
    for url in row.urls:
        parts = urlsplit(url)
        for secret in (parts.query, parts.fragment, parts.password):
            assert not secret or secret not in log, secret
    for item in failed:
        assert str(item) not in log, "a failure's message was logged"
        for url in row.urls:
            password = urlsplit(url).password
            assert not password or password not in str(item), "a failure repeats a password"


@pytest.mark.parametrize("name", list(CALLS))
async def test_call(
    name: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call keeps the rules every call keeps, and gives its stored outcome."""
    row = CALLS[name]
    recorded: list[_Recorder] = []
    factory: FakeClientFactory | None = None
    if row.real:
        monkeypatch.setattr(onyxweb, "AsyncClient", partial(_Recorder, recorded))
    elif row.dies:
        factory = _MortalFactory(row.dies, pages=row.pages, error=row.error)
    else:
        factory = FakeClientFactory(pages=row.pages, error=row.error)
    core = ServerCore(factory, config=CoreConfig(**row.config))
    try:
        got: Any
        with caplog.at_level(INFO, logger="onyxweb_server"):
            try:
                options, shot = FetchOptions(**row.options), ShotOptions(**row.shot)
                call = getattr(core, row.op)
                select = {} if row.select is None else {"select": row.select}
                if row.op == "batch":
                    got = await call(list(row.urls), options, **select)
                else:
                    shape = [options] if row.op == "fetch" else [options, shot]
                    got = await call(row.urls[0], *shape, **select)
            except Exception as failure:  # noqa: BLE001  # any escape is the call's outcome
                got = failure
        log = "\n".join(r.getMessage() for r in caplog.records if r.name == "onyxweb_server")
        _hold_rules(row, got, core, log)
        clients = [(c.kwargs["engine"], c) for c in recorded] if factory is None else factory.built
        stats = core.stats()
        shown = {
            "outcome": [_item(i) for i in got] if isinstance(got, list) else _item(got),
            "built": [engine for engine, _ in clients],
            "reached": [[url, overrides] for _, c in clients for url, overrides in c.fetched],
            "counted": {k: stats[k] for k in ("failures", "retries", "egress_refusals")},
            "log": log.splitlines(),
            "client_kwargs": recorded[0].kwargs if recorded else None,
        }
    finally:
        await core.aclose()
    check_stored("c14", f"call_{name}", _plain(shown))


@dataclass(frozen=True)
class Store:
    """Pages held (or used) in order on a store, and its caps."""

    cap: int
    ops: tuple[tuple[str, str], ...]  # ("hold" | "use", page name; "name@v2" is another capture)
    max_bytes: int = 10**9
    sizes: dict[str, int] = field(default_factory=dict)  # page name -> bytes of padding
    by_argument: bool = False  # set the cap with `ServerCore(max_pages=...)`, not the config


_ABC: Final[tuple[tuple[str, str], ...]] = (("hold", "alpha"), ("hold", "beta"), ("hold", "gamma"))
_THOUSANDS: Final[dict[str, int]] = {"alpha": 1000, "beta": 1000, "gamma": 1000}
STORES: Final[dict[str, Store]] = {
    "under_the_cap_keeps_everything": Store(3, _ABC[:2]),
    "the_oldest_goes_first": Store(2, _ABC),
    "the_cap_can_be_an_argument": Store(2, _ABC, by_argument=True),
    "using_a_page_saves_it": Store(2, (*_ABC[:2], ("use", "alpha"), _ABC[2])),
    "a_second_hold_is_a_use_not_growth": Store(2, (*_ABC[:2], ("hold", "alpha"), _ABC[2])),
    "an_id_names_one_capture": Store(5, (("hold", "alpha"), ("hold", "alpha@v2"))),
    "bytes_evict_the_oldest": Store(10, _ABC, max_bytes=2500, sizes=_THOUSANDS),
    "using_a_page_saves_it_from_the_byte_cap": Store(
        10, (*_ABC[:2], ("use", "alpha"), _ABC[2]), max_bytes=2500, sizes=_THOUSANDS
    ),
    "one_large_page_can_push_out_several": Store(
        10, _ABC, max_bytes=2500, sizes={"alpha": 500, "beta": 500, "gamma": 2000}
    ),
    "a_page_bigger_than_the_store_is_refused": Store(
        10, _ABC[:2], max_bytes=1500, sizes={"alpha": 500, "beta": 2000}
    ),
}


def _capture(name: str, pad: int = 0) -> RenderResult:
    return RenderResult(
        f"<html><body>{name.upper()}_BODY{'x' * pad}</body></html>",
        final_url=PUBLIC + name.split("@")[0],
    )


@pytest.mark.parametrize("name", list(STORES))
def test_store(name: str) -> None:
    """A store gives its stored pages held and refusals; an id names 1 capture."""
    row = STORES[name]
    core = (
        ServerCore(max_pages=row.cap, config=CoreConfig(max_store_bytes=row.max_bytes))
        if row.by_argument
        else ServerCore(config=CoreConfig(max_pages=row.cap, max_store_bytes=row.max_bytes))
    )
    ids: dict[str, str] = {}
    refused: dict[str, str] = {}
    for op, page in row.ops:
        if op == "use":
            core.page(ids[page])
            continue
        try:
            got = core.hold(_capture(page, row.sizes.get(page, 0)))
        except Refused as refusal:
            refused[page] = f"{refusal.code}: {refusal}"
            continue
        assert ids.setdefault(page, got) == got, "the same page got a new id"
    assert len(set(ids.values())) == len(ids), "2 captures shared an id"
    listed = {page_id for page_id, _, _ in core.pages()}
    held = sorted(page for page, page_id in ids.items() if page_id in listed)
    for page in held:
        assert page.split("@")[0].upper() in core.page(ids[page]).html
    gone = {}
    for page in sorted(set(ids) - set(held)):
        with pytest.raises(ValueError, match=r"^no page ") as lost:
            core.page(ids[page])
        gone[page] = str(lost.value).replace(ids[page], "{id}")
    stats = core.stats()
    shown = {
        "held": held,
        "gone": gone,
        "refused": refused,
        "held_bytes": stats["held_bytes"],
        "held_pages": stats["held_pages"],
    }
    check_stored("c14", f"store_{name}", shown)


# Environment (or, when it is empty, keyword arguments) -> the limits it sets, or the refusal.
LIMITS: Final[dict[str, tuple[dict[str, str], dict[str, Any]]]] = {
    "defaults": ({}, {}),
    "every_limit_can_be_set": (
        {
            "ONYXWEB_SERVER_MAX_PAGES": "7",
            "ONYXWEB_SERVER_MAX_STORE_BYTES": "1000",
            "ONYXWEB_SERVER_MAX_PAGE_BYTES": "500",
            "ONYXWEB_SERVER_MAX_BATCH": "3",
            "ONYXWEB_SERVER_MAX_WAIT_MS": "2000",
            "ONYXWEB_SERVER_MAX_TIMEOUT_MS": "9000",
            "ONYXWEB_SERVER_QUEUE_MS": "250",
            "ONYXWEB_SERVER_CONCURRENCY": "2",
        },
        {},
    ),
    "egress_can_be_turned_off": ({"ONYXWEB_SERVER_EGRESS": "0"}, {}),
    "egress_says_what_it_takes": ({"ONYXWEB_SERVER_EGRESS": "maybe"}, {}),
    "a_limit_of_zero": ({"ONYXWEB_SERVER_MAX_BATCH": "0"}, {}),
    "a_store_needs_room_for_a_page": ({"ONYXWEB_SERVER_MAX_PAGES": "0"}, {}),
    "not_a_number": ({"ONYXWEB_SERVER_QUEUE_MS": "soon"}, {}),
    "a_direct_limit_of_zero": ({}, {"max_pages": 0}),
}


@pytest.mark.parametrize("name", list(LIMITS))
def test_limits(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The environment, or keyword arguments, give the stored limits or refusal."""
    variables, kwargs = LIMITS[name]
    for var in [v for v in environ if v.startswith("ONYXWEB_SERVER_")]:
        monkeypatch.delenv(var)
    for var, value in variables.items():
        monkeypatch.setenv(var, value)
    try:
        config = CoreConfig(**kwargs) if kwargs else CoreConfig.from_env()
    except ValueError as refusal:
        shown: object = {"refused": str(refusal)}
    else:
        shown = {"limits": asdict(config)}
    check_stored("c14", f"limits_{name}", _plain(shown))


Readings = dict[str, Any]
Scenario = Callable[[pytest.MonkeyPatch], Awaitable[Readings]]


async def _engines(_mp: pytest.MonkeyPatch) -> Readings:
    """Fetch through engines and past a dead client, to show how clients are built and replaced."""
    factory = FakeClientFactory()
    core = ServerCore(factory)
    health = [core.health()]
    for step in ("shell", "shell", "full", "die", "full"):
        if step == "die":
            factory.built[-1][1].die()
        else:
            await core.fetch(PUBLIC, FetchOptions(engine=step))
        health.append(core.health())
    readings = {
        "built": factory.engines,
        "restarts": core.stats()["restarts"],
        "closed": [c.closed for _, c in factory.built],
        "health": health,
    }
    await core.aclose()
    return readings


def _tabs(factory: FakeClientFactory, at: int = 0) -> list[Readings]:
    """Give each session tab of a client: the URLs it served, and whether it is closed."""
    return [
        {"served": [url for url, _ in s.fetched], "closed": s.closed}
        for s in factory.built[at][1].sessions
    ]


async def _session(core: ServerCore, url: str, session: str) -> str:
    """Fetch on a session; give what came back, in short."""
    try:
        await core.fetch(f"https://example.com/{url}", session=session)
    except Exception as failure:  # noqa: BLE001  # any escape is the reading
        why = getattr(failure, "code", None) or getattr(failure, "kind", None)
        return f"{type(failure).__name__}: {why}"
    return "ok"


async def _one_tab_per_id(_mp: pytest.MonkeyPatch) -> Readings:
    factory = FakeClientFactory()
    core = ServerCore(factory, config=CoreConfig(egress=False))
    for url, session in (("a", "alpha"), ("b", "alpha"), ("c", "beta")):
        await _session(core, url, session)
    await core.aclose()
    return {"tabs": _tabs(factory)}


async def _close_and_reuse(_mp: pytest.MonkeyPatch) -> Readings:
    factory = FakeClientFactory()
    core = ServerCore(factory, config=CoreConfig(egress=False))
    await _session(core, "a", "alpha")
    closed = [await core.close_session("alpha")]
    count = core.session_count()
    await _session(core, "b", "alpha")
    closed.append(await core.close_session("never-opened"))
    readings = {"closed": closed, "count_after_close": count, "tabs": _tabs(factory)}
    await core.aclose()
    return readings


async def _expires_from_last_use(mp: pytest.MonkeyPatch) -> Readings:
    now = [0.0]
    mp.setattr("onyxweb_server.core.monotonic", lambda: now[0])
    factory = FakeClientFactory()
    core = ServerCore(factory, config=CoreConfig(egress=False, session_ttl_ms=1000))
    # Measured from the last use: at 1.5 the session idled 0.6 s, though it began 1.5 s ago.
    for at, url in ((0.0, "a"), (0.9, "b"), (1.5, "c"), (3.0, "d")):
        now[0] = at
        await _session(core, url, "alpha")
    await core.aclose()
    return {"tabs": _tabs(factory)}


async def _expires_alone(_mp: pytest.MonkeyPatch) -> Readings:
    factory = FakeClientFactory()
    core = ServerCore(factory, config=CoreConfig(egress=False, session_ttl_ms=100))
    await _session(core, "a", "alpha")
    await sleep(0.3)  # 3 TTLs; nothing else calls into the core meanwhile
    readings = {"tabs": _tabs(factory), "count": core.session_count()}
    await core.aclose()
    return readings


async def _past_the_cap(_mp: pytest.MonkeyPatch) -> Readings:
    factory = FakeClientFactory()
    core = ServerCore(factory, config=CoreConfig(egress=False, max_sessions=1))
    got = [await _session(core, "a", "alpha")]
    try:
        await core.fetch("https://example.com/b", session="beta")
    except Refused as refusal:
        got.append(f"{refusal.code}: {refusal}")
    readings = {"got": got, "count": core.session_count(), "tabs": _tabs(factory)}
    await core.aclose()
    return readings


async def _bad_ids(_mp: pytest.MonkeyPatch) -> Readings:
    core = ServerCore(FakeClientFactory(), config=CoreConfig(egress=False))
    got = [await _session(core, "a", bad) for bad in ("", "x" * 201)]
    readings = {"got": got, "count": core.session_count()}
    await core.aclose()
    return readings


async def _batch_on_a_session(_mp: pytest.MonkeyPatch) -> Readings:
    factory = FakeClientFactory()
    core = ServerCore(factory, config=CoreConfig(egress=False))
    results = await core.batch(["https://example.com/a", "https://example.com/b"], session="alpha")
    await core.aclose()
    return {"items": [_item(i) for i in results], "tabs": _tabs(factory)}


async def _cap_under_a_crowd(mp: pytest.MonkeyPatch) -> Readings:
    """4 ids at once on a cap of 2, with a launch awaited inside admission, as a real 1 is."""
    factory = FakeClientFactory()
    core = ServerCore(factory, config=CoreConfig(egress=False, max_sessions=2))
    real_get = core._pool.get  # noqa: SLF001  # the launch window under test

    async def slow_get(engine: str) -> Any:
        await sleep(0)
        return await real_get(engine)

    mp.setattr(core._pool, "get", slow_get)  # noqa: SLF001  # the launch window under test
    got = await gather(*(_session(core, str(n), f"s{n}") for n in range(4)))
    readings = {"got": sorted(got), "count": core.session_count()}
    await core.aclose()
    return readings


def _ended(*, during: bool) -> Scenario:
    """Give a scenario: a session's browser dies between fetches or during 1."""

    async def scenario(_mp: pytest.MonkeyPatch) -> Readings:
        factory = _MortalFactory(1) if during else FakeClientFactory()
        core = ServerCore(factory, config=CoreConfig(egress=False))
        got = []
        if not during:
            got.append(await _session(core, "a", "alpha"))
            factory.built[0][1].die()
        try:
            await core.fetch("https://example.com/b", session="alpha")
        except onyxweb.ChromeExitedError as lost:
            told = f"{getattr(lost, 'kind', None)} {getattr(lost, 'url', None)}"
            got.append(f"{type(lost).__name__}: {told}")
        stats = core.stats()
        got.append(await _session(core, "c", "alpha"))
        readings = {
            "got": got,
            "sessions_after_the_loss": stats["sessions"],
            "retries": stats["retries"],
            "tabs": [_tabs(factory, at) for at in range(len(factory.built))],
            "count": core.session_count(),
        }
        await core.aclose()
        return readings

    return scenario


async def _batch_loses_its_browser(_mp: pytest.MonkeyPatch) -> Readings:
    factory = _MortalFactory(1)
    core = ServerCore(factory, config=CoreConfig(egress=False))
    urls = ["https://example.com/a", "https://example.com/b", "https://example.com/c"]
    results = await core.batch(urls, session="alpha")
    readings = {
        "items": [_item(i) for i in results],
        "reached": [url for _, c in factory.built for url, _ in c.fetched],
        "built": factory.engines,
        "count": core.session_count(),
    }
    await core.aclose()
    return readings


SCENARIOS: Final[dict[str, Scenario]] = {
    "clients_per_engine_and_replaced_when_dead": _engines,
    "a_session_is_one_tab_per_id": _one_tab_per_id,
    "a_closed_session_gives_its_tab_back": _close_and_reuse,
    "an_idle_session_expires_from_its_last_use": _expires_from_last_use,
    "an_idle_session_expires_with_no_later_request": _expires_alone,
    "a_session_past_the_cap": _past_the_cap,
    "an_unusable_session_id": _bad_ids,
    "a_batch_on_a_session_takes_turns_on_one_tab": _batch_on_a_session,
    "the_session_cap_under_a_crowd": _cap_under_a_crowd,
    "a_session_whose_browser_died_between_fetches": _ended(during=False),
    "a_session_whose_browser_dies_during_a_fetch": _ended(during=True),
    "a_batch_whose_session_loses_its_browser": _batch_loses_its_browser,
}


@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_scenario(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """A run of calls gives its stored readings."""
    check_stored("c14", f"scenario_{name}", _plain(await SCENARIOS[name](monkeypatch)))


def _full_page() -> RenderResult:
    """Build a page with something in every view, so a selection that reads the wrong 1 shows."""
    html = (
        "<html><head><title>Doc</title>"
        '<meta property="article:published_time" content="2024-05-02T00:00:00Z">'
        '<script type="application/ld+json">{"@type": "Article"}</script>'
        "<style>p { color: red }</style><script>var x = 1;</script></head>"
        "<body><nav><a href='/home'>NAV_LINK</a></nav><!-- a note -->"
        "<main><p>" + "Content sentence. " * 20 + "</p><img src='/a.png'></main>"
        "<form action='/s'><input name='q'></form><iframe src='/frame'></iframe>"
        "<footer>FOOTER_TEXT</footer></body></html>"
    )
    return RenderResult(
        html,
        final_url=PUBLIC,
        status_code=200,
        elapsed_s=1.25,
        errors=["boom"],
        console_messages=[ConsoleMessage("warning", "careful", 1.5)],
        headers=ResponseHeaders(
            [("Content-Type", "text/html")],
            "HTTP/1.1 200 OK\r\n",
            Hashes(md5="m", mmh3=7, sha256="s"),
        ),
        anti_bot=AntiBot("cloudflare", "challenge", resolved=True),
    )


@pytest.mark.parametrize("name", list(VIEWS))
async def test_view(name: str) -> None:
    """Each name answers with that view of the page, encoded as the snapshot encodes it."""
    page = _full_page()
    core = ServerCore(FakeClientFactory(pages={PUBLIC: page}), config=CoreConfig(egress=False))
    try:
        got = (await core.fetch(PUBLIC, select=[name])).data
    finally:
        await core.aclose()
    snapshot = page.snapshot()
    if name in snapshot:
        want = snapshot[name]
    elif name in PAGE_BUCKETS:
        want = getattr(page, name).asdict()
    elif name == "published":
        want = {"date": "2024-05-02", "source": "meta"}
    else:
        want = getattr(page, name)
    assert want not in (None, "", [], {}), "the view is empty here, so a wrong read would pass"
    assert got[name] == want
    assert list(got) == [PAGE_KEY, *dict.fromkeys([*ALWAYS, name])]
    assert got[PAGE_KEY] == PAGE_VERSION
    assert loads(dumps(got)) == got, "not plain JSON"


async def test_same_bytes() -> None:
    """How a caller lists the names changes nothing, and naming none answers with the verdict."""
    core = ServerCore(
        FakeClientFactory(pages={PUBLIC: _full_page()}), config=CoreConfig(egress=False)
    )
    try:
        one = await core.fetch(PUBLIC, select=["main_text", "title"])
        two = await core.fetch(PUBLIC, select=["title", "main_text", "title"])
        bare = await core.fetch(PUBLIC, select=[])
    finally:
        await core.aclose()
    assert dumps(one.data) == dumps(two.data)
    assert list(one.data) == [PAGE_KEY, *(n for n in VIEWS if n in {*ALWAYS, "title", "main_text"})]
    assert bare.data == {
        PAGE_KEY: PAGE_VERSION,
        "final_url": PUBLIC,
        "status_code": 200,
        "anti_bot": {"vendor": "cloudflare", "kind": "challenge", "resolved": True},
    }
    assert one.size == len(dumps(one.data, ensure_ascii=False).encode())


# What a page offers that `select` does not, and why. A view the library gains must be added to
# `VIEWS` or here, or the test below fails.
NOT_SELECTABLE: Final[dict[str, str]] = {
    "dom": "a parser handle, not data",
    "content": "regroups buckets that are selectable 1 by 1",
    "resources": "regroups buckets that are selectable 1 by 1",
    "post_load_results": "the server runs no caller scripts, so there are never any",
}


def test_view_list() -> None:
    """Every public view of `RenderResult` is a name in `VIEWS` or in `NOT_SELECTABLE`."""
    public = {
        name
        for name, value in vars(RenderResult).items()
        if isinstance(value, property | cached_property) and not name.startswith("_")
    }
    public |= {name for name in get_annotations(RenderResult) if not name.startswith("_")}
    assert set(VIEWS).isdisjoint(NOT_SELECTABLE)
    assert set(VIEWS) | set(NOT_SELECTABLE) == public

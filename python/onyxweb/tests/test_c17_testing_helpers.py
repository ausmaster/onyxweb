"""C17 testing helpers — ``onyxweb.testing``'s fakes act as ``AsyncClient`` and its sessions do.

Code written against the real client can then be tested without Chrome. 3 general checks:

- ``SHAPES``: each method a caller uses has the real class's signature, on the fake.

- ``USES``: a use of a fake gives the stored outcome. A use is its pages, the state it is put
  in, and 1 call. The outcome is what came back or what was raised, the state after, and what
  the fake recorded.

- the factory builds 1 fake per call and remembers the engines.

A case is an input. Nothing here launches Chrome.
"""

from __future__ import annotations

from asyncio import timeout
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from inspect import iscoroutinefunction, signature
from typing import Any, Final

import pytest
from conftest import JPEG_MAGIC, PNG_MAGIC, check_stored, is_webp
from onyxweb import AsyncClient, AsyncSession, FetchConfig, FetchResult, RenderResult
from onyxweb.testing import FakeClient, FakeClientFactory, FakeSession

URL: Final[str] = "http://example.test/page"
LIMIT_S: Final[float] = 5.0  # the most an async test may take
UNKNOWN_CAPTURE: Final[Any] = "invalid"  # typed loosely, as a caller's bad value arrives
CANNED: Final[RenderResult] = RenderResult(
    "<p>CANNED_RESULT</p>", final_url="http://example.test/final"
)
# The real class and its fake, by the name the real one has.
PAIRS: Final[dict[str, tuple[type, type]]] = {
    "AsyncClient": (AsyncClient, FakeClient),
    "AsyncSession": (AsyncSession, FakeSession),
}
SHAPES: Final[list[tuple[str, str]]] = [
    *(
        ("AsyncClient", name)
        for name in (
            "fetch",
            "screenshot",
            "fetch_all",
            "batch",
            "session",
            "aclose",
            "__aenter__",
            "__aexit__",
            "alive",
        )
    ),
    *(
        ("AsyncSession", name)
        for name in sorted(vars(AsyncSession))
        if not name.startswith("_") or name in ("__aenter__", "__aexit__")
    ),
]


@pytest.mark.parametrize(("real_name", "name"), SHAPES)
def test_shapes(real_name: str, name: str) -> None:
    """Each method a caller uses has the real class's signature, on the fake."""

    def shape(fn: Any) -> list[tuple[str, Any, Any]]:
        """Give a callable's parameters as (name, kind, default), the part a caller depends on."""
        return [(p.name, p.kind, p.default) for p in signature(fn).parameters.values()]

    real_class, fake_class = PAIRS[real_name]
    real, fake = getattr(real_class, name), getattr(fake_class, name, None)
    assert fake is not None, f"{fake_class.__name__} has no {name}"
    if isinstance(real, property):  # a read-only property on both
        assert isinstance(fake, property)
        assert fake.fset is None
        return
    assert iscoroutinefunction(fake) == iscoroutinefunction(real)
    assert shape(fake) == shape(real)


async def _session_fetch(fake: FakeClient) -> object:
    """Fetch through a session opened as a context manager, as a caller writes it."""
    async with fake.session() as session:
        return await session.fetch(URL, wait_after_ms=5)


async def _closed_session_fetch(fake: FakeClient) -> object:
    session = fake.session()
    await session.aclose()
    return await session.fetch(URL)


Call = Callable[[FakeClient], Awaitable[object]]
CALLS: Final[dict[str, Call]] = {
    "fetch": lambda f: f.fetch(URL),
    "screenshot": lambda f: f.screenshot(URL),
    "fetch_all": lambda f: f.fetch_all(URL),
    "batch": lambda f: f.batch([URL]),
    "session": _session_fetch,
}
# The state a fake is put in before its call, as the steps that put it there.
STATES: Final[dict[str, tuple[str, ...]]] = {
    "untouched": (),
    "closed": ("aclose",),
    "died": ("die",),
    # Closing a client whose Chrome is gone works, as it does for the real one.
    "died_then_closed": ("die", "aclose"),
    "used_as_a_context_manager": ("with",),
    # `error` lets a test drive a caller's failure handling; clearing it lets calls succeed.
    "error_set": ("error",),
    "error_cleared": ("error", "clear"),
}


@dataclass(frozen=True)
class Use:
    """A fake with these pages, put in a state, then 1 call."""

    call: Call
    pages: dict[str, str | RenderResult] = field(default_factory=dict)
    state: tuple[str, ...] = ()


def _called(name: str, **options: Any) -> Call:
    """Give the call of 1 method on ``URL`` with these options."""
    return lambda fake: getattr(fake, name)(URL, **options)


PAGES: Final[dict[str, dict[str, str | RenderResult]]] = {
    "canned_html": {URL: "<p>CANNED_HTML</p>"},
    "another_url_canned": {"http://elsewhere.test/": "<p>NO</p>"},
    "ready_made_result": {URL: CANNED},
}


USES: Final[dict[str, Use]] = {
    # Every call in every state.
    **{
        f"{state}_{name}": Use(call, state=steps)
        for state, steps in STATES.items()
        for name, call in CALLS.items()
    },
    # Pages: a canned page, a URL with none, and a ready-made result served as it is.
    **{
        f"{pages}_{name}": Use(call, pages=served)
        for pages, served in PAGES.items()
        for name, call in CALLS.items()
        if name != "screenshot"
    },
    # An image comes back in the format asked for.
    **{
        f"{name}_{fmt}": Use(_called(name, format=fmt))
        for name in ("screenshot", "fetch_all")
        for fmt in ("jpeg", "webp")
    },
    # A batch gives 1 item per URL, in order, or refuses the whole call.
    "batch_html_in_order": Use(lambda f: f.batch([URL, URL + "2", URL + "3"])),
    "batch_png": Use(lambda f: f.batch([URL, URL + "2"], capture="png")),
    "batch_both": Use(lambda f: f.batch([URL, URL + "2"], capture="both")),
    "batch_empty": Use(lambda f: f.batch([])),
    # A dead Chrome is returned in each URL's place, so the rest of a caller's loop still runs.
    "died_batch_of_2": Use(lambda f: f.batch([URL, URL + "2"]), state=("die",)),
    "batch_unknown_capture": Use(lambda f: f.batch([URL], capture=UNKNOWN_CAPTURE)),
    # Every call is recorded with the overrides its caller set, and only those.
    "fetch_with_overrides": Use(lambda f: f.fetch(URL, wait_after_ms=700)),
    "screenshot_with_overrides": Use(lambda f: f.screenshot(URL, format="jpeg", full_page=True)),
    "fetch_all_with_overrides": Use(
        lambda f: f.fetch_all(URL, full_page=True, format="webp", quality=50, timeout_ms=900)
    ),
    # A quality of 0 is a choice, not an absent one.
    "fetch_all_quality_zero": Use(lambda f: f.fetch_all(URL, quality=0)),
    "batch_with_config": Use(
        lambda f: f.batch([URL, URL + "2"], config=FetchConfig(timeout_ms=900))
    ),
    # A keyword the real client refuses is refused, so a typo fails in the test.
    **{
        f"{name}_unknown_keyword": Use(_called(name, nonsense=1))
        for name in ("fetch", "screenshot", "fetch_all")
    },
    "session_closed": Use(_closed_session_fetch),
}


def _image(data: bytes) -> str:
    """Give the format an image's opening bytes name."""
    if data[:8] == PNG_MAGIC:
        return "png"
    if data[:3] == JPEG_MAGIC:
        return "jpeg"
    return "webp" if is_webp(data) else "unknown"


def _shown(value: object, pages: dict[str, str | RenderResult]) -> object:
    """Give what a call returned or raised, as plain data."""
    if isinstance(value, BaseException):
        return {
            "raised": type(value).__name__,
            "message": str(value),
            **{fact: getattr(value, fact) for fact in ("kind", "url") if hasattr(value, fact)},
        }
    if isinstance(value, list):
        return [_shown(item, pages) for item in value]
    if isinstance(value, bytes):
        return {"image": _image(value)}
    if isinstance(value, FetchResult):
        page = value.html
        # It forwards its page's fields rather than keeping copies.
        assert (value.final_url, value.status_code) == (page.final_url, page.status_code)
        return {"page": _shown(page, pages), "image": _image(value.png)}
    assert isinstance(value, RenderResult)
    return {
        "html": value.html,
        "final_url": value.final_url,
        "status_code": value.status_code,
        "served_as_given": any(value is page for page in pages.values()),
    }


@pytest.mark.parametrize("name", list(USES))
async def test_uses(name: str) -> None:
    """A use of a fake gives its stored outcome, state after the call, and record of calls."""
    use = USES[name]
    fake = FakeClient(use.pages)
    async with timeout(LIMIT_S):
        outcome = await _outcome(fake, use)
    shown = {
        "outcome": _shown(outcome, use.pages),
        "alive": fake.alive,
        "closed": fake.closed,
        "fetched": [[url, overrides] for url, overrides in fake.fetched],
        "sessions": [
            {"fetched": [[url, o] for url, o in s.fetched], "closed": s.closed}
            for s in fake.sessions
        ],
    }
    check_stored("c17", name, shown)


async def _outcome(fake: FakeClient, use: Use) -> object:
    """Put the fake in the input's state, then make its call; give what came back or raised."""
    for step in use.state:
        if step == "aclose":
            await fake.aclose()
        elif step == "die":
            fake.die()
        elif step == "with":
            async with fake:
                assert fake.alive
        else:
            fake.error = RuntimeError("boom") if step == "error" else None
    try:
        return await use.call(fake)
    except Exception as error:  # noqa: BLE001  # what a caller would catch is the outcome
        return error


async def test_factory() -> None:
    """The factory builds 1 fake per call, each with its pages and error, and remembers engines."""
    boom = RuntimeError("boom")
    factory = FakeClientFactory(pages={URL: "<p>FROM_FACTORY</p>"}, error=boom)
    shell, full = factory("shell"), factory("full")
    assert factory.engines == ["shell", "full"]
    assert [client for _, client in factory.built] == [shell, full]
    assert shell is not full
    assert shell.error is boom
    shell.error = None
    async with timeout(LIMIT_S):
        assert "FROM_FACTORY" in (await shell.fetch(URL)).html

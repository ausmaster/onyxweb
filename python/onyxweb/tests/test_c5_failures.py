"""C5 failures — a failure is a type, a kind and a URL, soon, and its tab still serves.

2 general checks, each over a corpus:

- ``FAILURES``: a cause fails as its stored failure, on each engine and through each call the
  input names, within its time. The next fetch on the same tab then works at once.
- ``PAGES``: a page that only looks like a failure is its stored page.

A case is an input. The stored failure holds the exception's type, its bases, ``.kind``,
``.url``, ``.status_code`` and its message.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from threading import Thread
from time import perf_counter, sleep
from typing import Final, Literal

import pytest
from conftest import NEEDS_SEAMS, ClientFor, Engine, Knobs, check_stored, seam
from onyxweb import Click, Client, FetchConfig, OnyxwebError, RenderResult
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

Call = Literal["fetch", "screenshot", "fetch_all", "batch"]

TIMEOUT_MS: Final[int] = 700  # the budget of a fetch that must time out
SLACK_S: Final[float] = 0.3  # past the timeout, for the error path
FAST_S: Final[float] = 1.0  # a cause that fails before navigating, or a healthy fetch
SLOW_S: Final[float] = 3.0  # how long the slow page takes, far past TIMEOUT_MS
STUCK_S: Final[float] = TIMEOUT_MS / 1000 + SLACK_S
ENGINES: Final[tuple[Engine, ...]] = ("shell", "full")
EVERY_CALL: Final[tuple[Call, ...]] = ("fetch", "screenshot", "fetch_all", "batch")
FACTS: Final[tuple[str, ...]] = ("kind", "url", "status_code")  # what a failure carries
NO_HOST: Final[str] = "https://this-host-does-not-exist-onyxweb.invalid/"
STATUSES: Final[tuple[int, ...]] = (404, 429, 503)  # error statuses an origin sends bodiless
_OK: Final[str] = "<html><body>ok</body></html>"
_STUCK: Final[Knobs] = {"timeout_ms": TIMEOUT_MS}
_BAD_PATTERN: Final[Knobs] = {"block_urls": ["*://*/(\\d+)"]}  # Chrome refuses regexp groups


@dataclass(frozen=True)
class Failure:
    """A fetch that must fail, and how soon.

    In ``target``, ``{base}``, ``{refused}`` and ``{secure}`` stand for this run's addresses.
    """

    target: str
    within_s: float = FAST_S
    fetch: Knobs = field(default_factory=dict)  # options of the call
    client: Knobs = field(default_factory=dict)  # ``update_config`` options, undone after
    launch: Knobs = field(default_factory=dict)  # options only a launch takes
    busy_ms: int = 0  # another thread holds the only tab this long while the fetch waits
    calls: tuple[Call, ...] = ("fetch",)
    engines: tuple[Engine, ...] = ENGINES
    late: Literal["", "request", "outcome"] = ""  # which of Chrome's records every tab takes late
    same_as: str = ""  # the input whose stored failure this one gives


FAILURES: Final[dict[str, Failure]] = {
    # Refused before the tab is touched.
    "url_with_no_scheme": Failure("not-a-url", calls=EVERY_CALL),
    "url_of_a_bare_host": Failure("example.com"),
    "url_with_no_host": Failure("http://"),
    # Chrome's network stack fails these; each cause it names has a kind of its own.
    "connection_refused": Failure("{refused}/", calls=EVERY_CALL),
    # Its error page loads before the engine takes in the record of its failure.
    "connection_refused_recorded_late": Failure(
        "{refused}/", calls=EVERY_CALL, late="outcome", same_as="connection_refused"
    ),
    "host_that_does_not_resolve": Failure(NO_HOST, within_s=5.0),
    "redirect_to_itself": Failure("{base}/loop", within_s=5.0),
    "certificate_not_trusted": Failure("{secure}/", launch={"ignore_https_errors": False}),
    # Chrome aborts a navigation answered with an error status and no body. The shell engine
    # finishes it, so there the same answer is a page: see ``PAGES``.
    **{
        f"status_{status}_with_no_body": Failure(f"{{base}}/empty/{status}", engines=("full",))
        for status in STATUSES
    },
    # Its status is taken in after its error page loads, and still names the origin's.
    "status_404_with_no_body_recorded_late": Failure(
        "{base}/empty/404", engines=("full",), late="outcome", same_as="status_404_with_no_body"
    ),
    # The record of its status is taken in before the record of its request.
    "status_404_with_no_body_its_request_late": Failure(
        "{base}/empty/404", engines=("full",), late="request", same_as="status_404_with_no_body"
    ),
    "navigation_stuck": Failure("{base}/slow", STUCK_S, _STUCK, calls=EVERY_CALL),
    # Undoing its headers would wait for the stuck response, so its tab is replaced.
    "navigation_stuck_with_headers": Failure(
        "{base}/slow", STUCK_S, {**_STUCK, "extra_headers": {"X-Stuck": "1"}}
    ),
    "post_load_script_stalls": Failure(
        "{base}/ok",
        STUCK_S,
        {**_STUCK, "post_load_scripts": ["new Promise(r => setTimeout(r, 4000))"]},
    ),
    "second_script_throws": Failure(
        "{base}/ok",
        fetch={"post_load_scripts": ["1 + 1", "throw new Error('SECOND_THREW')", "2 + 2"]},
    ),
    "first_script_throws": Failure(
        "{base}/ok", fetch={"post_load_scripts": ["throw new Error('FIRST_THREW')"]}
    ),
    "script_rejects": Failure(
        "{base}/ok",
        fetch={"post_load_scripts": ["(async () => { throw new Error('ASYNC_THREW'); })()"]},
    ),
    "action_aborts": Failure(
        "{base}/ok", fetch={"actions": [Click(selector="#nonexistent", on_error="abort")]}
    ),
    "block_url_chrome_refuses": Failure("{base}/ok", fetch=_BAD_PATTERN),
    # A client-level change has the tab made again, and Chrome refuses the pattern then.
    "tab_cannot_be_remade": Failure("{base}/ok", client=_BAD_PATTERN),
    "no_tab_free_in_time": Failure(
        "{base}/ok", 0.3 + SLACK_S, client={"queue_timeout_ms": 300}, busy_ms=1500
    ),
}


@dataclass(frozen=True)
class Page:
    """A fetch that only looks like a failure: its target, and the engines it is a page on."""

    target: str
    engines: tuple[Engine, ...] = ENGINES


PAGES: Final[dict[str, Page]] = {
    # A frame that fails is not its page failing. Real pages embed frames that fail.
    "frame_refused": Page("{base}/framed?src={refused}/"),
    "frame_host_does_not_resolve": Page(f"{{base}}/framed?src={NO_HOST}"),
    "frame_blocked_by_csp": Page("{base}/framed?src=/ok&csp=frame-src 'none'"),
    # An error status with a body is the page the origin sent.
    **{f"status_{status}_with_a_body": Page(f"{{base}}/body/{status}") for status in STATUSES},
    "shell_status_429_with_no_body": Page("{base}/empty/429", engines=("shell",)),
    # By default any certificate is accepted, as Chromium's own client does.
    "certificate_not_trusted": Page("{secure}/"),
}


def _slow(_request: Request) -> Response:
    sleep(SLOW_S)
    return Response("<html><body>late</body></html>", content_type="text/html")


def _framed(request: Request) -> Response:
    """Serve a page holding 1 frame, with the frame's address and the policy the query names."""
    page = f"<html><body><h1>MAIN</h1><iframe src='{request.args['src']}'></iframe></body></html>"
    policy = request.args.get("csp")
    headers = {"Content-Security-Policy": policy} if policy else {}
    return Response(page, content_type="text/html", headers=headers)


@pytest.fixture(scope="module")
def server() -> Iterator[HTTPServer]:
    """Serve every page this file fetches, on threads, so a stuck page holds up no other."""
    with HTTPServer(threaded=True) as s:
        s.expect_request("/ok").respond_with_data(_OK, content_type="text/html")
        s.expect_request("/slow").respond_with_handler(_slow)
        s.expect_request("/loop").respond_with_response(
            Response(status=302, headers={"Location": "/loop"})
        )
        s.expect_request("/framed").respond_with_handler(_framed)
        for status in STATUSES:
            s.expect_request(f"/empty/{status}").respond_with_data(
                "", status=status, content_type="text/html"
            )
            s.expect_request(f"/body/{status}").respond_with_data(
                "<p>a body</p>", status=status, content_type="text/html"
            )
        yield s


@pytest.fixture
def places(server: HTTPServer, secure_server: HTTPServer, refused_url: str) -> dict[str, str]:
    """Give this run's addresses by the names a target and a stored output use for them."""
    secure_server.clear()
    secure_server.expect_request("/").respond_with_data("<p>secret</p>", content_type="text/html")
    return {
        "base": server.url_for("").rstrip("/"),
        "secure": secure_server.url_for("").rstrip("/"),
        "refused": refused_url.rstrip("/"),
    }


def _named(text: str, places: dict[str, str]) -> str:
    """Give a text with each of this run's addresses replaced by its name."""
    for name, address in places.items():
        text = text.replace(address, f"{{{name}}}")
    return text


def _made(client: Client, call: Call, url: str, knobs: Knobs, ok: str) -> object:
    """Make 1 call. A batch holds the URL between 2 that load, and gives its item or raises it."""
    if call != "batch":
        return getattr(client, call)(url, **knobs)
    try:
        first, item, last = client.batch([ok, url, ok], config=FetchConfig(**knobs))
    except (OnyxwebError, TimeoutError) as raised:  # a batch returns a failure, never raises it
        raise AssertionError(f"the batch raised its item's failure: {raised!r}") from raised
    assert (type(first), type(last)) == (RenderResult, RenderResult)
    if isinstance(item, BaseException):
        raise item
    return item


@pytest.mark.parametrize(
    ("name", "engine", "call"),
    [
        pytest.param(name, engine, call, marks=[NEEDS_SEAMS] if failure.late else [])
        for name, failure in FAILURES.items()
        for engine in failure.engines
        for call in failure.calls
    ],
)
def test_failure(  # noqa: PLR0913, PLR0917  # pytest fixtures and parameters
    server: HTTPServer,
    places: dict[str, str],
    client_for: ClientFor,
    name: str,
    engine: Engine,
    call: Call,
) -> None:
    """A cause fails as its stored failure by every call, in time, and its tab then serves.

    The failure is the same on each engine and by each call. A batch returns it in the URL's
    place, and every other call raises it. The client has 1 tab, so the fetch after it lands
    on the tab the failure used.
    """
    failure = FAILURES[name]
    client, ok = client_for(engine, failure.launch), server.url_for("/ok")
    url = failure.target.format(**places)
    before = client.config.snapshot()
    client.update_config(**failure.client)
    holder: Thread | None = None
    if failure.busy_ms:
        seen = len(server.log)
        wait = f"new Promise(r => setTimeout(r, {failure.busy_ms}))"
        holder = Thread(target=client.fetch, args=(ok,), kwargs={"post_load_scripts": [wait]})
        holder.start()
        while len(server.log) == seen:  # its request has arrived, so it holds the tab
            sleep(0.01)
    began = perf_counter()
    try:
        if failure.late:
            seam("_late_records")(record=failure.late)
        with pytest.raises((OnyxwebError, TimeoutError)) as caught:
            _made(client, call, url, failure.fetch, ok)
        took = perf_counter() - began
    finally:
        if failure.late:
            seam("_late_records")(record="")
        if holder is not None:
            holder.join()
        client.update_config(config=before)  # changes nothing when the input changed nothing
    error = caught.value
    # A batch also loads 2 pages on the same tab.
    allowed = failure.within_s + (2 * FAST_S if call == "batch" else 0.0)
    assert took < allowed, f"{call} failed after {took:.2f} s"
    began = perf_counter()
    assert "ok" in client.fetch(ok)
    assert perf_counter() - began < FAST_S, f"{call} left the tab unable to serve"
    shown = {
        "type": type(error).__name__,
        "is": [
            base.__name__
            for base in (OnyxwebError, RuntimeError, TimeoutError)
            if isinstance(error, base)
        ],
        "message": str(error),
        **{fact: getattr(error, fact, None) for fact in FACTS},
    }
    named = {
        fact: _named(value, places) if isinstance(value, str) else value
        for fact, value in shown.items()
    }
    check_stored("c5", f"failure_{failure.same_as or name}", named)


@pytest.mark.parametrize(
    ("name", "engine"), [(name, engine) for name, page in PAGES.items() for engine in page.engines]
)
def test_page(places: dict[str, str], client_for: ClientFor, name: str, engine: Engine) -> None:
    """A page that only looks like a failure is its stored page, on each engine."""
    got = client_for(engine, {}).fetch(PAGES[name].target.format(**places))
    shown = {
        "status_code": got.status_code,
        "final_url": _named(got.final_url, places),
        "text": got.text,
    }
    check_stored("c5", f"page_{name}", shown)

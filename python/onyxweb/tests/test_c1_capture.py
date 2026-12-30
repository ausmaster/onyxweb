"""C1 capture — a page plus capture knobs → HTML, console, script results and
screenshot reflect the page at the configured wait point.

An input in ``CORPUS`` is a sequence of fetches on 1 tab, with the pages its origin serves.
3 checks read every input:

- what each fetch shows equals the stored capture (``golden/c1``);

- the console keeps its own rules, whatever the page logged;

- each fetch takes the time its knobs say, and no longer than its input allows.

A case is an input. After a change in output, run with ``UPDATE_GOLDEN=1`` and review the diff
of ``golden/c1``; that diff is the change a caller sees. Sync only: C6 pins shape parity.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from hashlib import sha256
from os import environ
from time import perf_counter, sleep
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import pytest
from conftest import (
    JPEG_MAGIC,
    NEEDS_SEAMS,
    PNG_MAGIC,
    ClientFor,
    DataUrl,
    Engine,
    Knobs,
    check_stored,
    clip,
    is_webp,
    seam,
)
from onyxweb import Click, Fill, Hover, RenderResult, Wait
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

if TYPE_CHECKING:
    from collections.abc import Callable

LIST_CLIP: Final[int] = 20  # a longer list is stored as its count, its head and its hash
SLACK_S: Final[float] = 0.1  # how much sooner than its waits a fetch may be seen to return
KEPT: Final[dict[str, set[str]]] = {  # console level -> the message types it may keep
    "error": {"error"},
    "warn": {"warning", "error"},
    "all": {"log", "info", "warning", "error", "debug", "trace"},
}


@dataclass(frozen=True)
class Served:
    """What the origin answers at 1 path."""

    body: str | bytes
    type: str = "text/html"
    delay: float = 0.0  # seconds the origin waits before it answers
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Step:
    """1 fetch: the path, its knobs, and the seconds it may take."""

    path: str = "/"  # with any query or fragment
    knobs: Knobs = field(default_factory=dict)
    least: float = 0.0  # seconds; raised to the knobs' own waits
    most: float = 30.0  # seconds


@dataclass(frozen=True)
class Capture:
    """Pages, the fetches made of them on 1 tab, and the client that makes them."""

    pages: dict[str, str | Served]
    steps: tuple[Step, ...] = (Step(),)
    client: Knobs = field(default_factory=dict)  # client knobs beside `concurrency=1`
    engines: tuple[Engine, ...] = ("shell",)
    held_console: bool = False  # each fetch's first console line reaches its listener late


def one(html: str, *, client: Knobs | None = None, **knobs: Any) -> Capture:
    """Give the input that fetches 1 page once with the given knobs."""
    return Capture({"/": f"<html><body>{html}</body></html>"}, (Step("/", knobs),), client or {})


_BLANK: Final[str] = "<html><body>x</body></html>"
_ACTIONS: Final[str] = (
    "<button id='trusted' onclick=\"document.body.dataset.trusted = event.isTrusted\">t</button>"
    "<button id='mutate' onclick=\"document.body.dataset.mutated = 'yes'\">m</button>"
    "<input id='i' value='preexisting' />"
    "<button id='submit' onclick=\"document.body.dataset.value = "
    "document.getElementById('i').value\">s</button>"
    "<div id='hover' style='width:50px;height:50px' "
    'onmouseover="document.body.dataset.hovered = event.isTrusted">h</div>'
    "<script>"
    "document.getElementById('i').addEventListener('input', e => "
    "document.body.dataset.inputEvent = e.target.value);"
    "document.getElementById('i').addEventListener('change', e => "
    "document.body.dataset.changeEvent = e.target.value);"
    "</script>"
)
_DEFERRED: Final[str] = (
    "setTimeout(() => {document.getElementById('t').textContent = 'ASYNC_DONE';}, 300);"
)
_CONSOLE: Final[str] = (
    "<html><script>"
    "console.log('m_log'); console.info('m_info'); console.warn('m_warn');"
    "console.error('m_error'); console.debug('m_debug'); console.trace('m_trace');"
    "throw new Error('m_uncaught');"
    "</script></html>"
)
_SHADOW: Final[str] = (
    "<div id='host'></div><script>document.getElementById('host').attachShadow({{mode:'{mode}'}})"
    ".innerHTML='<span>'+'{mode}'+'MARKER'+'</span>';</script>"
)
_FRAMED: Final[dict[str, str | Served]] = {
    "/": "<html><body><h1>PARENT_HEADING</h1><iframe src='inner.html'></iframe></body></html>",
    "/inner.html": "<html><body><p>IFRAME_INNER</p></body></html>",
}
_SLOW_FRAME: Final[dict[str, str | Served]] = {
    "/": "<html><body>main<iframe src='/slow'></iframe></body></html>",
    "/slow": Served("<html><body>slow-done</body></html>", delay=1.5),
    "/warm": _BLANK,
}
_GO: Final[str] = "<button id='go' onclick='window.location.href=\"/elsewhere\"'>x</button>"
_LEFT: Final[str] = "<html><body>ELSEWHERE</body></html>"
_HOOKED: Final[str] = (
    "<html><body><div id='out'></div><script>document.getElementById('out').textContent = "
    "(window.__hooked === true ? 'hooked' : 'not_hooked');</script></body></html>"
)
_FIRE: Final[str] = (
    "const i = new Image(); i.src = '/asset.png'; document.body.appendChild(i);"
    "const s = document.createElement('script'); s.src = '/asset.js';"
    "document.body.appendChild(s);"
    "const d = document.createElement('div'); d.style.background = \"url('/bg.png')\";"
    "d.textContent = 'x'; document.body.appendChild(d);"
    "fetch('/api/data', {mode: 'no-cors'}).catch(() => {});"
    "setTimeout(() => { location.href = '/elsewhere'; }, 50);"
)
_INJECT: Final[str] = (
    "javascript:document.body.appendChild(Object.assign("
    "document.createElement('div'), {{id:'inj{n}', textContent:'XSS_INJ_{n}'}}))"
)
# Script -> what it gives is in the stored capture. Later scripts read what earlier ones set.
# A bare special number, `undefined` and a function have no value CDP serializes.
_JS_VALUES: Final[tuple[str, ...]] = (
    "42",
    "'hi'",
    "null",
    "true",
    "false",
    "3.14",
    "({a: 1, b: [2, 3], c: 'x'})",
    "void 0",
    "undefined",
    "(function() {})",
    "document.body",
    "JSON.stringify(document.body) === '{}' ? null : document.body",
    "(async () => { await new Promise(r => setTimeout(r, 20)); return 'done'; })()",
    "window.__c = 0",
    "window.__c += 1",
    "window.__c += 10",
    "window.__c",
    "document.getElementById('a').textContent",
    "Array.from(document.querySelectorAll('[data-x]')).map(e => e.dataset.x)",
    "NaN",
    "Infinity",
    "-Infinity",
    "-0",
    "[NaN, Infinity, -0]",
    "new Date(0)",
    "new Date(0).toISOString()",
)

CORPUS: Final[dict[str, Capture]] = {
    # Actions: each leaves its mark on the page, in order, as a user's input does.
    "click_is_trusted": one(
        _ACTIONS, actions=[Click(type="click", selector="#trusted")], wait_after_ms=150
    ),
    "fill_fires_events": one(
        _ACTIONS, actions=[Fill(type="fill", selector="#i", value="hi")], wait_after_ms=150
    ),
    "fill_replaces_then_click": one(
        _ACTIONS,
        actions=[
            Fill(type="fill", selector="#i", value="REPLACEMENT"),
            Click(type="click", selector="#submit"),
        ],
        wait_after_ms=150,
    ),
    "hover_is_trusted": one(
        _ACTIONS, actions=[Hover(type="hover", selector="#hover")], wait_after_ms=150
    ),
    "failed_action_is_recorded": one(
        _ACTIONS,
        actions=[
            Click(type="click", selector="#nonexistent"),
            Click(type="click", selector="#mutate"),
        ],
        wait_after_ms=150,
    ),
    "ignored_action_is_not_recorded": one(
        _ACTIONS,
        actions=[
            Click(type="click", selector="#missing", on_error="ignore"),
            Click(type="click", selector="#mutate"),
        ],
        wait_after_ms=150,
    ),
    "action_waits_before_the_next": one(
        _ACTIONS,
        actions=[
            Click(type="click", selector="#mutate", wait_after_ms=200),
            Click(type="click", selector="#trusted"),
        ],
        wait_after_ms=150,
    ),
    "wait_action": one("x", actions=[Wait(type="wait", duration_ms=500)]),
    # Post-load scripts: they run in order, after the page's own, and are awaited.
    "script_reads_built_dom": one(
        "<script>const d = document.createElement('div'); d.id = 'late'; d.textContent = 'BUILT';"
        "document.body.appendChild(d);</script>",
        post_load_scripts=["document.getElementById('late').textContent"],
    ),
    "scripts_run_in_order": one(
        "x",
        post_load_scripts=[
            "window.__o = []",
            "window.__o.push(1)",
            "window.__o.push(2); window.__o",
        ],
    ),
    "script_mutation_is_captured": one(
        "<div id='t'>ORIGINAL</div>",
        post_load_scripts=["document.getElementById('t').textContent = 'MUTATED'"],
    ),
    "script_clicks_fire_handlers": one(
        "<button onclick=\"console.error('CLICKED_b1')\">b1</button>"
        "<a href=\"javascript:console.error('JS_URL_a1')\">a1</a>",
        post_load_scripts=[
            (
                "[...document.querySelectorAll('[onclick]'),"
                " ...document.querySelectorAll('[href^=\"javascript:\"]')]"
                ".forEach(el => el.click())"
            )
        ],
        block_navigation=True,
        wait_after_post_load_ms=200,
    ),
    "script_submits_a_form": one(
        "<form onsubmit=\"console.error('SUBMITTED_' + this.q.value); return false\">"
        "<input name='q' /><button type='submit'>Go</button></form>",
        post_load_scripts=[
            (
                "document.querySelector('input[name=q]').value = 'PAYLOAD';"
                "document.querySelector('button[type=submit]').click();"
            )
        ],
    ),
    "script_promise_is_awaited": Capture(
        {"/": "<html><body><div id='t'>before</div></body></html>"},
        (
            Step(
                knobs={
                    "post_load_scripts": [
                        (
                            "(async () => {await new Promise(r => setTimeout(r, 400));"
                            "document.getElementById('t').setAttribute('data-mark', 'AWAITED');})()"
                        )
                    ]
                },
                least=0.4,
            ),
        ),
    ),
    "script_catches_its_error": one(
        "<div id='after'></div>",
        post_load_scripts=[
            (
                "try { throw new Error('BOOM'); }"
                " catch (e) { console.error('caught: ' + e.message); }"
                "document.getElementById('after').setAttribute('data-ran', 'yes');"
            )
        ],
    ),
    "script_values": one(
        "<span id='a'>hello</span><span data-x='1'>foo</span><span data-x='2'>bar</span>",
        post_load_scripts=list(_JS_VALUES),
    ),
    # The settle after post-load scripts: it decides whether a deferred change is captured.
    "settle_covers_a_deferred_change": one(
        "<div id='t'>initial</div>", post_load_scripts=[_DEFERRED], wait_after_post_load_ms=500
    ),
    "no_settle_misses_it": Capture(
        {"/": "<html><body><div id='t'>initial</div></body></html>", "/warm": _BLANK},
        (Step("/warm"), Step(knobs={"post_load_scripts": [_DEFERRED]}, most=0.5)),
    ),
    # Console: the level decides what is kept; an uncaught error is an error message.
    "console_error_level": Capture({"/": _CONSOLE}),
    # A line logged once the page has loaded reaches its listener late, and is still this fetch's.
    "console_taken_in_late": Capture(
        {"/": _BLANK},
        (Step("/", {"post_load_scripts": ["console.error('m_late')"]}),),
        held_console=True,
    ),
    "console_warn_level": Capture({"/": _CONSOLE}, client={"capture_console_level": "warn"}),
    # Fetched 10 times on each engine: the uncaught error is thrown last, and is listed last.
    "console_all_level": Capture(
        {"/": _CONSOLE}, (Step(),) * 10, {"capture_console_level": "all"}, ("shell", "full")
    ),
    # 1,000 messages of 2 kinds at once: enough for a console call and an error to tie.
    "console_interleaved": Capture(
        {
            "/": "<html><script>for (let i = 0; i < 500; i++) {"
            " console.error('e' + i); setTimeout(() => { throw new Error('t' + i); }, 0); }"
            "</script></html>"
        },
        (Step(knobs={"wait_after_ms": 300}),),
        engines=("shell", "full"),
    ),
    # Dialogs are dismissed, so the page's script runs on.
    "alert": one("<script>alert('x')</script><div id='ok'>OK</div>", timeout_ms=5000),
    "dialogs_in_order": one(
        "<script>alert('first'); const c = confirm('second?'); const p = prompt('third?', 'd');"
        "document.body.dataset.results = 'confirm=' + c + ';prompt=' + (p === null ? 'null' : p);"
        "</script>",
        timeout_ms=5000,
    ),
    "alert_from_a_script": one(
        "<button id='b' onclick=\"alert('x'); this.dataset.after = 'dismissed'\">x</button>",
        post_load_scripts=["document.getElementById('b').click()"],
        timeout_ms=5000,
    ),
    # The wait point: `domcontentloaded` returns before a slow subframe, `load` waits for it.
    "dcl_returns_before_a_slow_frame": Capture(
        _SLOW_FRAME, (Step("/warm"), Step(knobs={"wait_until": "domcontentloaded"}, most=0.8))
    ),
    "load_waits_for_a_slow_frame": Capture(
        _SLOW_FRAME, (Step(knobs={"wait_until": "load"}, least=1.2),)
    ),
    # A fetch that returned before `load` leaves nothing for the next fetch on its tab.
    "next_page_is_whole_after_dcl": Capture(
        {
            "/": "<html><body>page1<img src='/slow.png'></body></html>",
            "/slow.png": Served(b"\x89PNG", "image/png", delay=0.8),
            "/big": "<html><body>" + "x" * 700_000 + "</body></html>",
        },
        (
            Step(knobs={"wait_until": "domcontentloaded"}),
            Step("/big", {"wait_until": "domcontentloaded"}),
        ),
    ),
    "next_page_is_prompt_after_an_unfinished_one": Capture(
        {
            "/": "<html><body>a<img src='/never.png'></body></html>",
            "/never.png": Served(b"\x89PNG", "image/png", delay=6.0),
            "/after": "<html><body>after</body></html>",
        },
        (
            Step(knobs={"wait_until": "domcontentloaded"}),
            Step("/after", {"wait_until": "domcontentloaded", "timeout_ms": 2000}, most=1.0),
        ),
    ),
    "next_page_wins_over_a_busy_one": Capture(
        {
            "/": "<html><body>SPA_MARKER<script>setInterval(function(){"
            "history.pushState({}, '', '#' + Date.now());}, 100);</script></body></html>",
            "/next": Served("<html><body>NEXT_MARKER</body></html>", delay=1.2),
        },
        (Step(), Step("/next")),
    ),
    "referer_reaches_the_origin": one(
        "ok", wait_until="domcontentloaded", extra_headers={"Referer": "http://ref.example/x"}
    ),
    # A URL that differs only by fragment loads fresh, unless the caller asks to continue.
    "fragments_load_fresh": Capture(
        {"/": _BLANK}, (Step(most=3.0), Step("/#abc", most=3.0), Step("/#xyz", most=3.0))
    ),
    "fragment_after_a_query": Capture({"/": _BLANK}, (Step("/?q=1"), Step("/?q=1#abc"))),
    "fragment_at_dcl": Capture(
        {"/": _BLANK},
        (
            Step(knobs={"wait_until": "domcontentloaded"}),
            Step("/#abc", {"wait_until": "domcontentloaded"}),
        ),
    ),
    "fragment_runs_init_scripts": Capture(
        {"/": _HOOKED}, (Step(), Step("/#x", {"scripts": ["window.__hooked = true;"]}))
    ),
    "fragment_continues_the_document": Capture(
        {
            "/": Served(
                "<html><body><h1 id='h'>same-doc</h1></body></html>", headers=(("X-Bw", "sd"),)
            )
        },
        (
            Step(
                knobs={
                    "hash_navigation": "continue",
                    "post_load_scripts": [
                        "document.getElementById('h').textContent = 'KEPT_STATE'"
                    ],
                }
            ),
            Step("/#abc", {"hash_navigation": "continue"}),
            Step("/#def", {"hash_navigation": "reload"}),
        ),
    ),
    # Shadow roots and frames are left out of the HTML unless the client includes them.
    "open_shadow_left_out": one(_SHADOW.format(mode="open")),
    "open_shadow_included": one(_SHADOW.format(mode="open"), client={"include_shadow_dom": True}),
    "closed_shadow_left_out": one(_SHADOW.format(mode="closed")),
    "closed_shadow_included": one(
        _SHADOW.format(mode="closed"), client={"include_shadow_dom": True}
    ),
    "shadow_include_keeps_the_doctype": Capture(
        {"/": "<!DOCTYPE html><html><body><h1>LIGHT_HEADING</h1></body></html>"},
        client={"include_shadow_dom": True},
    ),
    "frame_left_out": Capture(_FRAMED, (Step(knobs={"wait_after_ms": 500}),)),
    "frame_included": Capture(
        _FRAMED, (Step(knobs={"wait_after_ms": 500}),), {"include_iframes": True}
    ),
    "frame_and_shadow_included": Capture(
        _FRAMED,
        (Step(knobs={"wait_after_ms": 500}),),
        {"include_iframes": True, "include_shadow_dom": True},
    ),
    # A frame the page may not read is skipped: the capture does not fail or hold its content.
    "foreign_frame_is_skipped": Capture(
        {
            "/": "<html><body><h1>PARENT</h1><iframe src='https://example.com/'></iframe></body></html>"
        },
        (Step(knobs={"wait_after_ms": 1500}),),
        {"include_iframes": True},
    ),
    # `block_navigation` stops the page leaving, and nothing else.
    "blocking_allows_the_first_load": one("initial-loaded", block_navigation=True),
    "click_leaves_the_page": Capture(
        {"/": f"<html><body>{_GO}</body></html>", "/elsewhere": _LEFT},
        (Step(knobs={"actions": [Click(type="click", selector="#go", wait_after_ms=500)]}),),
    ),
    "blocking_stops_a_click_leaving": Capture(
        {"/": f"<html><body>{_GO}<div>ORIGINAL_PAGE</div></body></html>", "/elsewhere": _LEFT},
        (
            Step(
                knobs={
                    "actions": [Click(type="click", selector="#go", wait_after_ms=500)],
                    "block_navigation": True,
                }
            ),
        ),
    ),
    "blocking_allows_subresources": Capture(
        {
            "/": "<html><body>ready</body></html>",
            "/elsewhere": Served("<p>left</p>"),
            "/asset.png": Served(b"\x89PNG", "image/png"),
            "/asset.js": Served("/* js */", "text/javascript"),
            "/bg.png": Served(b"\x89PNG", "image/png"),
            "/api/data": Served('{"ok": true}', "application/json"),
        },
        (
            Step(
                knobs={
                    "block_navigation": True,
                    "post_load_scripts": [_FIRE],
                    "wait_after_post_load_ms": 400,
                }
            ),
        ),
    ),
    # Knobs together: an init script hooks the page, post-load scripts drive it, console reports.
    "init_hook_sees_a_reflected_alert": one(
        '<h1>q=<script>alert("XSS-A")</script></h1>',
        scripts=[
            (
                "(() => { window.alert = function(...args) {"
                "try { console.error('FINDING:alert:' + JSON.stringify(args)); }"
                "catch (e) { console.error('FINDING:alert:<unstringifiable>'); } }; })();"
            )
        ],
    ),
    "init_hook_sees_a_submitted_eval": one(
        "<form id='f' onsubmit='window.eval(this.q.value); return false'>"
        "<input name='q' /><button type='submit'>Go</button></form>",
        scripts=[
            (
                "(() => { const orig = window.eval; window.eval = function(code) {"
                "console.error('FINDING:eval:' + code); return orig.call(this, code); }; })();"
            )
        ],
        post_load_scripts=[
            (
                "document.querySelector('input[name=q]').value = \"console.error('PAYLOAD_RAN')\";"
                "document.querySelector('button[type=submit]').click();"
            )
        ],
    ),
    "click_loop_with_a_blocked_leave": Capture(
        {
            "/": "<html><body>"
            f'<a id="a1" href="{_INJECT.format(n=1)}">a1</a>'
            "<a id='a2' href=\"javascript:window.location.href='/elsewhere'\">a2</a>"
            f'<a id="a3" href="{_INJECT.format(n=3)}">a3</a></body></html>',
            "/elsewhere": "<html><body>SHOULD_NOT_REACH</body></html>",
        },
        (
            Step(
                knobs={
                    "post_load_scripts": [
                        (
                            "document.querySelectorAll('[href^=\"javascript:\"]').forEach(el => {"
                            "try { el.click(); } catch (e) { console.error('failed:' + e); } });"
                        ),
                        (
                            "document.querySelectorAll('[id^=\"inj\"]').forEach(el => "
                            "console.error('FINDING:dom-injection:' + el.id + ':'"
                            " + el.textContent));"
                        ),
                    ],
                    "block_navigation": True,
                }
            ),
        ),
    ),
}


@dataclass(frozen=True)
class Fetched:
    """1 step as it ran: its result, what it shows, and its seconds."""

    step: Step
    result: RenderResult
    shown: dict[str, Any]
    seconds: float


@dataclass(frozen=True)
class Ran:
    """1 input as it ran on 1 engine."""

    name: str
    engine: Engine
    capture: Capture
    fetched: tuple[Fetched, ...]


def _serve(server: HTTPServer, pages: dict[str, str | Served]) -> None:
    """Make the origin answer each path with its page, after the page's delay."""

    def answer(served: Served) -> Callable[[Request], Response]:
        def handler(_request: Request) -> Response:
            sleep(served.delay)
            return Response(served.body, content_type=served.type, headers=dict(served.headers))

        return handler

    for path, page in pages.items():
        served = page if isinstance(page, Served) else Served(page)
        server.expect_request(path).respond_with_handler(answer(served))


def _short(items: list[Any]) -> list[Any] | dict[str, object]:
    """Give a list, or for a long one its count, its head and the hash of its sorted items."""
    if len(items) <= LIST_CLIP:
        return items
    digest = sha256(json.dumps(sorted(map(json.dumps, items))).encode()).hexdigest()[:16]
    return {"count": len(items), "head": items[:3], "sha256 of the sorted items": digest}


def _requests(server: HTTPServer, pages: dict[str, str | Served]) -> list[list[str | None]]:
    """Give each request the origin has answered: its path, query and referer, sorted.

    A path that answers after a delay is left out, since its answer may come after the fetch.
    """
    late = {path for path, page in pages.items() if isinstance(page, Served) and page.delay}
    seen = [
        [request.full_path.rstrip("?"), request.headers.get("Referer")]
        for request, _ in server.log
        if request.path not in late and request.path in pages
    ]
    return sorted(seen, key=json.dumps)


def _shown(r: RenderResult, requests: list[list[str | None]], base: str) -> dict[str, Any]:
    """Give what a fetch shows as plain data, with the origin's address replaced by ``{base}``."""
    shown = {
        "final_url": r.final_url,
        "status_code": r.status_code,
        "html": r.html,
        "post_load_results": r.post_load_results,
        "console": [[m.type, m.text] for m in r.console_messages],
        "errors": list(r.errors),
        "protocol": r.metadata.protocol,
        "headers": {
            key.lower(): r.headers.get(key) for key in r.headers if key[:2] in ("x-", "X-")
        },
        "requests": requests,
    }
    plain: dict[str, Any] = json.loads(json.dumps(shown).replace(base, "{base}"))
    plain["console"], plain["errors"] = _short(plain["console"]), _short(plain["errors"])
    return cast("dict[str, Any]", clip(plain))


@pytest.fixture(
    scope="module",
    # The checks of 1 input run on 1 worker, so the input is fetched once.
    params=[
        pytest.param(
            (name, engine),
            id=name if engine == "shell" else f"{name}-{engine}",
            marks=[
                pytest.mark.xdist_group(f"{name}-{engine}"),
                *([NEEDS_SEAMS] if capture.held_console else []),
            ],
        )
        for name, capture in CORPUS.items()
        for engine in capture.engines
    ],
)
def ran(request: pytest.FixtureRequest, make_httpserver: HTTPServer, client_for: ClientFor) -> Ran:
    """Run 1 input on 1 engine, once for every check that reads it."""
    name, engine = request.param
    capture = CORPUS[name]
    make_httpserver.clear()
    _serve(make_httpserver, capture.pages)
    base = make_httpserver.url_for("/").rstrip("/")
    client = client_for(engine, capture.client)
    fetched = []
    for step in capture.steps:
        if capture.held_console:
            seam("_hold_next_console")()
        began = perf_counter()
        result = client.fetch(base + step.path, **step.knobs)
        seconds = perf_counter() - began
        shown = _shown(result, _requests(make_httpserver, capture.pages), base)
        fetched.append(Fetched(step, result, shown, seconds))
    return Ran(name, engine, capture, tuple(fetched))


def test_stored_capture(ran: Ran) -> None:
    """What every fetch of an input shows is what its stored file holds, on each engine."""
    if environ.get("UPDATE_GOLDEN") and ran.engine != "shell":
        pytest.skip("a stored capture is written from the shell's run")
    check_stored("c1", ran.name, [fetched.shown for fetched in ran.fetched])


def test_console(ran: Ran) -> None:
    """Messages are in the order of their times, of kept types only, and errors lists the errors."""
    kept = KEPT[ran.capture.client.get("capture_console_level", "error")]
    for fetched in ran.fetched:
        messages = fetched.result.console_messages
        stamps = [m.timestamp for m in messages]
        assert stamps == sorted(stamps)
        assert {m.type for m in messages} <= kept
        assert fetched.result.errors == [m.text for m in messages if m.type == "error"]


def _waits(knobs: Knobs) -> float:
    """Give the seconds a fetch's own knobs make it wait."""
    waits = knobs.get("wait_after_ms", 0)
    if knobs.get("post_load_scripts"):
        waits += knobs.get("wait_after_post_load_ms", 0)
    for action in knobs.get("actions", ()):
        waits += getattr(action, "duration_ms", 0) + getattr(action, "wait_after_ms", 0)
    return float(waits) / 1000


def test_wait_point(ran: Ran) -> None:
    """A fetch returns no sooner than its waits and no later than its input allows."""
    for fetched in ran.fetched:
        step = fetched.step
        least = max(step.least, _waits(step.knobs)) - SLACK_S
        assert least <= fetched.seconds <= step.most, (step.path, fetched.seconds)


def _replacing(server: HTTPServer) -> str:
    """Serve a page whose own script replaces it after ``?d=<ms>``, as a redirect page does."""

    def handler(request: Request) -> Response:
        if request.path == "/landed":
            return Response(
                "<html><head><title>landed</title></head><body>LANDED</body></html>",
                content_type="text/html",
            )
        delay = int(request.args.get("d", "0"))
        return Response(
            "<html><head><title>leaving</title></head><body>LEAVING<script>"
            f"setTimeout(() => location.replace('/landed'), {delay});</script></body></html>",
            content_type="text/html",
        )

    server.expect_request("/leaving").respond_with_handler(handler)
    server.expect_request("/landed").respond_with_handler(handler)
    return server.url_for("/leaving")


@pytest.mark.parametrize("engine", ["shell", "full"])
def test_replaced_page(httpserver: HTTPServer, client_for: ClientFor, engine: Engine) -> None:
    """A page that replaces itself as it is read gives 1 whole page, never an error.

    Whichever document the capture lands on, its URL, status, title and HTML describe that
    document. The outcome depends on timing, so this is a sweep around the capture point and
    not a stored capture.
    """
    leaving = _replacing(httpserver)
    client = client_for(engine, {})
    for _ in range(3):
        for wait in (0, 300):
            for skew in (-5, 0, 5):
                url = f"{leaving}?d={max(0, wait + skew)}"
                r = client.fetch(url, wait_after_ms=wait, timeout_ms=15_000)
                assert r.status_code == 200, (url, r.status_code)
                if r.final_url.endswith("/landed"):
                    assert r.title == "landed", (url, r.title)
                    assert "LANDED" in r, url
                else:
                    assert r.final_url == url, (url, r.final_url)
                    assert r.title == "leaving", (url, r.title)
                    assert "LEAVING" in r, url


IMAGE_MAGIC: Final[dict[str, Callable[[bytes], bool]]] = {
    "png": lambda data: data[:8] == PNG_MAGIC,
    "jpeg": lambda data: data[:3] == JPEG_MAGIC,
    "webp": is_webp,
}


@pytest.mark.parametrize("route", ["screenshot", "fetch_all"])
@pytest.mark.parametrize("fmt", list(IMAGE_MAGIC))
def test_image_format(
    client_for: ClientFor,
    data_url: DataUrl,
    route: Literal["screenshot", "fetch_all"],
    fmt: Literal["png", "jpeg", "webp"],
) -> None:
    """An image comes back in the format asked for, from either route that takes one."""
    client, page = client_for("shell", {}), data_url(_BLANK.encode())
    if route == "screenshot":
        data = client.screenshot(page, format=fmt)
    else:
        data = client.fetch_all(page, format=fmt).png
    assert IMAGE_MAGIC[fmt](data), data[:12]


def test_jpeg_quality(client_for: ClientFor, data_url: DataUrl) -> None:
    """A lower JPEG quality gives a smaller image of the same page."""
    client, page = client_for("shell", {}), data_url(_BLANK.encode())
    high = client.screenshot(page, format="jpeg", quality=95)
    assert len(client.screenshot(page, format="jpeg", quality=5)) < len(high)

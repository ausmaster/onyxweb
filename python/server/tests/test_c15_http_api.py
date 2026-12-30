"""C15 HTTP API — a request maps to a status, a body, headers and an encoding.

``build_app(core)`` serves ``/fetch``, ``/screenshot``, ``/fetch_all``, ``/batch``,
``/session/close`` and ``/health``. ``/fetch`` answers a snapshot or the views ``select`` names;
``/screenshot`` answers the image itself. ``/fetch_all`` answers a snapshot and its image in 1
JSON object, and ``/batch`` 1 line of NDJSON per URL, in the order given. It is driven
in-process with FastAPI's test client over ``onyxweb.testing``'s fake browser, so the corpus
runs without Chrome.

General check, over a corpus:

- ``EXCHANGES``: a server, given its configuration, token and browser failure, answers each
  request of the input with its stored response. That response is the status, content type
  and encoding, the body in short, the browser clients it built and the options that reached
  them. Whatever the input, an error is a JSON envelope whose kind maps to its status, and a
  zstd body really is zstd. An image is never re-encoded, and a refused caller never reaches
  the browser or sees the token. No page is held after a request, and an ordinary request
  after it is served.

Written tests beside it: every kind the library raises has a status, and a real page through
each route.
"""

from __future__ import annotations

from base64 import b64decode
from dataclasses import dataclass, field
from json import dumps, loads
from pathlib import Path
from struct import unpack
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Final

import pytest
from conftest import PUBLIC, check_stored
from fastapi.testclient import TestClient
from onyxweb import ChromeExitedError, OnyxwebError, QueueTimeoutError, RenderResult
from onyxweb.testing import FakeClientFactory
from onyxweb_server.core import CoreConfig, EgressFull, ServerCore
from onyxweb_server.http import STATUS, build_app
from zstandard import ZstdDecompressor

if TYPE_CHECKING:
    from httpx import Response

OK: Final[dict[str, Any]] = {"url": PUBLIC + "ok"}
TWO: Final[dict[str, Any]] = {"urls": [PUBLIC + "one", PUBLIC + "two"]}
BODIES: Final[dict[str, dict[str, Any]]] = {
    "/fetch": OK,
    "/screenshot": OK,
    "/fetch_all": OK,
    "/batch": TWO,
}
PNG: Final[bytes] = b"\x89PNG\r\n\x1a\n"
MAGIC: Final[dict[str, bytes]] = {"png": PNG, "jpeg": b"\xff\xd8\xff", "webp": b"RIFF"}
# Kinds the server raises itself, beside the library's, and their statuses.
OWN: Final[dict[str, int]] = {
    "invalid_request": 422,
    "refused_option": 400,
    "refused_field": 400,
    "refused_url": 400,
    "too_large": 413,
    "unauthorized": 401,
    "refused_session": 503,
    "egress_full": 503,
}
_ADS: Final[list[str]] = ["*://*.ads.test/*"]
_AUTH: Final[dict[str, str]] = {"Authorization": "Bearer x"}
_PRIVATE: Final[str] = "http://127.0.0.1/"
_SHOT: Final[dict[str, Any]] = {
    "engine": "shell",
    "wait_ms": 100,
    "timeout_ms": 5000,
    "wait_until": "load",
    "headers": _AUTH,
}
_PAGE: Final[dict[str, Any]] = {**_SHOT, "block_urls": _ADS, "bypass_anti_bot": True}
_JS_FIELD: Final[list[str]] = ["x"]


@dataclass(frozen=True)
class Step:
    """1 request, or ``die`` to stop the first browser built."""

    path: str
    body: dict[str, Any] | str | None = None  # None sends a GET
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Exchange:
    """A server and the requests it is sent; a single body is a POST to ``path``."""

    body: dict[str, Any] | str | tuple[Step, ...]
    path: str = "/fetch"
    headers: dict[str, str] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)  # CoreConfig fields
    error: BaseException | None = None  # what the fake browser raises
    token: str | None = None  # given to build_app
    token_env: str | None = None  # set as ONYXWEB_SERVER_TOKEN instead


def _failure(kind: str | None, cls: type[BaseException] = OnyxwebError) -> BaseException:
    err = cls("boom")
    if kind is not None:
        err.kind = kind  # type: ignore[attr-defined]  # set as the extension sets it
    err.url = PUBLIC + "ok"  # type: ignore[attr-defined]  # set as the extension sets it
    return err


def _origin_refusal(kind: str, status: int | None) -> BaseException:
    err = _failure(kind)
    if status is not None:
        err.status_code = status  # type: ignore[attr-defined]  # set as the extension sets it
    return err


# What a fetch can raise; `launch_failed` carries no kind, as a launch has no URL.
FAILURES: Final[dict[str, BaseException]] = {
    "chrome_exited": _failure("chrome_exited", ChromeExitedError),
    "queue_timeout": _failure("queue_timeout", QueueTimeoutError),
    "navigation_timeout": _failure("navigation_timeout", TimeoutError),
    "timeout": _failure("timeout", TimeoutError),
    **{
        kind: _failure(kind)
        for kind in (
            "cdp",
            "http_status",
            "dns_failure",
            "connection_refused",
            "tls_failure",
            "redirect_loop",
            "io",
            "invalid_url",
            "invalid_config",
            "post_load_script",
            "action_failed",
            "internal",
            "chrome_not_found",
        )
    },
    "an_unlisted_kind": _failure("brand_new_kind"),  # the server's own fault, not the caller's
    "launch_failed": _failure(None),
    "egress_full": EgressFull("boom"),  # the core's proxy had no place
    "an_origin_refusal_with_its_status": _origin_refusal("http_status", 429),
}
# Accept-Encoding offered -> each route that answers JSON.
ENCODINGS: Final[dict[str, str]] = {
    "zstd_when_accepted": "zstd",
    "zstd_among_others": "gzip, deflate, zstd",
    "identity_when_nothing_is_offered": "identity",
    "identity_for_an_unrelated_coding": "gzip",
    "identity_when_zstd_is_refused": "zstd;q=0",
}
# The token the server holds, the Authorization header sent, and where the token came from.
AUTH: Final[dict[str, tuple[str | None, str | None, bool]]] = {
    "no_token_configured_is_open": (None, None, False),
    "the_right_token": ("s3cret", "Bearer s3cret", False),
    "the_scheme_is_case_insensitive": ("s3cret", "bearer s3cret", False),
    "an_empty_token_is_no_token": ("", None, False),
    "a_token_from_the_environment": ("s3cret", "Bearer s3cret", True),
    "no_header": ("s3cret", None, False),
    "a_wrong_token": ("s3cret", "Bearer nope", False),
    "a_prefix_of_the_token": ("s3cret", "Bearer s3cre", False),
    "the_token_without_a_scheme": ("s3cret", "s3cret", False),
    "another_scheme": ("s3cret", "Basic czNjcmV0", False),
    "the_right_token_under_another_scheme": ("s3cret", "Basic s3cret", False),
    "an_empty_bearer": ("s3cret", "Bearer ", False),
    "the_environment_token_is_enforced": ("s3cret", None, True),
}


def _auth(path: str, token: str | None, header: str | None, *, env: bool) -> Exchange:
    headers = {"authorization": header} if header is not None else {}
    steps = (Step(path, BODIES[path], headers), Step("/health", None, headers))
    return Exchange(steps, token=None if env else token, token_env=token if env else None)


EXCHANGES: Final[dict[str, Exchange]] = {
    # Options: each reaches the browser as the override it names.
    "a_fetch_returns_a_snapshot": Exchange(OK),
    "fetch_timeout_ms": Exchange({**OK, "timeout_ms": 5000}),
    "fetch_wait_until": Exchange({**OK, "wait_until": "domcontentloaded"}),
    "fetch_headers": Exchange({**OK, "headers": _AUTH}),
    "fetch_block_urls": Exchange({**OK, "block_urls": _ADS}),
    "fetch_bypass_anti_bot": Exchange({**OK, "bypass_anti_bot": True}),
    "fetch_every_option_at_once": Exchange({**OK, **_PAGE}),
    "the_shell_engine": Exchange({**OK, "engine": "shell"}),
    "a_settle_within_the_ceiling": Exchange({**OK, "wait_ms": 500}),
    # A bad option is refused by name, before the browser.
    "a_timeout_over_the_ceiling": Exchange({**OK, "timeout_ms": 999_999}),
    "a_settle_over_the_ceiling": Exchange({**OK, "wait_ms": 999_999}),
    "an_unknown_wait_until": Exchange({**OK, "wait_until": "never"}),
    "an_unknown_engine": Exchange({**OK, "engine": "turbo"}),
    "a_header_chrome_computes": Exchange({**OK, "headers": {"Host": "x"}}),
    "too_many_block_patterns": Exchange({**OK, "block_urls": ["*://a.test/*"] * 51}),
    "a_header_that_is_not_a_string": Exchange({**OK, "headers": {"a": 1}}),
    "an_unknown_field_is_named": Exchange({**OK, "bogus": 1}),
    "a_missing_url_is_named": Exchange({}),
    "a_body_that_is_not_json": Exchange("not json", headers={"content-type": "application/json"}),
    "a_body_sent_without_a_json_content_type": Exchange('{"url": "http://93.184.216.34/ok"}'),
    # The core's refusals reach HTTP with their own kind, and the message MCP shows.
    "a_private_address": Exchange({"url": _PRIVATE}),
    "a_file_url": Exchange({"url": "file:///etc/passwd"}),
    "a_page_over_the_size_cap": Exchange(OK, config={"max_page_bytes": 10}),
    # Refused fields are named, so a caller never believes its script ran.
    **{
        f"{name}_refused_via_{path.strip('/')}": Exchange({**BODIES[path], name: value}, path)
        for path in BODIES
        for name, value in (
            ("scripts", _JS_FIELD),
            ("post_load_scripts", _JS_FIELD),
            ("actions", []),
        )
    },
    # A screenshot is the image itself, so it is never re-encoded, whatever the caller accepts.
    "screenshot_is_a_png_by_default": Exchange(OK, "/screenshot", {"accept-encoding": "zstd"}),
    "screenshot_full_page": Exchange({**OK, "full_page": True}, "/screenshot"),
    "screenshot_in_jpeg": Exchange({**OK, "format": "jpeg", "quality": 40}, "/screenshot"),
    "screenshot_in_webp": Exchange({**OK, "format": "webp"}, "/screenshot"),
    "screenshot_viewport": Exchange({**OK, "viewport": [640, 480]}, "/screenshot"),
    "screenshot_takes_the_fetch_options": Exchange({**OK, **_SHOT}, "/screenshot"),
    "screenshot_of_a_private_address": Exchange({"url": _PRIVATE}, "/screenshot"),
    "screenshot_of_an_unknown_format": Exchange({**OK, "format": "gif"}, "/screenshot"),
    "screenshot_quality_over_100": Exchange({**OK, "quality": 101}, "/screenshot"),
    "screenshot_viewport_of_zero": Exchange({**OK, "viewport": [0, 480]}, "/screenshot"),
    # An image has no blocked URLs or anti-bot wait to apply, so the route does not accept them.
    "screenshot_takes_no_block_urls": Exchange({**OK, "block_urls": _ADS}, "/screenshot"),
    "fetch_all_returns_the_page_and_its_image": Exchange(OK, "/fetch_all"),
    "fetch_all_in_webp": Exchange({**OK, "format": "webp"}, "/fetch_all"),
    "fetch_all_full_page": Exchange({**OK, "full_page": True}, "/fetch_all"),
    "fetch_all_takes_every_fetch_option": Exchange({**OK, **_PAGE}, "/fetch_all"),
    "fetch_all_takes_no_viewport": Exchange({**OK, "viewport": [640, 480]}, "/fetch_all"),
    "fetch_all_of_a_private_address": Exchange({"url": _PRIVATE}, "/fetch_all"),
    # `select` answers with the views named instead of the page, and always with the verdict.
    "fetch_selects_views": Exchange({**OK, "select": ["title", "main_text"]}),
    "fetch_select_takes_every_fetch_option": Exchange({**OK, **_PAGE, "select": ["text"]}),
    "fetch_select_of_nothing_is_the_verdict_alone": Exchange({**OK, "select": []}),
    "fetch_select_of_no_view": Exchange({**OK, "select": ["dom"]}),
    "fetch_select_takes_a_list": Exchange({**OK, "select": "title"}),
    "a_selection_over_the_size_cap": Exchange(
        {**OK, "select": ["text"]}, config={"max_page_bytes": 10}
    ),
    # A batch never fails as a whole: 1 bad URL is a line of its own, in its place.
    "a_batch_is_a_line_per_url_in_the_order_given": Exchange(TWO, "/batch"),
    "a_batch_applies_its_options_to_every_url": Exchange({**TWO, **_PAGE}, "/batch"),
    "a_refused_url_is_a_line_in_its_place": Exchange(
        {"urls": [PUBLIC + "one", _PRIVATE, PUBLIC + "two"]}, "/batch"
    ),
    "a_page_over_the_cap_is_a_line_in_its_place": Exchange(
        TWO, "/batch", config={"max_page_bytes": 10}
    ),
    "a_batch_selects_for_every_url": Exchange({**TWO, "select": ["title"]}, "/batch"),
    "a_batch_select_of_no_view": Exchange({**TWO, "select": ["bogus"]}, "/batch"),
    "a_batch_of_no_urls": Exchange({"urls": []}, "/batch"),
    "a_batch_over_the_limit": Exchange({"urls": [PUBLIC + "x"] * 51}, "/batch"),
    "a_batch_needs_a_list": Exchange({"urls": PUBLIC}, "/batch"),
    "a_batch_takes_no_url_field": Exchange({**TWO, "url": PUBLIC + "x"}, "/batch"),
    # Each failure a fetch can raise, through each route.
    **{
        f"failure_{name}_via_{path.strip('/')}": Exchange(BODIES[path], path, error=error)
        for name, error in FAILURES.items()
        for path in BODIES
    },
    # Content negotiation on each route that answers JSON.
    **{
        f"encoding_{name}_via_{path.strip('/')}": Exchange(
            BODIES[path], path, {"accept-encoding": offered}
        )
        for name, offered in ENCODINGS.items()
        for path in ("/fetch", "/fetch_all", "/batch")
    },
    # A token gates every route but /health, which stays a liveness probe.
    **{
        f"auth_{name}_via_{path.strip('/')}": _auth(path, token, header, env=env)
        for name, (token, header, env) in AUTH.items()
        for path in BODIES
    },
    # /health lists the engines built so far, whether each Chrome is alive, and the counters.
    "health": Exchange(
        (
            Step("/health"),
            Step("/fetch", OK),
            Step("/fetch", {"url": _PRIVATE}),
            Step("/health"),
            Step("die"),
            Step("/health"),
        )
    ),
    # `session` holds 1 tab across requests; /session/close gives it back, and says so.
    "a_session_is_one_tab_until_closed": Exchange(
        (
            Step("/fetch", {**OK, "session": "alpha"}),
            Step("/fetch", {**OK, "session": "alpha"}),
            Step("/session/close", {"session": "alpha"}),
            Step("/session/close", {"session": "alpha"}),
        ),
        config={"egress": False},
    ),
    "a_session_past_the_cap": Exchange(
        (Step("/fetch", {**OK, "session": "alpha"}), Step("/fetch", {**OK, "session": "beta"})),
        config={"egress": False, "max_sessions": 1},
    ),
    # The published request schemas: what each route accepts, and nothing it refuses.
    "openapi": Exchange((Step("/openapi.json"),)),
}


def _image(data: bytes) -> str:
    return next((name for name, magic in MAGIC.items() if data.startswith(magic)), "unknown")


def _snapshot(data: dict[str, Any]) -> dict[str, Any]:
    """Give a snapshot in short: its marker, URLs, status and the keys it holds."""
    fixed = ("onyxweb_snapshot", "url", "final_url", "status_code")
    return {"keys": sorted(data), **{key: data.get(key) for key in fixed}}


def _page(data: dict[str, Any]) -> dict[str, Any]:
    """Give a selection in short: the views it holds, and its verdict fields."""
    return {"keys": sorted(data), "final_url": data.get("final_url")}


def _schemas(spec: dict[str, Any]) -> dict[str, Any]:
    """Give each POST route's accepted fields, and whether it takes any other."""
    shown = {}
    for path, item in sorted(spec["paths"].items()):
        if "post" not in item:
            continue
        ref = item["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        body = spec["components"]["schemas"][ref.rsplit("/", 1)[1]]
        shown[path] = {"fields": sorted(body["properties"]), "extra": body["additionalProperties"]}
    return shown


def _body(path: str, kind: str, content: bytes) -> object:
    """Give a response body in short, by what it is."""
    if kind.startswith("image/"):
        return {"image": _image(content)}
    if kind.startswith("application/x-ndjson"):
        lines = []
        for line in content.decode().splitlines():
            got = loads(line)
            if "snapshot" in got:
                got["snapshot"] = _snapshot(got["snapshot"])
            if "page" in got:
                got["page"] = _page(got["page"])
            lines.append(got)
        return lines
    if not kind.startswith("application/json"):
        return content.decode()
    return _json_body(path, loads(content))


def _json_body(path: str, data: dict[str, Any]) -> object:
    """Give a JSON response body in short, by the route that answered it."""
    if path == "/openapi.json":
        return _schemas(data)
    if "error" in data or path in ("/health", "/session/close"):
        return data
    if path == "/fetch_all":
        return {
            "format": data["format"],
            "image": _image(b64decode(data["image"])),
            "snapshot": _snapshot(data["snapshot"]),
        }
    return _snapshot(data) if "onyxweb_snapshot" in data else _page(data)


def _check_rules(path: str, response: Response, raw: bytes, token: str | None) -> bytes:
    """Hold the rules every response keeps; give its decoded body."""
    encoding = response.headers.get("content-encoding")
    kind = response.headers.get("content-type", "")
    body = ZstdDecompressor().decompressobj().decompress(raw) if encoding == "zstd" else raw
    assert encoding in (None, "zstd"), encoding
    if kind.startswith("image/"):
        assert encoding is None, "an image was re-encoded"
    if response.status_code == 200 and path in ("/fetch", "/fetch_all", "/batch"):
        assert "accept-encoding" in response.headers.get("vary", "").lower()
        if encoding == "zstd" and len(body) > 1024:  # framing outweighs a tiny body
            assert len(raw) < len(body), "a zstd page no smaller than its text"
    if response.status_code >= 400:
        assert kind.startswith("application/json"), kind
        error = loads(body)["error"]
        assert response.status_code == {**STATUS, **OWN}.get(error["kind"], 500), error
        if token:
            assert token not in body.decode(), "a refusal named the token"
    return body


def _send(client: TestClient, step: Step, headers: dict[str, str]) -> tuple[Any, bytes]:
    method = "GET" if step.body is None else "POST"
    kwargs: dict[str, Any] = {"headers": {**headers, **step.headers}}
    if isinstance(step.body, str):
        kwargs["content"] = step.body
    elif step.body is not None:
        kwargs["json"] = step.body
    with client.stream(method, step.path, **kwargs) as response:
        return response, b"".join(response.iter_raw())


@pytest.mark.parametrize("name", list(EXCHANGES))
def test_exchange(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """A server answers each request of the input as stored, and keeps the rules on each."""
    row = EXCHANGES[name]
    monkeypatch.delenv("ONYXWEB_SERVER_TOKEN", raising=False)
    if row.token_env is not None:
        monkeypatch.setenv("ONYXWEB_SERVER_TOKEN", row.token_env)
    factory = FakeClientFactory(error=row.error)
    core = ServerCore(factory, config=CoreConfig(**row.config))
    token = row.token if row.token_env is None else row.token_env
    steps = row.body if isinstance(row.body, tuple) else (Step(row.path, row.body),)
    shown: list[dict[str, Any]] = []
    with TestClient(build_app(core, token=row.token)) as client:
        for step in steps:
            if step.path == "die":
                factory.built[0][1].die()
                continue
            response, raw = _send(client, step, row.headers)
            body = _check_rules(step.path, response, raw, token)
            shown.append(
                {
                    "status": response.status_code,
                    "type": response.headers.get("content-type", "").split(";")[0],
                    "encoding": response.headers.get("content-encoding"),
                    "challenge": response.headers.get("www-authenticate"),
                    "body": _body(step.path, response.headers.get("content-type", ""), body),
                }
            )
            assert core.pages() == [], "the server held a page between requests"
        refused = shown[0]["status"] == 401
        if refused:
            assert factory.built == []
            assert core.stats()["requests"] == 0
        built = [
            {
                "engine": engine,
                "asked": [o for _, o in c.fetched],
                "sessions": [len(s.fetched) for s in c.sessions],
            }
            for engine, c in factory.built
        ]
        # An ordinary request after it is served: an error never wedges the server.
        for _, browser in factory.built:
            browser.error = None
        then = None
        if not isinstance(row.body, tuple):
            then = client.post(
                row.path,
                json=BODIES.get(row.path, OK),
                headers={"authorization": f"Bearer {token}"} if token else {},
            ).status_code
    shown_all = {"responses": shown, "browsers": built, "then": then}
    check_stored("c15", name, loads(dumps(shown_all)))  # as stored: tuples read back as lists


def test_statuses() -> None:
    """Every kind the library raises has a status, and only ``internal`` is the server's fault.

    ``STATUS`` is written by hand, and a kind it lacks falls through to 500, the server
    blaming itself for a caller's or an origin's problem.
    """
    from onyxweb import error_kinds

    kinds = set(error_kinds())
    assert len(kinds) > 10, "the library's kind list is empty or cut short"
    assert not (missing := kinds - set(STATUS)), f"STATUS has no row for {sorted(missing)}"
    assert [k for k in kinds if STATUS[k] == 500] == ["internal"]


@pytest.mark.parametrize("path", ["/fetch", "/fetch_all", "/batch", "/screenshot", "select"])
def test_real_page(bucket_page: str, path: str) -> None:
    """A real page through each route: a snapshot loads back as a full ``RenderResult``, a
    selection holds the views it names, and an image is a PNG of the size asked for.
    """
    # The test server listens on 127.0.0.1, which the guard and the egress proxy both refuse.
    core = ServerCore(url_guard=lambda url: None, config=CoreConfig(egress=False))
    body: dict[str, Any] = {"urls": [bucket_page]} if path == "/batch" else {"url": bucket_page}
    if path == "/screenshot":
        body["viewport"] = [640, 480]
    if path == "select":  # views of the page, read from the real browser's capture
        path, body["select"] = "/fetch", ["title", "scripts"]
    with TestClient(build_app(core)) as client:
        r = client.post(path, json=body, headers={"accept-encoding": "zstd"})
    assert r.status_code == 200, r.text[:300]
    if path == "/screenshot":
        assert r.content.startswith(PNG)
        assert unpack(">II", r.content[16:24]) == (640, 480)
    elif "select" in body:
        got = r.json()
        assert (got["title"], len(got["scripts"]), got["status_code"]) == ("Bucket Fixture", 4, 200)
        assert got["final_url"] == bucket_page
    else:
        first = loads(r.text.splitlines()[0])
        snapshot = first if path == "/fetch" else first["snapshot"]
        with TemporaryDirectory() as tmp:
            saved = Path(tmp) / "page.json"
            saved.write_text(dumps(snapshot))
            page = RenderResult.load(saved)
        assert (page.title, len(page.scripts), page.status_code) == ("Bucket Fixture", 4, 200)
        assert page.final_url == bucket_page
        if path == "/fetch_all":
            assert b64decode(first["image"]).startswith(PNG)
    assert core.pages() == []

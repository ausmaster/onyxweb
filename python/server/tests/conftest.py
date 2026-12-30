"""Shared fixtures for onyxweb-server's contracts.

The page fixture below is a copy of the library's own (``python/onyxweb/tests/conftest.py``),
kept here on purpose: it is data for the library's own contracts, not public API. The core and
HTTP tables run on ``onyxweb.testing.FakeClient`` without Chrome; the MCP tools and one HTTP case
use the real browser, which needs a Chrome from ``onyxweb --install``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from os import environ
from pathlib import Path
from re import Match, findall
from re import compile as re_compile
from socket import socket
from ssl import SSLContext
from typing import Final

import pytest
from pytest_httpserver import HTTPServer

PUBLIC = "http://93.184.216.34/"  # a public literal, so the real URL guard needs no DNS
GOLDEN: Final[Path] = Path(__file__).parent / "golden"  # stored outputs, 1 directory a contract


# pydantic's own wording differs between its versions: its documentation link names the
# version, and an allowed-values list changes order. A stored output keeps neither.
_PYDANTIC_LINK: Final = re_compile(
    r"\n? *For further information visit https://errors\.pydantic\.dev/\S+"
)
_ALTERNATIVES: Final = re_compile(r"should be ((?:'[^']*', )*'[^']*' or '[^']*')")


def _sorted_alternatives(found: Match[str]) -> str:
    items = sorted(findall(r"'([^']*)'", found[1]))
    return "should be " + ", ".join(f"'{i}'" for i in items[:-1]) + f" or '{items[-1]}'"


def stable(value: object) -> object:
    """Give a value with pydantic's version-dependent wording taken out of every string."""
    if isinstance(value, str):
        return _ALTERNATIVES.sub(_sorted_alternatives, _PYDANTIC_LINK.sub("", value))
    if isinstance(value, dict):
        return {key: stable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [stable(item) for item in value]
    return value


def check_stored(contract: str, name: str, shown: object) -> None:
    """Compare an output with its stored file.

    With ``UPDATE_GOLDEN`` set, the file is rewritten and the test skips, so a rewrite never
    shows as a pass.
    """
    shown = stable(shown)
    stored = GOLDEN / contract / f"{name}.json"
    if environ.get("UPDATE_GOLDEN"):
        stored.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(shown, ensure_ascii=False, indent=1, sort_keys=True)
        stored.write_text(text + "\n", encoding="utf-8")
        pytest.skip("the stored output was rewritten; review its diff")
    assert shown == json.loads(stored.read_text(encoding="utf-8"))


# One page carrying every bucket category, shared by the bucket / view / search /
# overview suites. Every URL is same-origin and relative so resolution is
# exercised without a foreign host the browser would actually dial. It also holds
# the edge cases real pages produce: a charset and a nameless <meta>, an empty
# <img src>, blank frames, a repeated comment, a match deep in a long script, and
# non-ASCII text long enough that a byte-offset clip lands inside a character.
BUCKET_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<title>Bucket Fixture</title>
<meta charset="utf-8">
<meta name="generator" content="META_GENERATOR">
<meta property="og:title" content="META_OG">
<meta id="canon" content="">
<style>.card{color:#111}/*INLINE_CSS_ONE*/</style>
<style>.row{margin:0}/*INLINE_CSS_TWO*/</style>
<link rel="stylesheet" href="site.css" media="screen">
<link rel="stylesheet" href="/deep/print.css">
<script>window.cfg={token:'INLINE_JS_ONE'};</script>
<script>window.tracker='INLINE_JS_TWO';/* café PADDING_PADDING_PADDING_PADDING_PADDING
PADDING_PADDING_PADDING_PADDING_PADDING_PADDING_PADDING_PADDING_PADDING_PADDING
PADDING_PADDING */
var deepConfig={"apiKey":"DEEP_KEY_42"};</script>
<script src="static/app.js" integrity="sha384-ABC123" nonce="N1"></script>
<script src="/deep/vendor.js" type="module"></script>
<script type="application/ld+json">{"@type":"Organization","name":"LDJSON_NAME"}</script>
</head>
<body data-page="bucket">
<!--COMMENT_ONE-->
<h1>VISIBLE_HEADING</h1>
<p>Body sentence.</p>
<p id="accents">aéééééééééééééééééééééééééééééééééééééééééééééééééééééééééééééééééééééé</p>
<form action="/submit" method="post">
<input type="hidden" name="csrf" value="CSRF_TOKEN">
<input type="text" name="q" value="">
</form>
<a href="about.html">ABOUT_LINK</a>
<a href="/deep/faq.html">FAQ_LINK</a>
<img src="pic.png" alt="IMG_ALT">
<img src="" alt="EMPTY_SRC">
<iframe src="inner.html"></iframe>
<iframe srcdoc="&lt;p&gt;SRCDOC_BODY&lt;/p&gt;"></iframe>
<iframe src="about:blank" id="ad_slot"></iframe>
<iframe></iframe>
<!--COMMENT_TWO-->
<!--COMMENT_TWO-->
</body>
</html>"""

# Subresources the page pulls in. Served so the fixture produces no 404 noise;
# contents are irrelevant — buckets read the markup, not the bodies.
_SUBRESOURCES: dict[str, tuple[str, str]] = {
    "/site.css": (".a{}", "text/css"),
    "/deep/print.css": (".b{}", "text/css"),
    "/static/app.js": ("//noop", "application/javascript"),
    "/deep/vendor.js": ("//noop", "application/javascript"),
    "/pic.png": ("", "image/png"),
    "/inner.html": ("<html><body><p>FRAME_INNER</p></body></html>", "text/html"),
}


@pytest.fixture
def refused_url() -> Iterator[str]:
    """Give a URL on a closed local port, whose navigation reaches Chrome and fails there.

    The port stays bound, and never listens, for as long as the test runs. A connection to it
    is refused, and no other test worker's server can take it meanwhile.
    """
    with socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/"


@pytest.fixture(scope="session")
def make_httpserver(
    httpserver_listen_address: tuple[str | None, int | None],
    httpserver_ssl_context: SSLContext | None,
) -> Iterator[HTTPServer]:
    """The plugin's session server, serving connections concurrently as any real origin does.

    The plugin's own serves one connection at a time and blocks reading it. Chrome may open a
    connection and send nothing on it, so the page's request then waits unaccepted behind that
    one until the browser gives up: a capture that times out at random. Same inputs as the
    plugin's, plus ``threaded``.
    """
    host, port = httpserver_listen_address
    server = HTTPServer(
        host=host or HTTPServer.DEFAULT_LISTEN_HOST,
        port=port or HTTPServer.DEFAULT_LISTEN_PORT,
        ssl_context=httpserver_ssl_context,
        threaded=True,
    )
    server.start()
    yield server
    server.clear()
    if server.is_running():
        server.stop()


@pytest.fixture
def bucket_page(httpserver: HTTPServer) -> str:
    """Serve the shared every-category fixture page; return its URL."""
    httpserver.expect_request("/page.html").respond_with_data(BUCKET_PAGE, content_type="text/html")
    for path, (body, ctype) in _SUBRESOURCES.items():
        httpserver.expect_request(path).respond_with_data(body, content_type=ctype)
    return httpserver.url_for("/page.html")

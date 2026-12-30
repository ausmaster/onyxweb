"""Shared test fixtures.

These tests require a usable Chromium binary. onyxweb auto-resolves from:
  1. explicit chrome_path= on Client (not used here)
  2. bundled python/onyxweb/src/onyxweb/_binaries/<platform>/chrome-headless-shell
  3. system chromium (apt install chromium-browser etc.)

If neither bundled nor system chromium is available, tests that spin a Client
will fail at Client() construction with a clear "chrome binary not found"
error — intended. Install chromium to run the suite.
"""

from __future__ import annotations

import json
from base64 import b64encode
from collections.abc import Callable, Iterator
from hashlib import sha256
from os import environ
from pathlib import Path
from re import compile as re_compile
from socket import socket
from ssl import PROTOCOL_TLS_SERVER, SSLContext
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Final, Literal

import pytest
from onyxweb import Client, RenderResult, _onyxweb
from pytest_httpserver import HTTPServer

if TYPE_CHECKING:
    from re import Match

DataUrl = Callable[[bytes], str]
Engine = Literal["shell", "full"]
Knobs = dict[str, Any]
ClientFor = Callable[[Engine, Knobs], Client]


@pytest.fixture(scope="module")
def client_for() -> Iterator[ClientFor]:
    """Give the 1-tab client for an engine and launch knobs, launched once a module."""
    made: dict[str, Client] = {}

    def _client(engine: Engine, knobs: Knobs) -> Client:
        key = json.dumps([engine, knobs], sort_keys=True)
        if key not in made:
            made[key] = Client(engine=engine, concurrency=1, **knobs)
        return made[key]

    yield _client
    for client in made.values():
        client.close()


GOLDEN: Final[Path] = Path(__file__).parent / "golden"  # stored outputs, 1 directory a contract
CLIP: Final[int] = 2000  # a longer string is stored as its head, its length and its hash

# The fault injectors exist only in a build with the cargo feature `test-seams`, as CI's and
# the gate's builds are. A release build leaves them out, and the inputs that drive them skip.
SEAMS: Final[bool] = hasattr(_onyxweb, "_hold_handover")
# The gate and CI set it, so a build without the injectors fails there instead of skipping.
SEAMS_REQUIRED: Final[bool] = bool(environ.get("REQUIRE_TEST_SEAMS"))
NEEDS_SEAMS: Final = pytest.mark.skipif(
    not SEAMS and not SEAMS_REQUIRED,
    reason="needs a build with the cargo feature test-seams",
)


def seam(name: str) -> Callable[..., Any]:
    """Look up a fault injector of a build with the cargo feature `test-seams`."""
    if not SEAMS:
        pytest.fail("REQUIRE_TEST_SEAMS is set, but this build lacks the cargo feature test-seams")
    found: Callable[..., Any] = getattr(_onyxweb, name)
    return found


def clip(value: object) -> object:
    """Give a value with each long string cut to its head, its length and its hash."""
    if isinstance(value, str) and len(value) > CLIP:
        digest = sha256(value.encode()).hexdigest()[:16]
        return f"{value[:40]}… [{len(value)} characters, sha256 {digest}]"
    if isinstance(value, dict):
        return {key: clip(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clip(item) for item in value]
    return value


# pydantic's own wording differs between its versions: its documentation link names the
# version, and an allowed-values list changes order. A stored output keeps neither.
_PYDANTIC_LINK: Final = re_compile(
    r"\n? *For further information visit https://errors\.pydantic\.dev/\S+"
)
_ALTERNATIVES: Final = re_compile(r"should be ((?:'[^']*', )*'[^']*' or '[^']*')")
_QUOTED: Final = re_compile(r"'([^']*)'")


def _sorted_alternatives(found: Match[str]) -> str:
    items = sorted(_QUOTED.findall(found[1]))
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


PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"


def is_webp(data: bytes) -> bool:
    """True if `data` opens with a RIFF/WEBP header."""
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def reloaded(r: RenderResult) -> RenderResult:
    """The result after a save and a load, as a caller who cached it would see it."""
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "page.json"
        r.save(path)
        return RenderResult.load(path)


@pytest.fixture
def data_url() -> DataUrl:
    """Wrap HTML bytes in a base64-encoded ``data:`` URL.

    Tests using ``data:`` URLs avoid the cost of spinning up an HTTP
    server when the test only needs a tiny HTML document loaded once.
    """

    def _make(html: bytes) -> str:
        return "data:text/html;base64," + b64encode(html).decode()

    return _make


@pytest.fixture
def refused_url() -> Iterator[str]:
    """Give a URL on a closed local port, whose navigation reaches Chrome and fails there.

    Port 1 won't do — Chrome refuses it as unsafe before connecting.
    The port stays bound, and never listens, for as long as the test runs. A connection to it
    is refused, and no other test worker's server can take it meanwhile.
    """
    with socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/"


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


@pytest.fixture(scope="session")
def secure_server() -> Iterator[HTTPServer]:
    """Give a threaded server over TLS, with a certificate no authority signed.

    The certificate names ``localhost`` and ``127.0.0.1``, and its dates are fixed. A test
    clears the server and registers its pages right before it fetches them.
    """
    certs = Path(__file__).parent / "fixtures"
    context = SSLContext(PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certs / "self_signed_cert.pem", certs / "self_signed_key.pem")
    with HTTPServer(ssl_context=context, threaded=True) as server:
        yield server


@pytest.fixture
def bucket_page(httpserver: HTTPServer) -> str:
    """Serve the shared every-category fixture page; return its URL."""
    httpserver.expect_request("/page.html").respond_with_data(BUCKET_PAGE, content_type="text/html")
    for path, (body, ctype) in _SUBRESOURCES.items():
        httpserver.expect_request(path).respond_with_data(body, content_type=ctype)
    return httpserver.url_for("/page.html")

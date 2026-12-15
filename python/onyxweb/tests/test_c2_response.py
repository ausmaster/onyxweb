"""C2 response metadata — a response maps to the page's status, headers, hashes and certificate.

2 general checks over ``CORPUS``, each reading 1 fetch of every input:

- the response the fetch reports equals the stored one: status, URLs, redirect hops,
  headers, cookies, certificate and text. Only the main frame speaks for the page.

- any response keeps the invariants. Its hashes match ``hashlib`` and ``mmh3`` over the same
  bytes, and ``content_length`` is the rendered body's UTF-8 length. Its raw header block
  holds every header in BBOT's shape, and a saved and loaded result reports the same.

A case is an input. These facts feed BBOT's ``HTTP_RESPONSE``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from hashlib import md5, sha256
from typing import Any, Final

import pytest
from conftest import ClientFor, check_stored, reloaded
from mmh3 import hash as mmh3_hash
from onyxweb import RenderResult
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Response

LOOPBACK: Final[tuple[str, ...]] = ("127.0.0.1", "::1")
# Left out of the stored response: they change with the run or the test server's version.
UNSTORED: Final[tuple[str, ...]] = ("remote_port", "elapsed_s")
_FRAME: Final[str] = "<iframe src='{}'></iframe>"


@dataclass(frozen=True)
class Page:
    """1 response a site serves."""

    status: int = 200
    body: str = "<html><body>ok</body></html>"
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Site:
    """The pages an origin serves, by path; the fetch starts at the first.

    ``url`` is a URL with no origin behind it, fetched instead of a site.
    """

    pages: dict[str, Page]
    secure: bool = False  # served over TLS, with a certificate no authority signed
    wait_after_ms: int = 0
    url: str = ""


CORPUS: Final[dict[str, Site]] = {
    # Non-ASCII, so the hashes and content_length must count UTF-8 bytes.
    "plain": Site(
        {
            "/": Page(
                body="<html><body>hello — éèê</body></html>",
                headers=(("X-Custom-Header", "onyxweb"), ("Server", "test-srv")),
            )
        }
    ),
    # content_length and the hashes cover the rendered body, not the bytes served.
    "js_changed_body": Site(
        {
            "/": Page(
                body="<html><body><script>document.body.innerHTML += '<p>added</p>'"
                "</script></body></html>"
            )
        },
        wait_after_ms=100,
    ),
    "not_found": Site({"/missing": Page(status=404)}),
    # Set-Cookie arrives only through extraInfo; CDP joins several with "\n".
    "cookies": Site(
        {
            "/": Page(
                headers=(
                    ("Set-Cookie", "sid=abc123; Path=/; HttpOnly; Secure"),
                    ("Set-Cookie", "theme=dark; Path=/; Max-Age=3600"),
                )
            )
        }
    ),
    "redirect_chain": Site(
        {
            "/a": Page(status=302, headers=(("Location", "/b"),)),
            "/b": Page(status=301, headers=(("Location", "/c"),)),
            "/c": Page(body="<html><body>done</body></html>"),
        }
    ),
    # Hops share a CDP request id; a hop's headers must not bind to the final response.
    "redirect_hop_headers": Site(
        {
            "/hop": Page(status=302, headers=(("Location", "/final"), ("X-Hop", "redirect"))),
            "/final": Page(headers=(("X-Hop", "final"),)),
        }
    ),
    # Frame documents are documents too; none may speak for the page.
    "frames": Site(
        {
            "/": Page(
                body="<html><body><h1>MAIN</h1>"
                + _FRAME.format("/broken")
                + _FRAME.format("/frame")
                + _FRAME.format("/frame-hop")
                + "</body></html>",
                headers=(("X-Main", "yes"),),
            ),
            "/broken": Page(status=500, body="nope"),
            "/frame": Page(headers=(("X-Frame-Only", "leaked"),)),
            "/frame-hop": Page(status=302, headers=(("Location", "/land"),)),
            "/land": Page(body="<html><body>landed</body></html>"),
        },
        wait_after_ms=500,
    ),
    # ``cert_info`` comes from CDP's ``securityDetails``.
    "https": Site({"/": Page(body="<html><body>secure</body></html>")}, secure=True),
    # No origin: no status, no headers, no certificate; the invariants still hold.
    "data_url": Site({}, url="data:text/html,<html><body>x</body></html>"),
}

Fetched = tuple[RenderResult, Callable[[str], str]]  # the result, and how to name its addresses


def _serve(server: HTTPServer, site: Site) -> None:
    for path, page in site.pages.items():
        server.expect_request(path).respond_with_response(
            Response(
                page.body,
                status=page.status,
                headers=list(page.headers),
                content_type="text/html; charset=utf-8",  # else Chrome reads Windows-1252
            )
        )


@pytest.fixture(
    scope="module",
    # The checks of 1 input run on 1 worker, so the input is fetched once.
    params=[pytest.param(name, marks=pytest.mark.xdist_group(f"c2-{name}")) for name in CORPUS],
)
def fetched(
    request: pytest.FixtureRequest,
    make_httpserver: HTTPServer,
    secure_server: HTTPServer,
    client_for: ClientFor,
) -> Fetched:
    """Fetch 1 input once, for every check that reads it."""
    site = CORPUS[request.param]
    server = secure_server if site.secure else make_httpserver
    server.clear()
    _serve(server, site)
    url = site.url or server.url_for(next(iter(site.pages)))
    base = server.url_for("").rstrip("/")
    return client_for("shell", {}).fetch(url, wait_after_ms=site.wait_after_ms), (
        lambda text: text.replace(base, "{base}")
    )


def _response(r: RenderResult) -> dict[str, Any]:
    """Give what the fetch reports about its response, as plain data."""
    metadata = {k: v for k, v in asdict(r.metadata).items() if k not in UNSTORED}
    headers = {k: v for k, v in sorted(r.headers.items()) if k.lower() != "date"}
    # The test server names its own version unless the page sets the header.
    for header, value in headers.items():
        if header.lower() == "server" and value.startswith("Werkzeug/"):
            headers[header] = "{werkzeug}"
    return {
        "metadata": metadata,
        "headers": headers,
        "set_cookie": r.headers.set_cookie,
        "cookies": r.headers.cookies,
        "text": r.text,
    }


def test_stored(request: pytest.FixtureRequest, fetched: Fetched) -> None:
    """The response a fetch reports equals the stored one."""
    r, named = fetched
    shown = json.loads(named(json.dumps(_response(r))))
    check_stored("c2", request.node.callspec.id, shown)


def test_invariants(fetched: Fetched) -> None:
    """What holds for any response, served locally or not."""
    r, _ = fetched
    m = r.metadata
    body = r.html.encode()
    assert (m.status_code, m.final_url) == (r.status_code, r.final_url)
    assert m.content_length == len(body)
    assert (m.body_hashes.md5, m.body_hashes.sha256, m.body_hashes.mmh3) == (
        md5(body).hexdigest(),
        sha256(body).hexdigest(),
        mmh3_hash(body),  # signed 32-bit, as BBOT computes it
    )
    raw = r.headers.raw
    assert not raw.lower().startswith("http/"), "no status line"
    assert not raw.endswith("\r\n"), "no trailing CRLF"
    lines = raw.lower().split("\r\n") if raw else []
    assert all(": " in line for line in lines)
    for header, value in r.headers.items():
        assert r.headers[header.upper()] == value  # any case finds it
        for each in value.split("\n"):  # several Set-Cookie headers are joined with "\n"
            assert f"{header.lower()}: {each.lower()}" in lines
    for cookie, value in r.headers.cookies.items():
        assert any(f"{cookie}={value}" in line for line in r.headers.set_cookie)
    assert (r.headers.hashes.md5, r.headers.hashes.sha256, r.headers.hashes.mmh3) == (
        md5(raw.encode()).hexdigest(),  # noqa: S324  # the product's own md5, recomputed
        sha256(raw.encode()).hexdigest(),
        mmh3_hash(raw.encode()),
    )
    if r.final_url.startswith("http"):  # an origin answered
        assert m.remote_ip in LOOPBACK
        assert m.remote_port
        assert m.elapsed_s > 0
        assert all(hop.remote_ip in LOOPBACK for hop in m.redirect_chain)
    # A saved and loaded result reports the same response: redirects, cert, cookies too.
    again = reloaded(r)
    assert again.metadata == m
    assert (again.headers.raw, again.headers.hashes) == (r.headers.raw, r.headers.hashes)
    assert dict(again.headers) == dict(r.headers)
    assert again.headers.set_cookie == r.headers.set_cookie

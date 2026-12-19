"""C8 output model — a captured page's buckets, views, overview, search, ``dom`` and
``text`` agree with the HTML and each other; no display dumps a body.

The contract is 4 general checks, and each runs on every page in ``CORPUS``:

- ``test_stored_model``: everything the model shows for the page equals the
  page's file in ``golden/c8``. That is every record, table, search and selector.

- ``test_views``: views of 1 parse cannot disagree. Sides sum to the whole, the
  overview counts what the buckets hold, and a search finds what the records contain.

- ``test_display``: no display path builds a record or the DOM.

- ``test_snapshot``: a saved and loaded result shows the same model.

An edge case is a page in the corpus, not a test of its own: all 4 checks read each page.
After a change in output, run with ``UPDATE_GOLDEN=1`` and review the diff of ``golden/c8``;
that diff is the change a caller sees.

``REFUSALS``, ``TEXT_SHAPES``, ``MAIN_TEXT`` and ``PUBLISHED`` do the same for 1 function each.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from re import search
from threading import Thread
from typing import Any, Literal

import pytest
from conftest import BUCKET_PAGE, DataUrl, check_stored, clip, reloaded
from onyxweb import Dom, Element, Published, RenderResult, fetch
from onyxweb._onyxweb import Buckets as RustBuckets
from onyxweb.records import HEAD_ROWS, PAGE_BUCKETS, PREVIEW_WIDTH, Bucket, size_str
from pytest_httpserver import HTTPServer

SHOWN_WIDTH = 200  # no line a display prints is longer

Search = tuple[str, str, dict[str, Any]]  # bucket, query, keyword arguments
Find = tuple[str | None, dict[str, Any]]  # tag, attributes
Load = Callable[[str], RenderResult]


@dataclass(frozen=True)
class Page:
    """Markup and the way it becomes a result, with the searches and selectors to read it by.

    ``via`` is ``http`` for a page the browser fetches from the test server, and ``data`` for
    one it loads from a ``data:`` URL. It is ``parse`` for markup read with no browser, and
    ``fixture`` for the shared fixture page with its subresources. ``block`` holds URL patterns
    never dialled.
    """

    html: str
    via: Literal["http", "data", "parse", "fixture"] = "http"
    block: tuple[str, ...] = ()
    searches: tuple[Search, ...] = ()
    selectors: tuple[str, ...] = ()
    finds: tuple[Find, ...] = ()


_CDN = "https://cdn.example.com/assets/bundles/2026.09.16/release-candidate/"

CORPUS: dict[str, Page] = {
    # Every bucket, both sides of each split one, and the edge cases real pages produce.
    "bucket": Page(
        BUCKET_PAGE,
        via="fixture",
        searches=(
            ("scripts", "INLINE_JS_ONE", {}),
            ("scripts", "PADDING", {}),  # every occurrence is its own match
            ("scripts", "app.js", {}),  # url, raw and the src attribute are 1 place, 1 match
            ("scripts", "sha384-ABC123", {}),
            ("scripts", "nonce", {}),
            ("forms", "CSRF_TOKEN", {}),
            ("json_ld", "LDJSON_NAME", {}),
            # `where` is onyxweb's label, not page bytes: it matches only when asked for.
            ("scripts", "external", {}),
            ("scripts", "external", {"field": "where"}),
            ("scripts", "inline_js_one", {}),
            ("scripts", "inline_js_one", {"case_sensitive": True}),
            ("scripts", "window", {}),
            ("scripts", "window", {"field": "url"}),
            ("scripts", "app", {"field": "url"}),
            ("scripts", r"INLINE_JS_(ONE|TWO)", {"regex": True}),
            ("scripts", r'"apiKey":"(\w+)"', {"regex": True}),
            ("comments", "_ONE", {}),
            ("links", "deep", {"field": "url"}),
            ("scripts", "zzz_absent", {}),
        ),
        selectors=("h1", "p", "html", "body", "a", "form", "#accents", "nonexistent-tag-xyz"),
        finds=(
            ("h1", {}),
            ("input", {}),
            ("meta", {}),
            (None, {"id": "accents"}),
            (None, {"name": "csrf"}),
            ("p", {"id": "accents"}),
            ("a", {"id": "accents"}),
        ),
    ),
    "base_href_overrides_the_document_url": Page(
        '<html><head><base href="/assets/"><script src="x.js"></script></head><body></body></html>'
    ),
    # Blocked at the network layer, so the fetch never dials a host that cannot resolve.
    "protocol_relative_takes_the_document_scheme": Page(
        '<html><head><script src="//cdn.example.invalid/a.js"></script></head><body></body></html>',
        block=("*://cdn.example.invalid/*",),
    ),
    # A `data:` document has no base to join against, so the raw value stands.
    "a_data_url_page_leaves_url_equal_raw": Page(
        '<html><head><script src="/a.js"></script></head><body></body></html>', via="data"
    ),
    # `srcdoc` wins: the browser renders it and never requests `src`. The unused src is still
    # a recon signal, so it stays on the record, and off the list of fetched resources.
    "srcdoc_beats_src": Page(
        '<html><body><iframe srcdoc="&lt;p&gt;BODY&lt;/p&gt;" src="unused.html"></iframe>'
        '<iframe src="used.html"></iframe></body></html>'
    ),
    "malformed_json_ld_is_skipped_not_half_parsed": Page(
        '<html><head><script type="application/ld+json">{"a":</script>'
        '<script type="application/ld+json">{"ok":1}</script></head><body></body></html>'
    ),
    # Evaluating a record must never dump a 200 KB body to the terminal.
    "a_large_body": Page(
        f"<html><head><script>var pad='{'x' * 200_000}';</script></head><body></body></html>",
        searches=(("scripts", "x+", {"regex": True}),),
    ),
    "search_matches_the_record_text_not_raw_markup": Page(
        "<html><body><a href='x.html'>foo<b>bar</b></a></body></html>",
        searches=(("links", "foobar", {}),),
    ),
    "search_treats_metacharacters_literally": Page(
        "<html><head><script src='app.js'></script><script src='appXjs'></script>"
        "</head><body></body></html>",
        searches=(("scripts", "app.js", {}),),
    ),
    "no_links": Page("<html><body><p>nothing here</p></body></html>"),
    # A long bucket shows its head and a remainder line; identical records share 1 row.
    "a_long_bucket": Page(
        "<html><body>"
        + "".join(f"<a href='p{i}.html'>p{i}</a>" for i in range(HEAD_ROWS + 5))
        + "<!--REPEAT-->" * (HEAD_ROWS + 5)
        + "<!--ONCE--></body></html>"
    ),
    # Files on 1 long CDN path differ only at the end; clipping the tail hides that.
    "urls_that_differ_only_at_the_end": Page(
        f"<html><body><a href='{_CDN}first-unique.js'>a</a>"
        f"<a href='{_CDN}second-unique.js'>b</a></body></html>"
    ),
    "forms_with_1_and_3_fields": Page(
        "<html><body><form><input name='a'></form>"
        "<form><input name='a'><input name='b'><input type='hidden' name='c'></form>"
        "</body></html>"
    ),
    # Only text extraction leaves scripts and styles out; the captured HTML stays complete.
    "text_leaves_out_what_is_not_displayed": Page(
        "<html><head>"
        "<style>.hidden{display:none}/*CSS_NOISE*/</style>"
        "<script>var config={token:'JS_NOISE'};</script>"
        "</head><body>"
        "<h1>Visible Heading</h1>"
        "<p>Body sentence.</p>"
        "<div id='wrap'>Kept<script>var x='EL_NOISE';</script></div>"
        "<script>window.tracker='INLINE_JS_NOISE';</script>"
        "<style>p{color:#333}/*INLINE_CSS_NOISE*/</style>"
        "<noscript>NOSCRIPT_NOISE</noscript>"
        "<template><span>TEMPLATE_NOISE</span></template>"
        "</body></html>",
        via="data",
        selectors=("body", "#wrap"),
    ),
    # A length counts characters, not the longer UTF-8 bytes.
    "non_ascii": Page("<html><body>hello — éèê</body></html>"),
    # `main_text` is the content; `text` is the whole page, furniture included.
    "furniture_around_an_article": Page(
        """<html><head><title>Furniture</title></head><body>
<nav><a href="/a">NAV_HOME</a></nav>
<header>HEADER_TEXT</header>
<main><h1>Real Heading</h1><p>REAL_SENTENCE_ONE</p><p>REAL_SENTENCE_TWO</p></main>
<aside>ASIDE_TEXT</aside>
<form><input name="q"><button>SEARCH_BUTTON</button></form>
<footer>FOOTER_TEXT</footer>
</body></html>"""
    ),
    # Rows and cells parse only inside their table, and `<body>` only inside `<html>`. A query
    # scoped to an element reads the page's own parse, not the element's markup parsed again.
    "a_table": Page(
        "<html><body><table><thead><tr><th>H</th></tr></thead>"
        "<tbody><tr><td>A</td><td>B</td></tr></tbody></table>"
        "<select><option>one</option><option>two</option></select></body></html>",
        via="parse",
        selectors=("html", "body", "table", "thead", "tbody", "tr", "th", "td", "select", "option"),
        finds=(("tr", {}), ("td", {})),
    ),
    "markup_with_no_capture": Page("<p>hello</p>", via="parse"),
}


@pytest.fixture
def load(request: pytest.FixtureRequest, httpserver: HTTPServer, data_url: DataUrl) -> Load:
    """Give a function that turns a corpus page into a result nothing has read yet."""

    def _load(name: str) -> RenderResult:
        page = CORPUS[name]
        if page.via == "parse":
            return RenderResult(page.html)
        if page.via == "data":
            return fetch(data_url(page.html.encode()))
        if page.via == "fixture":
            return fetch(request.getfixturevalue("bucket_page"))
        httpserver.expect_request("/page.html").respond_with_data(
            page.html, content_type="text/html; charset=utf-8"
        )
        return fetch(httpserver.url_for("/page.html"), block_urls=list(page.block))

    return _load


def _element(found: Element) -> dict[str, Any]:
    """Give what an element shows: its repr, its attributes and its text."""
    return {"repr": repr(found), "attrs": found.attrs, "text": found.text}


def _bucket(bucket: Bucket[Any]) -> str | dict[str, object]:
    """Give what a bucket shows: its table, and each record as data and as its repr."""
    if not len(bucket):
        return repr(bucket)
    return {
        "table": repr(bucket).splitlines(),
        "records": bucket.asdict(),
        "reprs": [repr(record) for record in bucket],
    }


def model(p: RenderResult, page: Page) -> object:
    """Give everything the output model shows for a page, as plain data.

    The port the test server took is replaced by ``{base}``, so the data is the same each run.
    """
    shown: dict[str, Any] = {
        "repr": repr(p),
        "title": p.title,
        "text": p.text,
        "main_text": p.main_text,
        "published": repr(p.published),
        "characters": len(p),
        "overview": repr(p.overview()).splitlines(),
        "fetched": _bucket(p.resources.all()),
        "buckets": {name: _bucket(getattr(p, name)) for name in PAGE_BUCKETS},
        "fields": {name: list(getattr(p, name).fields) for name in PAGE_BUCKETS},
        "sides": {
            f"{side}.{name}": repr(getattr(view, name)).splitlines()
            for side, view in (("content", p.content), ("resources", p.resources))
            for name in PAGE_BUCKETS
            if hasattr(view, name) and len(getattr(view, name))
        },
        "searches": [
            {
                "search": [bucket, query, kwargs],
                "table": repr(getattr(p, bucket).search(query, **kwargs)).splitlines(),
                "matches": [
                    [m.index, m.field, m.start, m.end, m.text, list(m.groups), repr(m)]
                    for m in getattr(p, bucket).matches(query, **kwargs)
                ],
                "across_the_page": sorted(p.search(query, **kwargs)),
            }
            for bucket, query, kwargs in page.searches
        ],
        "selectors": {
            selector: [_element(found) for found in p.dom.query(selector)]
            for selector in page.selectors
        },
        "finds": {
            f"{tag} {attrs}": [_element(found) for found in p.dom.find_all(tag, **attrs)]
            for tag, attrs in page.finds
        },
    }
    text = json.dumps(clip(shown), ensure_ascii=False, sort_keys=True)
    base = p.final_url.rsplit("/", 1)[0]
    return json.loads(text.replace(base, "{base}") if base.startswith("http") else text)


@pytest.mark.parametrize("name", list(CORPUS))
def test_stored_model(load: Load, name: str) -> None:
    """Everything the model shows for a page is what its stored file holds."""
    check_stored("c8", name, model(load(name), CORPUS[name]))


@pytest.mark.parametrize("name", list(CORPUS))
def test_snapshot(load: Load, name: str) -> None:
    """A result saved and loaded shows the model it showed before."""
    p = load(name)
    assert model(reloaded(p), CORPUS[name]) == model(p, CORPUS[name])


def _htmls(found: list[Element]) -> list[str]:
    """Give each element's markup, which is how 2 lists of elements are compared."""
    return [element.html for element in found]


@pytest.mark.parametrize("name", list(CORPUS))
def test_views(load: Load, name: str) -> None:
    """Every view of a page is a reading of 1 parse, so no 2 of them disagree."""
    p, page = load(name), CORPUS[name]
    # The result is the HTML: not a `str`, yet its length and its substrings are the HTML's.
    assert not isinstance(p, str)
    assert (str(p), len(p)) == (p.html, len(p.html))
    assert p.html in p
    assert p.html.swapcase() not in p
    assert len(repr(p).splitlines()) == 1
    # The overview counts and sizes what the buckets hold.
    overview = p.overview()
    assert overview.text_size == len(p.text.encode())
    assert overview.total_size == len(p.html.encode())
    sides = {"inline": p.content, "external": p.resources}
    for row in overview.rows:
        held = getattr(sides.get(row.where or "", p), row.bucket)
        if row.where == "blank":
            held = held.search("blank", field="where")
        assert len(held) == row.count, row
        bodies = [record.get("text", record.get("srcdoc")) for record in held.asdict()]
        if row.size is not None and all(isinstance(body, str) for body in bodies):
            assert row.size == sum(len(body.encode()) for body in bodies), row
    for bucket in PAGE_BUCKETS:
        whole = getattr(p, bucket)
        records = whole.asdict()
        assert len(whole) == sum(row.count for row in overview.rows if row.bucket == bucket)
        assert len(list(whole)) == len(records) == len(whole)
        assert all(type(record) is dict and set(record) == set(whole.fields) for record in records)
        assert whole is getattr(p, bucket)
        assert len(whole[:2]) == min(2, len(whole))
        if records:
            assert whole[0] is whole[0]
            assert whole[-1] == whole[len(whole) - 1]
        # No display prints a body, and no row of a table is blank.
        shown = [repr(whole), *(repr(record) for record in whole)]
        assert all(len(line) < SHOWN_WIDTH for text in shown for line in text.splitlines())
        previews = [row["preview"] for row in p.dom.buckets.head(bucket, 50, PREVIEW_WIDTH)]
        assert not {"", "="} & set(previews), previews
    # A side is cached, and the fetched list is the external half of each bucket.
    assert p.content is p.content
    assert p.content.scripts is p.content.scripts
    assert p.resources.all() is p.resources.all()
    fetched = [
        record["raw"]
        for bucket in ("scripts", "styles", "images", "iframes")
        for record in getattr(p.resources, bucket).asdict()
    ]
    assert sorted(record["raw"] for record in p.resources.all().asdict()) == sorted(fetched)
    # A search finds records the bucket holds, and its offsets slice the field they name.
    for bucket, query, kwargs in page.searches:
        whole = getattr(p, bucket)
        found, matches = whole.search(query, **kwargs), whole.matches(query, **kwargs)
        assert len(found) == len({m.index for m in matches}) <= len(whole)
        assert len(found.search(query, **kwargs)) == len(found)
        assert len(p.search(query, **kwargs).get(bucket, ())) == len(found)
        assert all(len(repr(m)) < SHOWN_WIDTH for m in matches)
        for m in matches:
            value = whole.asdict()[m.index][m.field]
            if isinstance(value, str):
                assert value[m.start : m.end] == m.text
        if bucket in ("scripts", "styles"):
            halves = [getattr(view, bucket).search(query, **kwargs) for view in sides.values()]
            assert sum(map(len, halves)) == len(found)
    _check_selectors(p, page)


def _check_selectors(p: RenderResult, page: Page) -> None:
    """Check that each way to ask the selector engine gives the same elements.

    A scoped query gives the document's matches that lie inside the scope, never the scope
    itself.
    """
    for selector in page.selectors:
        hits = p.dom.query(selector)
        assert _htmls(p.dom.select(selector)) == _htmls(hits)
        assert (p.dom.count(selector), p.dom.exists(selector)) == (len(hits), bool(hits))
        for first in (p.dom.query_one(selector), p.dom.select_one(selector)):
            assert _htmls([first] if first else []) == _htmls(hits[:1])
        for scope in hits:
            assert all(scope.attr(key) == value for key, value in scope.attrs.items())
            assert scope.attr("no-such-attribute") is None
            for inner in page.selectors:
                inside = [e for e in p.dom.query(inner) if e.html in scope.inner_html]
                assert _htmls(scope.query(inner)) == _htmls(inside)
                first = scope.query_one(inner)
                assert _htmls([first] if first else []) == _htmls(inside[:1])
            for tag, attrs in page.finds:
                inside = [e for e in p.dom.find_all(tag, **attrs) if e.html in scope.inner_html]
                assert _htmls(scope.find_all(tag, **attrs)) == _htmls(inside)
    for tag, attrs in page.finds:
        hits = p.dom.find_all(tag, **attrs)
        first = p.dom.find(tag, **attrs)
        assert _htmls([first] if first else []) == _htmls(hits[:1])
        assert _htmls(p.dom.find_all(tag, limit=1, **attrs)) == _htmls(hits[:1])


@pytest.mark.parametrize("name", list(CORPUS))
def test_display(load: Load, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A length, a substring, a table and a search build no record and no DOM.

    Only indexing a bucket builds its records, and it builds them once.
    """
    built: list[str] = []
    original = RustBuckets.records

    def counted(
        self: RustBuckets,
        bucket: str,
        where_: str | None = None,
        queries: list[tuple[str, str | None, bool, bool]] | None = None,
    ) -> list[dict[str, Any]]:
        built.append(bucket)
        return original(self, bucket, where_, queries)

    monkeypatch.setattr(RustBuckets, "records", counted)
    p = load(name)
    characters = len(p)
    assert "<" in p
    assert p._dom is None  # noqa: SLF001  # nothing has parsed the page yet
    assert CORPUS[name].via == "parse" or p._html is None  # noqa: SLF001  # nor decoded its HTML
    assert len(p.html) == characters
    title = p.title  # the 1st read that needs the parse
    assert (p._dom is not None, p.title) == (True, title)  # noqa: SLF001  # the title built it
    repr(p)
    repr(p.overview())
    p.search("a")
    for bucket in PAGE_BUCKETS:
        whole = getattr(p, bucket)
        for view in (whole, whole.search("a"), getattr(p.content, bucket, whole)):
            assert len(view) >= 0
            repr(view)
            view.matches("a")
            assert view._records is None  # noqa: SLF001  # no view built its records
    assert built == []
    held = [bucket for bucket in PAGE_BUCKETS if len(getattr(p, bucket))]
    for bucket in held:
        assert getattr(p, bucket)[0] is getattr(p, bucket)[0]
    assert built == held


@dataclass(frozen=True)
class Refusal:
    """A read the model refuses: its error, what the message says, and what it must not say."""

    read: Callable[[RenderResult], object]
    error: type[Exception]
    says: tuple[str, ...]
    silent: str = ""


REFUSALS: dict[str, Refusal] = {
    "content_points_to_resources_for_images": Refusal(
        lambda p: p.content.images,  # type: ignore[attr-defined]
        AttributeError,
        (r"r\.resources\.images",),
    ),
    "resources_points_to_content_for_comments": Refusal(
        lambda p: p.resources.comments,  # type: ignore[attr-defined]
        AttributeError,
        (r"r\.content\.comments",),
    ),
    # Only real buckets get the redirect hint; a typo gets no false lead.
    "unknown_attribute_is_a_plain_attribute_error": Refusal(
        lambda p: p.content.nonsense,  # type: ignore[attr-defined]
        AttributeError,
        (),
        silent="r.resources",
    ),
    "side_filter_rejects_an_unsplit_bucket": Refusal(
        lambda p: p.dom.buckets.count("links", "inline"),
        ValueError,
        ("no inline/external split",),
    ),
    "side_filter_rejects_an_unknown_side": Refusal(
        lambda p: p.dom.buckets.count("scripts", "sideways"), ValueError, ("inline.*external",)
    ),
    "search_unknown_field_names_the_real_ones": Refusal(
        lambda p: p.scripts.search("x", field="nope"), ValueError, ("text",)
    ),
    "matches_unknown_field_names_the_real_ones": Refusal(
        lambda p: p.scripts.matches("x", field="nope"), ValueError, ("text",)
    ),
    # Rust's `regex` has no lookaround: linear time is the trade.
    "search_unsupported_regex_is_a_value_error": Refusal(
        lambda p: len(p.scripts.search(r"(?<=cfg)=", regex=True)), ValueError, ("pattern",)
    ),
    "unknown_bucket_names_the_valid_ones": Refusal(
        lambda p: p.dom.buckets.count("nope"), ValueError, ("unknown bucket", "scripts")
    ),
}


@pytest.mark.parametrize("name", list(REFUSALS))
def test_refusal(load: Load, name: str) -> None:
    """A read the model refuses raises its row's error, and the message leads to the fix."""
    row = REFUSALS[name]
    with pytest.raises(row.error) as exc:
        row.read(load("bucket"))
    message = str(exc.value)
    assert all(search(says, message) for says in row.says), message
    assert not row.silent or row.silent not in message, message


def test_dom_surface() -> None:
    """Whole-document extraction lives on the result and its buckets, not on ``dom``."""
    public = {name for name in dir(Dom) if not name.startswith("_")}
    queries = {"query", "query_one", "select", "select_one", "find", "find_all", "count", "exists"}
    assert public == queries | {"buckets"}


def test_prnt(load: Load, capfd: pytest.CaptureFixture[str]) -> None:
    """Every ``prnt`` method prints what it would show and returns None."""
    page = load("bucket")
    assert page.overview(prnt=True) is None
    assert capfd.readouterr().out.rstrip("\n") == repr(page.overview())
    assert page.scripts.text(1, prnt=True) is None
    assert capfd.readouterr().out.rstrip("\n") == page.scripts.text(1) == page.scripts[1].text
    assert page.scripts.matches("window", prnt=True) is None
    assert capfd.readouterr().out.splitlines()[0] == "Scripts · 2 matches in 2 of 4"


@pytest.mark.parametrize(
    ("call", "argument"),
    [(lambda dom: dom.query(1), "selector"), (lambda dom: dom.find_all("p", limit="2"), "limit")],
    ids=["query", "find_all"],
)
def test_argument_type(call: Callable[[Dom], object], argument: str) -> None:
    """A wrong type for a ``dom`` argument is a ``TypeError`` whose note names the argument.

    PyO3 checks these types, so this pins what a PyO3 upgrade can change.
    """
    with pytest.raises(TypeError) as exc:
        call(RenderResult("<p>x</p>").dom)
    notes = getattr(exc.value, "__notes__", [])
    assert any(f"'{argument}'" in note for note in notes), (str(exc.value), notes)


@pytest.mark.parametrize(
    "first",
    [len, lambda r: "x" in r, lambda r: len(r.scripts), lambda r: r.dom.query("a")],
    ids=["len", "contains", "bucket", "dom"],
)
def test_second_thread(load: Load, first: Callable[[RenderResult], object]) -> None:
    """A result first touched on another thread reads the same on this one."""
    r = load("bucket")
    errors: list[BaseException] = []

    def touch() -> None:
        try:
            first(r)
        except BaseException as error:  # noqa: BLE001  # PanicException derives from BaseException
            errors.append(error)

    worker = Thread(target=touch)
    worker.start()
    worker.join()
    assert not errors, errors
    assert (len(r.scripts), r.title, len(r.content.scripts)) == (4, "Bucket Fixture", 2)


@pytest.mark.parametrize(
    ("n", "shown"),
    [
        (None, "—"),
        (0, "0 B"),
        (412, "412 B"),
        (3_100, "3.1 KB"),
        (204_000, "204 KB"),
        (1_200_000, "1.2 MB"),
    ],
)
def test_size_str(n: int | None, shown: str) -> None:
    """A size shows in the unit that fits it, and no size shows as a dash."""
    assert size_str(n) == shown


# HTML -> the text it displays. Block edges break lines, cells keep a row together,
# `<pre>` keeps its spacing, and whitespace collapses elsewhere, as a browser renders it.
TEXT_SHAPES: dict[str, tuple[str, str]] = {
    "blocks_break_lines": ("<p>First.</p><p>Second.</p>", "First.\nSecond."),
    "inline_stays_joined": ("<span>inline</span><span>pieces</span>", "inlinepieces"),
    "text_before_a_block": ("Hello<div>World</div>", "Hello\nWorld"),
    # The text after the heading is no block, so only the heading's own edge breaks the line.
    "heading_then_body": ("<h1>Title</h1>Body", "Title\nBody"),
    "list_items_each_on_a_line": ("<ul><li>one</li><li>two</li></ul>", "one\ntwo"),
    "br_breaks_a_line": ("<p>one<br>two</p>", "one\ntwo"),
    # Text sits on both sides of the nested edges, or a final trim would hide a doubled break.
    "nested_blocks_break_once": ("a<div><div><p>b</p></div></div>c", "a\nb\nc"),
    "a_row_stays_one_line": (
        "<table><tr><td>Alice</td><td>30</td></tr><tr><td>Bob</td><td>41</td></tr></table>",
        "Alice\t30\nBob\t41",
    ),
    "pre_keeps_its_spacing": ("<pre>def f():\n    return 1</pre>", "def f():\n    return 1"),
    "whitespace_collapses_outside_pre": ("<p>a     b\n\n   c</p>", "a b c"),
    "an_inline_tag_inside_a_block": ("<p>a <b>bold</b> word</p>", "a bold word"),
}


@pytest.mark.parametrize("name", list(TEXT_SHAPES))
def test_text_shape(name: str) -> None:
    """The text a page displays, built without a browser so the markup is exactly as written."""
    html, expected = TEXT_SHAPES[name]
    assert RenderResult(f"<html><body>{html}</body></html>").text == expected


def test_captured_text(data_url: DataUrl) -> None:
    """A browser normalises markup (it adds `<tbody>`); the captured text must still agree."""
    for name, (html, expected) in TEXT_SHAPES.items():
        page = f"<html><body>{html}</body></html>".encode()
        assert fetch(data_url(page)).text == expected, name


# Body markup -> what `main_text` must carry, and what it must never carry. Each row also
# holds to the rule the whole family of these bugs breaks: a view shows nothing `text` omits.
_PROSE = "Prose sentence about the subject. " * 5
_PAYLOAD = 'self.__next_f.push([1,"' + ("# API Reference\\n\\n" * 60) + '"])'
_THREE = "".join(f"<p>{c}</p>" for c in ("AAA " * 25, "BBB " * 25, "CCC " * 25))
MAIN_TEXT: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    # A framework's inline state is not content, however much text it holds.
    "script_payload": (
        f"<script>{_PAYLOAD}</script><div><p>{_PROSE}</p></div>",
        (_PROSE.strip(),),
        ("self.__next_f",),
    ),
    # The parser keeps a template's children in the tree, so nothing inside one is a candidate.
    "template_payload": (
        f"<template><div>{_PAYLOAD}</div></template><div><p>{_PROSE}</p></div>",
        (_PROSE.strip(),),
        ("self.__next_f",),
    ),
    # The landmark branch chooses an element by selector, so it refuses the same elements.
    "script_is_the_landmark": (
        f'<script role="main">{_PAYLOAD}</script><div><p>{_PROSE}</p></div>',
        (_PROSE.strip(),),
        ("self.__next_f",),
    ),
    "script_inside_the_block": (
        f"<div><script>{_PAYLOAD}</script><p>{_PROSE}</p></div>",
        (_PROSE.strip(),),
        ("self.__next_f",),
    ),
    # Furniture is the only element that aggregates siblings on these pages, so it stays a
    # candidate: barring it returned 1 paragraph where 3 exist.
    "form_wraps_the_page": (f"<form>{_THREE}</form>", ("AAA", "BBB", "CCC"), ()),
    "aside_holds_the_only_text": (f"<aside>{_PROSE}</aside>", (_PROSE.strip(),), ()),
    # Prose directly in `<body>`: `<body>` itself is a candidate, or only 1 sibling survives.
    "body_holds_the_prose": (_PROSE, (_PROSE.strip(),), ()),
    "body_siblings_are_one_block": (_THREE, ("AAA", "BBB", "CCC"), ()),
    # A landmark inside an element that displays no text is refused too.
    "landmark_inside_template": (
        f"<template><article>{_PAYLOAD}</article></template><div><p>{_PROSE}</p></div>",
        (_PROSE.strip(),),
        ("self.__next_f",),
    ),
    # A page marking no landmark still gets its content, not the box around it.
    "no_landmark_picks_the_densest_block": (
        (
            '<div id="nav"><a href="/a">NAV_LINK</a></div>'
            f"<div><div><p>{_PROSE * 6}</p></div></div><footer>FOOTER_TEXT</footer>"
        ),
        (_PROSE.strip(),),
        ("NAV_LINK", "FOOTER_TEXT"),
    ),
    # Furniture inside the chosen block is left out of it too, link text or not. The block
    # holds 3 paragraphs, so the choice stays on the block and cannot step past its furniture.
    "furniture_inside_the_block": (
        f"<main><nav>NAV_TEXT</nav>{_THREE}<aside>ASIDE_TEXT</aside></main>",
        ("AAA", "BBB", "CCC"),
        ("NAV_TEXT", "ASIDE_TEXT"),
    ),
}


@pytest.mark.parametrize("name", list(MAIN_TEXT))
def test_main_text(name: str) -> None:
    """``main_text`` carries the page's prose, and never anything ``text`` leaves out."""
    body, carries, never = MAIN_TEXT[name]
    page = RenderResult(f"<html><body>{body}</body></html>")
    main = page.main_text
    assert [part for part in carries if part not in main] == [], main[:200]
    assert [part for part in never if part in main] == [], main[:200]
    assert [line for line in main.splitlines() if line.strip() not in page.text] == []


# Head markup -> the date the page states and the claim it came from. Structured data is
# trusted first, then a date meta tag, then a <time> element. No claim, or a string that is
# no date, gives `None`.
_DATES = (
    (
        '<script type="application/ld+json">'
        '{"@type":"Article","datePublished":"2024-05-02T10:11:12Z"}</script>'
    ),
    '<meta property="article:published_time" content="2023-01-09T08:00:00Z">',
    '<meta name="date" content="2022-12-31">',
    '<time datetime="2021-07-04">July 4</time>',
)
PUBLISHED: dict[str, tuple[str, Published | None]] = {
    "json_ld": (_DATES[0], Published(date="2024-05-02", source="json_ld")),
    "meta_property": (_DATES[1], Published(date="2023-01-09", source="meta")),
    "meta_name": (_DATES[2], Published(date="2022-12-31", source="meta")),
    "time_element": (_DATES[3], Published(date="2021-07-04", source="time")),
    "structured_data_wins": ("".join(_DATES), Published(date="2024-05-02", source="json_ld")),
    "no_date_stated": ("", None),
    "a_string_that_is_no_date": ('<meta name="date" content="spring 2024">', None),
}


@pytest.mark.parametrize("name", list(PUBLISHED))
def test_published(name: str) -> None:
    """A stated date is reported with the claim it came from, and it survives a snapshot."""
    head, expected = PUBLISHED[name]
    page = RenderResult(f"<html><head>{head}</head><body><p>x</p></body></html>")
    assert page.published == reloaded(page).published == expected

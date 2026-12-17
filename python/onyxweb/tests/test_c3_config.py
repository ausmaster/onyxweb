"""C3 config — a knob through any entry path validates, lands, and takes effect.

The entry paths are ``ClientConfig.from_flat`` (what ``Client(**kw)`` runs), ``ONYXWEB_*``
environment variables, ``update_config(**kw)``, ``update_config(config=...)``, assignment
through the live ``client.config`` view, and the presets. A preset is a bundle of flat kwargs.

General checks, each over a corpus:

- ``OUTCOMES``: a config call gives its stored outcome. The outcome is the config it builds
  (as its change from the defaults), the value it holds, or the error it raises.

- ``FLAT_KWARGS``: every entry path changes the config exactly as ``from_flat`` does.

- ``LAUNCH_ONLY_KWARGS``: a field fixed once Chrome runs refuses a runtime change, by any
  route, and stays put.

- ``EFFECTS``: a knob set on any entry path shows on the next fetch, on a tab that already
  exists. It shows as it does when the client is built with it.

- ``FETCHES``: a client and a fetch, and what the page and the server saw. Per-fetch settings
  override or add to the client's, and a ``Referer`` travels as the navigation referrer.

- ``PROXIES``: the proxy carries the page, authenticates, and moves at runtime.

A case is an input. Launch flags, the launch and screenshot bounds, the profile directory, a
site with no https, and logging are written tests. Each needs its own launch or interpreter.
"""

from __future__ import annotations

from asyncio import run
from base64 import b64encode
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from json import dumps, loads
from os import environ
from pathlib import Path
from re import escape, sub
from subprocess import run as run_process
from sys import executable
from tempfile import TemporaryDirectory, gettempdir
from threading import Lock, Thread
from typing import Any, Final
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
from conftest import check_stored, clip
from onyxweb import _LAUNCH_ONLY_FIELDS, AsyncClient, Client, OnyxwebError, RenderResult
from onyxweb.config import (
    _FLAT_KWARG_PATHS,
    _FORBIDDEN_HEADERS,
    _TOP_LEVEL_KWARGS,
    ChromeConfig,
    ClientConfig,
    EmulationConfig,
    FetchConfig,
    NetworkConfig,
    ScreenshotConfig,
    ScriptsConfig,
    UserAgentMetadata,
    ViewportConfig,
)
from onyxweb.presets import full, shell
from psutil import Process
from pydantic import BaseModel
from pytest_httpserver import HTTPServer
from werkzeug.datastructures import Headers

NEVER_FETCHED: Final[str] = "http://127.0.0.1:9/"  # validation stops these calls before Chrome
_NOT_CONFIG: Final[tuple[str, ...]] = ("ONYXWEB_PKG_DIR", "ONYXWEB_LOG")  # read by onyxweb itself


@pytest.fixture(scope="module", autouse=True)
def _clean_env() -> Iterator[None]:
    """Drop ``ONYXWEB_*`` config variables a developer shell may set, so defaults hold."""
    with pytest.MonkeyPatch.context() as mp:
        for name in list(environ):
            if name.startswith("ONYXWEB_") and name not in _NOT_CONFIG:
                mp.delenv(name)
        yield


@dataclass(frozen=True)
class Clients:
    """Open clients no input fetches with; each runtime entry path changes its own."""

    updated: Client  # update_config inputs change this one
    assigned: Client  # assignment inputs change this one
    aio: AsyncClient  # only refused changes reach this one, so its config never moves


@pytest.fixture(scope="module")
def clients() -> Iterator[Clients]:
    """Give the 3 clients, launched once a module."""
    made = Clients(Client(concurrency=1), Client(concurrency=1), AsyncClient())
    try:
        yield made
    finally:
        made.updated.close()
        made.assigned.close()
        run(made.aio.aclose())


def _plain(value: object) -> object:
    """Give a value as its stored form reads back: tuples become lists."""
    return loads(dumps(value))


def _changes(after: dict[str, Any], before: dict[str, Any], at: str = "") -> dict[str, Any]:
    """Give every leaf of ``after`` that differs from ``before``, by its dotted path."""
    changed: dict[str, Any] = {}
    for key, value in after.items():
        path = f"{at}{key}"
        old = before.get(key) if isinstance(before, dict) else None
        if isinstance(value, dict) and isinstance(old, dict):
            changed |= _changes(value, old, f"{path}.")
        elif value != old:
            changed[path] = value
    return changed


def _built(config: ClientConfig) -> dict[str, Any]:
    """Give what a config sets beyond the defaults."""
    return _changes(config.model_dump(mode="json"), ClientConfig().model_dump(mode="json"))


_META: Final[dict[str, Any]] = {
    "platform": "Windows",
    "platform_version": "",
    "architecture": "x86",
    "model": "",
    "mobile": False,
}
# Flat kwarg -> a value other than its default.
FLAT_KWARGS: Final[dict[str, Any]] = {
    "concurrency": 3,
    "wait_until": "domcontentloaded",
    "wait_after_ms": 7,
    "wait_after_post_load_ms": 7,
    "bypass_anti_bot": True,
    "capture_console_level": "all",
    "hash_navigation": "continue",
    "viewport": (640, 480),
    "device_scale_factor": 2.0,
    "mobile": True,
    "user_agent": "Table/1.0",
    "user_agent_metadata": _META,
    "proxy": "http://127.0.0.1:9",
    "proxy_bypass_list": "<-loopback>",
    "extra_headers": {"X-Table": "1"},
    "ignore_https_errors": False,
    "block_urls": ["*://*/*.png"],
    "disable_cache": True,
    "offline": True,
    "latency_ms": 5.0,
    "download_bps": 1000,
    "upload_bps": 1000,
    "locale": "fr-FR",
    "timezone": "Asia/Tokyo",
    "geolocation": (1.5, 2.5),
    "prefers_color_scheme": "dark",
    "javascript_enabled": False,
    "scripts": {"on_load": ["1"]},
    "include_shadow_dom": True,
    "include_iframes": True,
    "navigation_timeout_ms": 1234,
    "launch_timeout_ms": 1234,
    "screenshot_timeout_ms": 1234,
    "queue_timeout_ms": 1234,
    "chrome_path": "/nonexistent/chrome",
    "chrome_args": ["--table"],
    "user_data_dir": "/tmp/onyxweb-table",  # noqa: S108  # table data; no client launches with it
    "headless": False,
    "engine": "full",
    "sandbox": False,
}
# Fixed once Chrome is running: changing one at runtime must raise.
LAUNCH_ONLY_KWARGS: Final[frozenset[str]] = frozenset(
    {
        "concurrency",
        "ignore_https_errors",
        "launch_timeout_ms",
        "chrome_path",
        "chrome_args",
        "user_data_dir",
        "headless",
        "engine",
        "sandbox",
    }
)
ENTRIES: Final[tuple[str, ...]] = ("env", "update_config", "setattr")


def _field_path(kwarg: str) -> tuple[str, ...]:
    """Give the config field a flat kwarg sets: ``("network", "proxy")``, or itself at top."""
    return _FLAT_KWARG_PATHS.get(kwarg, (kwarg,))


def _env_vars(kwarg: str, value: Any) -> dict[str, str]:
    """Give the ``ONYXWEB_*`` variables that set a flat kwarg; complex values are JSON."""
    if kwarg == "viewport":
        return {"ONYXWEB_VIEWPORT__WIDTH": str(value[0]), "ONYXWEB_VIEWPORT__HEIGHT": str(value[1])}
    name = "ONYXWEB_" + "__".join(_field_path(kwarg)).upper()
    if isinstance(value, bool):
        return {name: str(value).lower()}
    if isinstance(value, dict | list | tuple):
        return {name: dumps(value)}
    return {name: str(value)}


def _assign(client: Client | AsyncClient, kwarg: str, value: Any) -> None:
    """Set a flat kwarg by assignment through the live ``client.config`` view."""
    if kwarg == "viewport":
        client.config.viewport.width = value[0]
        client.config.viewport.height = value[1]
        return
    *parents, name = _field_path(kwarg)
    view = client.config
    for part in parents:
        view = getattr(view, part)
    setattr(view, name, value)


@pytest.mark.parametrize(
    ("kwarg", "entry"),
    [
        (kwarg, entry)
        for kwarg in FLAT_KWARGS
        for entry in ENTRIES
        if not (kwarg in LAUNCH_ONLY_KWARGS and entry != "env")
    ],
)
def test_entries(clients: Clients, kwarg: str, entry: str) -> None:
    """Every entry path changes the config exactly as ``from_flat`` does, and nothing else.

    A runtime entry changes its client's config from what it held before.
    """
    value = FLAT_KWARGS[kwarg]
    expected = _built(ClientConfig.from_flat(**{kwarg: value}))
    assert expected, "the value is the default"
    if entry == "env":
        assert _env_built(_env_vars(kwarg, value), ClientConfig) == [expected]
        return
    client = clients.updated if entry == "update_config" else clients.assigned
    before = client.config.model_dump(mode="json")
    if entry == "update_config":
        client.update_config(**{kwarg: value})
    else:
        _assign(client, kwarg, value)
    assert _changes(client.config.model_dump(mode="json"), before) == expected


def _load_snapshot(text: str) -> object:
    """Load a snapshot file holding ``text``."""
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "bad.json"
        path.write_text(text)
        return RenderResult.load(path)


_VALID_PATTERNS: Final[list[str]] = [
    "*://*.doubleclick.net/*",
    "*://*:*/blocked.png",
    "https://example.com/*",
    "http://127.0.0.1:*/x",
    "HTTP://X/*",
    "data:*",
    "*:*",
]
# Python forbids a key twice across ** spreads, so a caller merges the dict first.
_OVERRIDE: Final[str] = "shell.stealth.BASIC with user_agent pre-merged"
PRESETS: Final[dict[str, dict[str, Any]]] = {
    "shell.stealth.BASIC": shell.stealth.BASIC,
    "shell.stealth.FINGERPRINT": shell.stealth.FINGERPRINT,
    "shell.recon.FAST": shell.recon.FAST,
    "shell.archival.FULL_PAGE": shell.archival.FULL_PAGE,
    # Real Chrome is the stealth, so the full preset ships no patches and no UA override.
    "full.stealth.BASIC": full.stealth.BASIC,
    _OVERRIDE: {**shell.stealth.BASIC, "user_agent": "MyBot/9.9"},
}
FORBIDDEN: Final[tuple[str, ...]] = (
    "Cookie",
    "Cookie2",
    "Set-Cookie",
    "Host",
    "Origin",
    "Content-Length",
    "Transfer-Encoding",
    "Connection",
)
# Every place extra_headers enters; a per-call kwarg sends the name lowercased.
_HEADER_ENTRIES: Final[dict[str, Callable[[Clients, dict[str, str]], object]]] = {
    "fetch_config": lambda c, h: FetchConfig(extra_headers=h),
    "screenshot_config": lambda c, h: ScreenshotConfig(extra_headers=h),
    "from_flat": lambda c, h: ClientConfig.from_flat(extra_headers=h),
    "update_config": lambda c, h: c.aio.update_config(extra_headers=h),
    "fetch_kwarg": lambda c, h: c.updated.fetch(NEVER_FETCHED, extra_headers=h),
}


def _send_header(
    entry: Callable[[Clients, dict[str, str]], object], header: str, c: Clients
) -> object:
    return entry(c, {header: "v"})


Call = Callable[[Clients], object]


def _preset(kwargs: dict[str, Any]) -> Call:
    """Give the call that builds a preset's config."""
    return lambda _c: _built(ClientConfig.from_flat(**kwargs))


OUTCOMES: Final[dict[str, Call]] = {
    # What each model holds when nothing is set.
    "defaults_client": lambda _c: ClientConfig(),
    "defaults_fetch": lambda _c: FetchConfig(),
    "defaults_screenshot": lambda _c: ScreenshotConfig(),
    "defaults_ua_metadata": lambda _c: UserAgentMetadata(**_META),
    # Every flat kwarg at once, and every shipped preset.
    "every_flat_kwarg": lambda _c: _built(ClientConfig.from_flat(**FLAT_KWARGS)),
    **{f"preset_{name}": _preset(kwargs) for name, kwargs in PRESETS.items()},
    # A flat kwarg sets its own field; the environment still fills the rest of its section,
    # and an explicit argument beats the environment.
    "explicit_beats_env": lambda _c: _env_built(
        {"ONYXWEB_CONCURRENCY": "99", "ONYXWEB_VIEWPORT__WIDTH": "2560"},
        lambda: ClientConfig(concurrency=7),
    ),
    "env_fills_the_rest_of_a_section": lambda _c: _env_built(
        {"ONYXWEB_CHROME__SANDBOX": "false"},
        lambda: ClientConfig.from_flat(engine="full"),
        lambda: ClientConfig.from_flat(engine="full", sandbox=True),
    ),
    # Snapshots a caller loads must be ours.
    "snapshot_not_json": lambda _c: _load_snapshot("not json at all"),
    "snapshot_without_the_marker": lambda _c: _load_snapshot('{"html": "<p>x</p>"}'),
    "snapshot_from_a_newer_version": lambda _c: _load_snapshot('{"onyxweb_snapshot": 99}'),
    # Values the models refuse, and the fix the message names.
    "viewport_zero": lambda _c: ViewportConfig(width=0),
    "viewport_negative": lambda _c: ViewportConfig(width=-1),
    "network_unknown_field": lambda _c: NetworkConfig.model_validate({"usr_agent": "oops"}),
    "scripts_unknown_field": lambda _c: ScriptsConfig.model_validate({"on_navigation": ["x"]}),
    "ua_metadata_unknown_field": lambda _c: UserAgentMetadata.model_validate(
        {**_META, "nonsense": "x"}
    ),
    "ua_metadata_missing_fields": lambda _c: UserAgentMetadata.model_validate({}),
    "color_scheme_unknown": lambda _c: EmulationConfig.model_validate(
        {"prefers_color_scheme": "sepia"}
    ),
    "engine_unknown": lambda _c: ChromeConfig.model_validate({"engine": "turbo"}),
    "console_level_unknown": lambda _c: ClientConfig.model_validate(
        {"capture_console_level": "invalid"}
    ),
    "hash_navigation_unknown": lambda _c: FetchConfig.model_validate(
        {"hash_navigation": "sideways"}
    ),
    "queue_timeout_zero": lambda _c: ClientConfig.from_flat(queue_timeout_ms=0),
    "screenshot_format_unknown": lambda _c: ScreenshotConfig.model_validate({"format": "tiff"}),
    "screenshot_quality_over_100": lambda _c: ScreenshotConfig(format="jpeg", quality=150),
    "screenshot_kwarg_checked_before_navigating": lambda c: c.updated.screenshot(
        NEVER_FETCHED, format="tiff"
    ),
    # Calls shaped wrong.
    "client_positional_argument": lambda _c: Client("x"),
    "async_client_positional_argument": lambda _c: AsyncClient("x"),
    "client_config_and_kwargs": lambda _c: Client(config=ClientConfig(), user_agent="x"),
    "async_client_config_and_kwargs": lambda _c: AsyncClient(config=ClientConfig(), user_agent="x"),
    "update_config_positional_argument": lambda c: c.aio.update_config("x"),
    "update_config_config_and_kwargs": lambda c: c.aio.update_config(
        config=ClientConfig(), user_agent="x"
    ),
    "from_flat_unknown_kwarg": lambda _c: ClientConfig.from_flat(nonsense_key=1),
    "update_config_unknown_kwarg": lambda c: c.aio.update_config(nonsense_key=1),
    "from_flat_viewport_not_a_pair": lambda _c: ClientConfig.from_flat(viewport=5),
    "update_config_viewport_not_a_pair": lambda c: c.aio.update_config(viewport=5),
    "update_config_scripts_not_a_dict": lambda c: c.aio.update_config(scripts=5),
    "fetch_unknown_kwarg": lambda c: c.updated.fetch(NEVER_FETCHED, nonsense=1),
    "screenshot_unknown_kwarg": lambda c: c.updated.screenshot(NEVER_FETCHED, nonsense=1),
    # Chrome parses each block_urls entry as a URLPattern, which needs a scheme; a bare glob
    # made every fetch fail with a raw CDP error.
    "block_url_without_scheme_in_network_config": lambda _c: NetworkConfig(
        block_urls=["*doubleclick*"]
    ),
    "block_url_without_scheme_in_fetch_config": lambda _c: FetchConfig(block_urls=["*/x.png"]),
    "block_url_without_scheme_via_from_flat": lambda _c: ClientConfig.from_flat(
        block_urls=["example.com/*"]
    ),
    "block_url_without_scheme_via_update_config": lambda c: c.aio.update_config(
        block_urls=["*.png"]
    ),
    "block_url_without_scheme_via_fetch_kwarg": lambda c: c.updated.fetch(
        NEVER_FETCHED, block_urls=["/x.png"]
    ),
    # Input beside those rules passes unchanged. Referer travels as the navigation referrer,
    # so it is not forbidden.
    "referer_header": lambda _c: FetchConfig(extra_headers={"Referer": "http://foo.bar/"}),
    "ordinary_headers": lambda _c: FetchConfig(
        extra_headers={"X-Custom": "ok", "User-Agent": "Bot/1.0", "DNT": "1"}
    ),
    "url_patterns_with_a_scheme_in_network_config": lambda _c: NetworkConfig(
        block_urls=_VALID_PATTERNS
    ),
    "url_patterns_with_a_scheme_in_fetch_config": lambda _c: FetchConfig(
        block_urls=_VALID_PATTERNS
    ),
    "blank_block_urls_are_dropped": lambda _c: NetworkConfig(block_urls=["", "  ", "*://a/*"]),
    # A header Chromium would drop is refused wherever extra_headers enter.
    **{
        f"forbidden_header_{header.lower()}_via_{entry}": partial(
            _send_header, send, header.lower() if entry == "fetch_kwarg" else header
        )
        for header in FORBIDDEN
        for entry, send in _HEADER_ENTRIES.items()
    },
}


def _env_built(
    variables: dict[str, str], *builds: Callable[[], ClientConfig]
) -> list[dict[str, Any]]:
    """Build with these ``ONYXWEB_*`` variables set; give each config's change from the defaults.

    The defaults are read without the variables.
    """
    defaults = ClientConfig().model_dump(mode="json")
    with pytest.MonkeyPatch.context() as mp:
        for name, value in variables.items():
            mp.setenv(name, value)
        built = [build() for build in builds]
    return [_changes(config.model_dump(mode="json"), defaults) for config in built]


def _message(error: BaseException) -> str:
    """Give an error's message as stored, with a temporary directory named ``{tmp}``.

    The line holding pydantic's link, which names its version, is left out.
    """
    text = "\n".join(
        line for line in str(error).splitlines() if "errors.pydantic.dev" not in line
    ).strip()
    return sub(
        escape(gettempdir()) + r"/tmp\w+",  # noqa: S108  # a pattern for temp names, opens nothing
        "{tmp}",
        text,
    )


@pytest.mark.parametrize("name", list(OUTCOMES))
def test_outcomes(clients: Clients, name: str) -> None:
    """A config call gives its stored outcome: what it builds or holds, or what it raises."""
    try:
        value = OUTCOMES[name](clients)
    except Exception as error:  # noqa: BLE001  # a refused input's error is its outcome
        shown: object = {"raised": type(error).__name__, "message": _message(error)}
    else:
        if isinstance(value, BaseModel):
            value = value.model_dump(mode="json")
        shown = {"value": clip(_plain(value))}
    check_stored("c3", name, shown)


def test_round_trips(clients: Clients) -> None:
    """A config holding every flat kwarg survives a dump and a JSON trip, through the view too."""
    config = ClientConfig.from_flat(**FLAT_KWARGS)
    assert isinstance(config.network.user_agent_metadata, UserAgentMetadata)
    assert isinstance(config.scripts, ScriptsConfig)
    assert ClientConfig.model_validate(config.model_dump()) == config
    assert ClientConfig.model_validate_json(config.model_dump_json()) == config
    view = clients.updated.config
    assert (
        ClientConfig.model_validate_json(view.model_dump_json()).model_dump() == view.model_dump()
    )
    # A snapshot is detached from the client it came from.
    whole, network = clients.assigned.config.snapshot(), clients.assigned.config.network.snapshot()
    assert isinstance(whole, ClientConfig)
    assert isinstance(network, NetworkConfig)
    whole.network.user_agent = network.user_agent = "SNAPSHOT_EDIT"
    assert clients.assigned.config.network.user_agent != "SNAPSHOT_EDIT"


@pytest.mark.parametrize("entry", ["update_config", "update_config_object", "setattr"])
@pytest.mark.parametrize("kind", ["Client", "AsyncClient"])
@pytest.mark.parametrize("kwarg", sorted(LAUNCH_ONLY_KWARGS))
def test_launch_only(clients: Clients, kwarg: str, kind: str, entry: str) -> None:
    """A launch-only field refuses a runtime change by any route, and the config stays put."""
    client = clients.updated if kind == "Client" else clients.aio
    value = FLAT_KWARGS[kwarg]
    *parents, name = _field_path(kwarg)
    before = client.config.model_dump()
    dotted = escape(".".join(_field_path(kwarg)))
    with pytest.raises(ValueError, match=f"launch-only field '{dotted}'.*Create a new {kind} "):
        if entry == "update_config":
            client.update_config(**{kwarg: value})
        elif entry == "update_config_object":
            changed = client.config.snapshot()
            target = changed
            for part in parents:
                target = getattr(target, part)
            setattr(target, name, value)
            client.update_config(config=changed)
        else:
            _assign(client, kwarg, value)
    assert client.config.model_dump() == before


def _shipped_presets() -> set[str]:
    """Give every ``engine.purpose.NAME`` bundle in ``onyxweb.presets``, as the CLI lists them."""
    names: set[str] = set()
    for engine in (full, shell):
        for purpose in engine.__all__:
            module = getattr(engine, purpose)
            for attr in dir(module):
                value = getattr(module, attr)
                # A preset pins its engine; that skips parts like BASIC_UA_METADATA.
                if attr.isupper() and isinstance(value, dict) and "engine" in value:
                    names.add(f"{engine.__name__.rsplit('.', 1)[-1]}.{purpose}.{attr}")
    return names


def test_tables() -> None:
    """The corpora list what the code holds.

    That is every flat kwarg, launch-only field, forbidden header and shipped preset.
    """
    assert set(FLAT_KWARGS) == {"viewport", "scripts", *_TOP_LEVEL_KWARGS, *_FLAT_KWARG_PATHS}
    assert {_field_path(k) for k in LAUNCH_ONLY_KWARGS} == set(_LAUNCH_ONLY_FIELDS)
    assert {h.lower() for h in FORBIDDEN} == set(_FORBIDDEN_HEADERS)
    assert set(PRESETS) - {_OVERRIDE} == _shipped_presets()


# A page that shows every knob below: an image to block, a console.log, and an open shadow
# root. The root's marker is put together at run time, so the source cannot match.
_PROBE_PAGE: Final[str] = (
    "<html><body><div id='host'></div><img src='/blocked.png'><script>"
    "console.log('PROBE_LOG');"
    "document.getElementById('host').attachShadow({mode:'open'})"
    ".innerHTML='<b>'+'SHADOW_'+'PROBE</b>';"
    "</script></body></html>"
)
# Read back in the page after load, 1 value per knob that has no wire signal.
_PROBE_JS: Final[str] = (
    "({locale: Intl.DateTimeFormat().resolvedOptions().locale,"
    " nav_language: navigator.language,"
    " timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,"
    " width: innerWidth,"
    " scheme: [matchMedia('(prefers-color-scheme: dark)').matches,"
    " matchMedia('(prefers-color-scheme: light)').matches],"
    " scripts: {new_document: window.__newdoc || null, dom_content_loaded: window.__dcl || null,"
    " load: window.__load || null, isolated_dom: document.documentElement.dataset.iso || null,"
    " isolated_global: window.__iso || null, url_scoped_hit: window.__hit || null,"
    " url_scoped_miss: window.__miss || null}})"
)
_PROBE_META: Final[dict[str, Any]] = {
    "brands": [{"brand": "ProbeBrand", "version": "99"}],
    "platform": "Windows",
    "platform_version": "10.0.0",
    "architecture": "x86",
    "model": "",
    "mobile": True,
}
_PROBE_SCRIPTS: Final[dict[str, Any]] = {
    "on_new_document": ["window.__newdoc = 'ran'"],
    "on_dom_content_loaded": ["window.__dcl = 'ran'"],
    "on_load": ["window.__load = 'ran'"],
    # Runs before <html> exists, so it marks the shared DOM once the document is parsed.
    "isolated_world": [
        "window.__iso = 'ran';"
        "document.addEventListener('DOMContentLoaded',"
        " () => { document.documentElement.dataset.iso = 'ran'; })"
    ],
    "url_scoped": {"/probe": ["window.__hit = 'ran'"], "/elsewhere": ["window.__miss = 'ran'"]},
}


@dataclass(frozen=True)
class Probe:
    """What 1 fetch showed: the page, in-page readings, and the requests it made."""

    html: str
    js: dict[str, Any]
    console: list[str]
    wire: Headers  # headers of the page request
    hits: Counter[str]  # requests per path during the fetch
    referers: dict[str, str | None]  # the Referer each path's last request carried


def _read(r: RenderResult, server: HTTPServer, seen: int, path: str) -> Probe:
    requests = [req for req, _ in server.log[seen:]]
    page = next(req for req in requests if req.path == path)
    return Probe(
        html=r.html,
        js=r.post_load_results[0],
        console=[m.text for m in r.console_messages],
        wire=page.headers,
        hits=Counter(req.path for req in requests),
        referers={req.path: req.headers.get("Referer") for req in requests},
    )


# Knob -> (value, what to read off a Probe). All knobs apply together.
EFFECTS: Final[dict[str, tuple[Any, Callable[[Probe], Any]]]] = {
    "user_agent": ("ProbeUA/1.0", lambda p: p.wire.get("User-Agent")),
    "user_agent_metadata": (
        _PROBE_META,
        lambda p: (
            p.wire.get("Sec-Ch-Ua-Platform"),
            p.wire.get("Sec-Ch-Ua-Mobile"),
            "ProbeBrand" in (p.wire.get("Sec-Ch-Ua") or ""),
        ),
    ),
    "extra_headers": ({"X-Probe": "on"}, lambda p: p.wire.get("X-Probe")),
    "block_urls": (["*://*:*/blocked.png"], lambda p: p.hits["/blocked.png"]),
    # Intl, navigator.language and the wire header must all agree with the knob.
    "locale": (
        "fr-FR",
        lambda p: (p.js["locale"], p.js["nav_language"], p.wire.get("Accept-Language")),
    ),
    "timezone": ("Asia/Tokyo", lambda p: p.js["timezone"]),
    "viewport": ((640, 480), lambda p: p.js["width"]),
    "prefers_color_scheme": ("dark", lambda p: p.js["scheme"]),
    "scripts": (_PROBE_SCRIPTS, lambda p: p.js["scripts"]),
    "capture_console_level": ("all", lambda p: "PROBE_LOG" in p.console),
    "include_shadow_dom": (True, lambda p: "SHADOW_PROBE" in p.html),
}
EFFECT_ENTRIES: Final[tuple[str, ...]] = (
    "constructor",
    "constructor_config",
    "env",
    "update_config",
    "update_config_object",
    "setattr",
    "async_update_config",
)


@pytest.fixture(scope="module")
def observed() -> Iterator[dict[str, Probe]]:
    """Give 1 probe per entry path, plus a baseline from an untouched client.

    Each runtime entry fetches before the change, so the change must reach a tab that already
    exists rather than one made after it.
    """
    knobs = {name: value for name, (value, _) in EFFECTS.items()}
    whole = ClientConfig.from_flat(concurrency=1, **knobs)
    probes: dict[str, Probe] = {}
    with HTTPServer() as server:
        server.expect_request("/probe").respond_with_data(_PROBE_PAGE, content_type="text/html")
        server.expect_request("/blocked.png").respond_with_data(b"", content_type="image/png")

        def probe(client: Client) -> Probe:
            seen = len(server.log)
            r = client.fetch(server.url_for("/probe"), post_load_scripts=[_PROBE_JS])
            return _read(r, server, seen, "/probe")

        def changed(apply: Callable[[Client], None]) -> Probe:
            with Client(concurrency=1) as client:
                before = probe(client)
                apply(client)
                probes.setdefault("baseline", before)
                return probe(client)

        probes["update_config"] = changed(lambda c: c.update_config(**knobs))
        probes["update_config_object"] = changed(lambda c: c.update_config(config=whole))

        def assign_each(client: Client) -> None:
            for kwarg, value in knobs.items():
                _assign(client, kwarg, value)

        probes["setattr"] = changed(assign_each)
        with Client(concurrency=1, **knobs) as client:
            probes["constructor"] = probe(client)
        with Client(config=whole) as client:
            probes["constructor_config"] = probe(client)
        with pytest.MonkeyPatch.context() as mp:
            for kwarg, value in knobs.items():
                for name, text in _env_vars(kwarg, value).items():
                    mp.setenv(name, text)
            with Client(concurrency=1) as client:
                probes["env"] = probe(client)

        async def async_changed() -> Probe:
            async with AsyncClient(concurrency=1) as ac:
                await ac.fetch(server.url_for("/probe"))
                ac.update_config(**knobs)
                seen = len(server.log)
                r = await ac.fetch(server.url_for("/probe"), post_load_scripts=[_PROBE_JS])
                return _read(r, server, seen, "/probe")

        probes["async_update_config"] = run(async_changed())
        yield probes


@pytest.mark.parametrize("entry", EFFECT_ENTRIES)
@pytest.mark.parametrize("knob", list(EFFECTS))
def test_effects(observed: dict[str, Probe], knob: str, entry: str) -> None:
    """A knob set on any entry path shows on the next fetch, as stored, and the default does not."""
    _, read = EFFECTS[knob]
    shown = _plain(read(observed[entry]))
    assert shown != _plain(read(observed["baseline"])), "the default already shows it"
    check_stored("c3", f"effect_{knob}", shown)


_MERGE_PAGE: Final[str] = (
    "<html><body><img src='/beacon/base.png'><img src='/beacon/call.png'>"
    "<img src='/beacon/free.png'>"
    "<script>window.__order = (window.__order || []).concat('page');</script></body></html>"
)
_MERGE_JS: Final[str] = "({order: window.__order || null, referrer: document.referrer})"


def _push(label: str) -> str:
    return f"window.__order = (window.__order || []).concat('{label}');"


def _referer(p: Probe) -> object:
    """Give the Referer the server saw, and ``document.referrer`` in the page."""
    return p.wire.get("Referer"), p.js["referrer"]


def _headers(*names: str) -> Callable[[Probe], object]:
    return lambda p: [p.wire.get(name) for name in names]


@dataclass(frozen=True)
class Fetch:
    """Client kwargs, fetch kwargs, and what to read off the page. ``{origin}`` is the server."""

    client: dict[str, Any]
    fetch: dict[str, Any]
    read: Callable[[Probe], object]


FETCHES: Final[dict[str, Fetch]] = {
    "headers_per_call_override_the_client": Fetch(
        {"extra_headers": {"X-Base": "base", "X-Both": "base"}},
        {"extra_headers": {"X-Both": "call", "X-Call": "call"}},
        _headers("X-Base", "X-Both", "X-Call"),
    ),
    "block_urls_per_call_add_to_the_client": Fetch(
        {"block_urls": ["*://*:*/beacon/base.png"]},
        {"block_urls": ["*://*:*/beacon/call.png"]},
        lambda p: [p.hits[f"/beacon/{b}.png"] for b in ("base", "call", "free")],
    ),
    "scripts_per_call_run_once_after_the_client_before_the_page": Fetch(
        {"scripts": {"on_new_document": [_push("base")]}},
        {"scripts": [_push("call1"), _push("call2")]},
        lambda p: p.js["order"],
    ),
    # Chrome refuses a cross-origin Referer set as a header, so it goes to Page.navigate.
    "referer_cross_origin": Fetch({}, {"extra_headers": {"Referer": "http://foo.bar/X"}}, _referer),
    "referer_same_origin": Fetch({}, {"extra_headers": {"Referer": "{origin}/sibling"}}, _referer),
    "referer_lowercase_key": Fetch(
        {}, {"extra_headers": {"referer": "http://foo.bar/lc"}}, _referer
    ),
    "referer_from_the_client": Fetch(
        {"extra_headers": {"Referer": "http://foo.bar/base"}}, {}, _referer
    ),
    # Only the navigation carries it. The page's own image names the page, as in any browser.
    "referer_from_the_client_and_the_page_s_image": Fetch(
        {"extra_headers": {"Referer": "http://foo.bar/base"}},
        {},
        lambda p: [_referer(p), urlsplit(p.referers["/beacon/free.png"] or "").hostname],
    ),
    # The DOMContentLoaded race must keep the navigate referrer.
    "referer_with_domcontentloaded": Fetch(
        {},
        {"extra_headers": {"Referer": "http://ref.example/x"}, "wait_until": "domcontentloaded"},
        _referer,
    ),
    # Metadata alone must reach the wire: the UA override once ran only beside a user agent.
    "ua_metadata_alone": Fetch(
        {"user_agent_metadata": {**_META, "brands": [{"brand": "OnlyMetaBrand", "version": "77"}]}},
        {},
        _headers("Sec-Ch-Ua", "Sec-Ch-Ua-Platform"),
    ),
}


def _fill(value: Any, origin: str) -> Any:
    """Replace ``{origin}`` inside strings, lists, tuples and dicts."""
    if isinstance(value, str):
        return value.replace("{origin}", origin)
    if isinstance(value, dict):
        return {k: _fill(v, origin) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(_fill(v, origin) for v in value)
    return value


@pytest.mark.parametrize("name", list(FETCHES))
def test_fetches(httpserver: HTTPServer, name: str) -> None:
    """What the page and the server saw of a client and a fetch is the stored reading."""
    row = FETCHES[name]
    httpserver.expect_request("/merge").respond_with_data(_MERGE_PAGE, content_type="text/html")
    for beacon in ("base", "call", "free"):
        httpserver.expect_request(f"/beacon/{beacon}.png").respond_with_data(b"")
    origin = httpserver.url_for("/").rstrip("/")
    with Client(concurrency=1, **row.client) as client:
        r = client.fetch(
            httpserver.url_for("/merge"), post_load_scripts=[_MERGE_JS], **_fill(row.fetch, origin)
        )
    shown = dumps(row.read(_read(r, httpserver, 0, "/merge"))).replace(origin, "{origin}")
    check_stored("c3", f"fetch_{name}", loads(shown))


_BYPASS: Final[str] = "<-loopback>"  # drop the loopback bypass, so localhost goes through


@dataclass
class ProxyState:
    """What 1 local forward proxy demanded and relayed."""

    credentials: tuple[str, str] | None  # the Basic credentials it demands, if any
    page: bytes | None = None  # served for every plain-http request instead of relaying it
    forwarded: list[str] = field(default_factory=list)  # absolute URIs it relayed
    tunnels: list[str] = field(default_factory=list)  # hosts of the https tunnels it refused
    lock: Lock = field(default_factory=Lock)


def _proxy_handler(state: ProxyState) -> type[BaseHTTPRequestHandler]:
    class Proxy(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:
            pass

        def _reply(self, status: int, body: bytes, headers: dict[str, str]) -> None:
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
            if state.credentials is not None:
                token = b64encode(":".join(state.credentials).encode()).decode()
                if self.headers.get("Proxy-Authorization") != f"Basic {token}":
                    self._reply(407, b"proxy auth required", {"Proxy-Authenticate": "Basic"})
                    return
            with state.lock:
                state.forwarded.append(self.path)
            if state.page is not None:
                self._reply(200, state.page, {"Content-Type": "text/html"})
                return
            try:
                with urlopen(self.path, timeout=5) as upstream:  # noqa: S310
                    content_type = upstream.headers.get("Content-Type", "text/html")
                    self._reply(upstream.status, upstream.read(), {"Content-Type": content_type})
            except OSError:
                self._reply(502, b"", {})

        def do_CONNECT(self) -> None:
            with state.lock:
                state.tunnels.append(self.path.rsplit(":", 1)[0])
            self._reply(502, b"", {})

    return Proxy


@pytest.fixture
def start_proxy() -> Iterator[Callable[[tuple[str, str] | None], tuple[str, ProxyState]]]:
    """Start local forward proxies on demand; each gives its URL and state."""
    servers: list[ThreadingHTTPServer] = []

    def start(credentials: tuple[str, str] | None) -> tuple[str, ProxyState]:
        state = ProxyState(credentials)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _proxy_handler(state))
        servers.append(server)
        Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}", state

    yield start
    for server in servers:
        server.shutdown()


@dataclass(frozen=True)
class ProxyStep:
    """1 fetch through the proxy named."""

    proxy: str
    fetch: dict[str, Any] = field(default_factory=dict)
    status: int = 200  # 407 when the proxy refuses the credentials


@dataclass(frozen=True)
class ProxyRun:
    """Proxies by name with the credentials each demands, what the client sends, the fetches."""

    demands: dict[str, tuple[str, str] | None]
    sends: str | None  # userinfo in the proxy URL, percent-encoded
    steps: tuple[ProxyStep, ...]


PROXIES: Final[dict[str, ProxyRun]] = {
    "carries_the_page": ProxyRun({"a": None}, None, (ProxyStep("a"),)),
    "authenticates_with_credentials": ProxyRun(
        {"a": ("bob", "s3cr3t")}, "bob:s3cr3t", (ProxyStep("a"),)
    ),
    "decodes_percent_encoded_credentials": ProxyRun(
        {"a": ("us er", "p@ss")}, "us%20er:p%40ss", (ProxyStep("a"),)
    ),
    # Chrome shows the proxy's 407 page at once; the target is never reached.
    "refuses_wrong_credentials": ProxyRun(
        {"a": ("bob", "right")}, "bob:WRONG", (ProxyStep("a", status=407),)
    ),
    "moves_to_a_new_proxy_at_runtime": ProxyRun(
        {"a": None, "b": None}, None, (ProxyStep("a"), ProxyStep("b"))
    ),
    # chromiumoxide owns the Fetch domain for proxy auth; nav blocking must not disable it.
    "keeps_authenticating_after_block_navigation": ProxyRun(
        {"a": ("u", "p")},
        "u:p",
        (ProxyStep("a", {"block_navigation": True}), ProxyStep("a")),
    ),
}


@pytest.mark.parametrize("name", list(PROXIES))
def test_proxy(
    httpserver: HTTPServer,
    start_proxy: Callable[[tuple[str, str] | None], tuple[str, ProxyState]],
    name: str,
) -> None:
    """Each fetch goes through the proxy named, and only that one, or is refused by it."""
    proxy_run = PROXIES[name]
    httpserver.expect_request("/").respond_with_data(
        "<html><body>PROXIED_OK</body></html>", content_type="text/html"
    )
    target = httpserver.url_for("/")
    proxies = {proxy: start_proxy(demands) for proxy, demands in proxy_run.demands.items()}
    userinfo = f"{proxy_run.sends}@" if proxy_run.sends else ""
    address = {
        proxy: url.replace("http://", f"http://{userinfo}") for proxy, (url, _) in proxies.items()
    }
    first = proxy_run.steps[0].proxy
    with Client(concurrency=1, proxy=address[first], proxy_bypass_list=_BYPASS) as c:
        for step in proxy_run.steps:
            c.config.network.proxy = address[step.proxy]
            before = {proxy: len(state.forwarded) for proxy, (_, state) in proxies.items()}
            r = c.fetch(target, **step.fetch)
            carried = {
                proxy: state.forwarded[before[proxy] :] for proxy, (_, state) in proxies.items()
            }
            assert r.status_code == step.status
            if step.status == 200:
                assert "PROXIED_OK" in r
                assert {p for p, uris in carried.items() if uris} == {step.proxy}
                assert target in carried[step.proxy]
            else:
                assert "PROXIED_OK" not in r
                assert not any(carried.values())


_PLAIN_HOST: Final[str] = "onyxweb-plain-http.com"  # public: Chrome never upgrades loopback


@pytest.mark.parametrize("engine", ["shell", "full"])
def test_http_only(engine: str) -> None:
    """A site with no https is fetched over http, through a proxy that refuses every tunnel.

    Full Chrome tries an http URL over https first, and falls back to http when that fails. Its
    own HTTPS-First mode would instead stop on a page that waits for a person to click through,
    which a fetch reports as a failure. ``test_proxy`` serves loopback pages, which Chrome never
    upgrades.
    """
    state = ProxyState(None, page=b"<html><body>PLAIN_OK</body></html>")
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), _proxy_handler(state))
    Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        address = f"http://127.0.0.1:{proxy.server_address[1]}"
        with Client(concurrency=1, engine=engine, proxy=address) as c:
            r = c.fetch(f"http://{_PLAIN_HOST}/")
    finally:
        proxy.shutdown()
    assert (r.status_code, r.final_url, "PLAIN_OK" in r) == (200, f"http://{_PLAIN_HOST}/", True)
    # Full Chrome still asks for https first; the shell never does.
    assert (_PLAIN_HOST in state.tunnels) == (engine == "full"), state.tunnels


def test_profile_dir(tmp_path: Path) -> None:
    """``user_data_dir`` replaces the per-launch temporary profile, so Chrome writes there."""
    profile = tmp_path / "profile"
    with Client(concurrency=1, user_data_dir=str(profile)) as client:
        assert client.fetch("data:text/html,<p>x</p>").status_code == 200
    assert profile.is_dir()
    assert any(profile.iterdir())


@pytest.mark.parametrize("engine", ["shell", "full"])
@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize(
    "args",
    [[], ["disable-features=Translate"], ["--disable-features=Translate", "--lang=de-DE"]],
    ids=["no_extra_args", "own_disable_features", "dashed_caller_flags"],
)
def test_launch_flags(engine: str, *, sandbox: bool, args: list[str]) -> None:
    """The flags a launch asks for are on Chrome's command line, on either engine.

    ``sandbox=False`` alone puts ``--no-sandbox`` there. The full engine also turns the
    back/forward cache off, even beside a caller's own ``disable-features``. Chrome keeps only
    the last such flag, and each cached page holds a renderer process.

    A caller's ``chrome_args`` reach Chrome as written, with or without their leading ``--``,
    and every flag on the line is one Chrome reads. Whatever features the engine keeps off stay
    off beside the caller's own list.
    """
    before = {p.pid for p in Process().children()}
    try:
        client = Client(concurrency=1, engine=engine, sandbox=sandbox, chrome_args=args)
    except OnyxwebError as e:
        if "not found" in str(e).lower():
            pytest.skip(f"{engine} Chrome unavailable: {e}")
        raise
    with client:
        launched = [
            p
            for p in Process().children()
            if p.pid not in before and any(n in p.name().lower() for n in ("chrome", "wrapper"))
        ]
        assert launched, "expected this client to start a Chrome process"
        # Off Linux the wrapper supervises Chrome, so it is the child, with the same flags.
        flags = min(launched, key=lambda p: p.pid).cmdline()
    assert not [f for f in flags if f.startswith("---")], f"flags Chrome ignores: {flags}"
    assert ("--no-sandbox" in flags) == (not sandbox), flags
    # Chrome keeps the last of a repeated switch, and the launcher orders them at random, so
    # each name is on the line once: a caller's value replaces the engine's (`--lang` has one
    # on the shell engine) and a caller's feature list joins the engine's.
    names = [f.split("=", 1)[0] for f in flags if f.startswith("--")]
    assert len(names) == len(set(names)), f"a switch given twice: {flags}"
    for arg in args:
        if "disable-features" not in arg:
            assert "--" + arg.removeprefix("--") in flags, flags
    disabled = [f for f in flags if f.startswith("--disable-features=")]
    assert len(disabled) == 1, disabled
    assert ("Translate" in disabled[0].replace("TranslateUI", "")) == bool(args), disabled
    kept_off = "BackForwardCache" if engine == "full" else "TranslateUI"
    assert kept_off in disabled[0], disabled


def test_launch_timeout(tmp_path: Path) -> None:
    """``launch_timeout_ms`` bounds the launch of a Chrome that never says it started."""
    stub = tmp_path / "never-launches.sh"
    stub.write_text("#!/bin/sh\nsleep 2\n")
    stub.chmod(0o755)
    with pytest.raises(TimeoutError):
        Client(chrome_path=str(stub), launch_timeout_ms=500)


def test_screenshot_timeout() -> None:
    """A plain ``screenshot()`` is bounded by ``screenshot_timeout_ms``, not the navigation's."""
    with (
        Client(concurrency=1, navigation_timeout_ms=10_000, screenshot_timeout_ms=300) as c,
        pytest.raises(TimeoutError),
    ):
        c.screenshot("data:text/html,<html></html>", wait_after_ms=600)


# A host's script, by what it does, and what onyxweb must leave of the host's logging.
_HOST_PROBE: Final[str] = """
import logging
import sys

import onyxweb
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="host:%(message)s")
logging.getLogger("host").info("host line")
print("root-handlers", len(logging.getLogger().handlers))
"""
_ENV_PROBE: Final[str] = """
import logging

import onyxweb

onyxweb.logger.info("onyxweb line")
print("root-handlers", len(logging.getLogger().handlers))
"""
LOGGING: Final[dict[str, tuple[str, dict[str, str], str, str]]] = {
    # basicConfig does nothing once the root logger has a handler, so an import that put one
    # there would take the host's logging with it.
    "import_leaves_the_host_alone": (_HOST_PROBE, {}, "host:host line", "root-handlers 1"),
    # ONYXWEB_LOG asks for onyxweb's lines, through its own handler, never the host's root.
    "onyxweb_log_speaks_for_onyxweb": (
        _ENV_PROBE,
        {"ONYXWEB_LOG": "info"},
        "onyxweb line",
        "root-handlers 0",
    ),
}


@pytest.mark.parametrize("name", list(LOGGING))
def test_logging(name: str) -> None:
    """Onyxweb configures only its own logger, at import and when ``ONYXWEB_LOG`` asks.

    What it pins happens at import, so each input runs in its own interpreter.
    """
    script, env, stderr_says, stdout_says = LOGGING[name]
    done = run_process(
        [executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        env={**environ, **env},
    )
    assert done.returncode == 0, done.stderr
    assert stderr_says in done.stderr, done.stderr
    assert stdout_says in done.stdout, done.stdout

"""C10 stealth — a preset makes every fingerprint surface report one consistent identity.

A half-applied spoof is more detectable than none: a patched value that contradicts an
unpatched neighbour is a signal no real browser gives. An input in ``IDENTITIES`` is a set of
client knobs. Each is read once, through ``PROBES`` and the request its origin received, and
3 checks read every identity:

- each fact that 2 surfaces state is the same on both, and the same on a second fetch;

- an identity that claims a person's browser shows no automation, as full Chrome shows none;

- the browser an identity claims is the browser it runs on, but for the name.

The full engine with no other knob is the oracle: a real Chrome with no patch. A case is an
identity or a probe.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from platform import system
from re import findall, search
from typing import Any, Final

import pytest
from onyxweb import Client, OnyxwebError
from onyxweb.download import CHROME_VERSION
from onyxweb.presets.full import stealth as full_stealth
from onyxweb.presets.shell import stealth as shell_stealth
from pytest_httpserver import HTTPServer

# 1 worker reads every identity, so each browser is launched once.
pytestmark = pytest.mark.xdist_group("c10")

Knobs = dict[str, Any]
Seen = dict[str, Any]
Read = Callable[[str], tuple[Seen, Seen]]


@dataclass(frozen=True)
class Identity:
    """Client knobs, and what the identity they make claims to be."""

    knobs: Knobs
    stealth: bool = True  # claims a browser that a person drives
    gpu: bool = False  # claims a hardware GPU


# The identities with no knob but the engine are named for it: they are what the others run on.
IDENTITIES: Final[dict[str, Identity]] = {
    "shell": Identity({"engine": "shell"}, stealth=False),
    "shell_basic": Identity(shell_stealth.BASIC),
    "shell_fingerprint": Identity(shell_stealth.FINGERPRINT, gpu=True),
    "full": Identity({"engine": "full"}),
    "full_basic": Identity(full_stealth.BASIC),
}
ORACLE: Final[str] = "full"
AUTOMATION: Final[tuple[str, ...]] = ("webdriver", "descriptor", "tostring", "plugins", "chrome")
BARS_PX: Final[int] = 50  # a desktop browser's own bars take more of the screen than this
HOST_TOKEN: Final[dict[str, str]] = {  # host OS -> the platform a user agent names for it
    "Linux": "X11; Linux",
    "Darwin": "Macintosh",
    "Windows": "Windows NT",
}

_GL: Final[str] = (
    "(() => {const g=document.createElement('canvas').getContext('webgl'); if (!g) return null;"
    "const e=g.getExtension('WEBGL_debug_renderer_info');"
    "return [g.getParameter(e.UNMASKED_VENDOR_WEBGL), g.getParameter(e.UNMASKED_RENDERER_WEBGL),"
    "g.getParameter(g.VERSION), g.getParameter(g.SHADING_LANGUAGE_VERSION)]})()"
)
_CANVAS: Final[str] = (
    "(() => {const c=document.createElement('canvas');c.width=200;c.height=50;"
    "const x=c.getContext('2d');x.textBaseline='top';x.font='14px Arial';"
    "x.fillStyle='#f60';x.fillRect(0,0,100,20);x.fillStyle='#069';"
    "x.fillText('onyxweb-fp',2,15);return c.toDataURL()})()"
)
# A pixel read back and painted again gives the image it was read from.
_READBACK: Final[str] = (
    "(() => {const c=document.createElement('canvas');c.width=20;c.height=20;"
    "const x=c.getContext('2d');x.fillStyle='#123456';x.fillRect(0,0,20,20);"
    "const px=x.getImageData(0,0,1,1).data;"
    "const c2=document.createElement('canvas');c2.width=20;c2.height=20;"
    "const x2=c2.getContext('2d');"
    "x2.fillStyle=`rgb(${px[0]},${px[1]},${px[2]})`;x2.fillRect(0,0,20,20);"
    "return c.toDataURL()===c2.toDataURL()})()"
)
# Surface -> the script that reads it. The page is served: an opaque origin has no client hints.
PROBES: Final[dict[str, str]] = {
    "ua": "navigator.userAgent",
    "brands": "navigator.userAgentData.brands.map(b => [b.brand, b.version])",
    "high": "navigator.userAgentData.getHighEntropyValues(['fullVersionList', 'platform'])"
    ".then(v => ({full: v.fullVersionList.map(b => [b.brand, b.version]), platform: v.platform}))",
    "webdriver": "[navigator.webdriver, 'webdriver' in navigator]",
    "descriptor": "(d => d && [d.enumerable, d.configurable, typeof d.get, d.get.toString()])"
    "(Object.getOwnPropertyDescriptor(Navigator.prototype, 'webdriver'))",
    "tostring": "Function.prototype.toString.toString()",
    "plugins": "Array.from(navigator.plugins).map(p => p.name)",
    "chrome": "typeof window.chrome",
    "permission": "navigator.permissions.query({name: 'notifications'})"
    ".then(p => [Notification.permission, p.state])",
    "gl": _GL,
    "canvas": _CANVAS,
    "readback": _READBACK,
    "screen": "[screen.width, screen.height, innerWidth, innerHeight]",
}


def _look(server: HTTPServer, knobs: Knobs) -> tuple[Seen, Seen]:
    """Give what a client with these knobs shows on 2 fetches of 1 served page."""
    server.clear()
    server.expect_request("/").respond_with_data(
        "<html><body>x</body></html>", content_type="text/html"
    )
    try:
        client = Client(concurrency=1, **knobs)
    except OnyxwebError as error:
        if "not found" in str(error).lower():
            pytest.skip(f"this engine's Chrome is not installed: {error}")
        raise
    looks: list[Seen] = []
    with client:
        for _ in range(2):
            server.clear_log()
            r = client.fetch(server.url_for("/"), post_load_scripts=list(PROBES.values()))
            sent = next(request for request, _ in server.log if request.path == "/").headers
            seen = dict(zip(PROBES, r.post_load_results, strict=True))
            seen["wire_ua"] = sent.get("User-Agent")
            seen["wire_brands"] = [
                list(b) for b in findall(r'"([^"]+)";v="(\d+)"', sent["Sec-CH-UA"])
            ]
            seen["wire_platform"] = sent.get("Sec-CH-UA-Platform")
            seen["errors"] = r.errors
            looks.append(seen)
    return looks[0], looks[1]


@pytest.fixture(scope="module")
def read(make_httpserver: HTTPServer) -> Read:
    """Give what an identity shows, with its browser launched once a module."""
    known: dict[str, tuple[Seen, Seen]] = {}

    def _read(name: str) -> tuple[Seen, Seen]:
        if name not in known:
            known[name] = _look(make_httpserver, IDENTITIES[name].knobs)
        return known[name]

    return _read


def _major(user_agent: str) -> str:
    """Give the major version of the Chrome a user agent names."""
    found = search(r"Chrome/(\d+)", user_agent)
    assert found is not None, user_agent
    return found[1]


@pytest.mark.parametrize("name", list(IDENTITIES))
def test_agreement(read: Read, name: str) -> None:
    """Each fact that 2 surfaces state is the same on both, and on a second fetch."""
    seen, again = read(name)
    assert seen == again
    assert seen["errors"] == []
    assert seen["ua"] == seen["wire_ua"]
    assert sorted(seen["brands"]) == sorted(seen["wire_brands"])
    assert {version for brand, version in seen["brands"] if "Brand" not in brand} == {
        _major(seen["ua"])
    }
    assert seen["wire_platform"] == f'"{seen["high"]["platform"]}"'
    vendor, renderer = seen["gl"][:2]
    maker = search(r"^Google Inc\. \((.+)\)$", vendor)
    assert maker is not None, vendor
    assert renderer.startswith(f"ANGLE ({maker[1]}, "), (vendor, renderer)
    assert seen["readback"] is True
    screen_width, screen_height, width, height = seen["screen"]
    assert screen_width >= width
    assert screen_height - height > BARS_PX


@pytest.mark.parametrize(
    "name", [name for name, identity in IDENTITIES.items() if identity.stealth]
)
def test_automation(read: Read, name: str) -> None:
    """An identity that claims a person's browser shows no automation, as full Chrome shows none."""
    seen, oracle = read(name)[0], read(ORACLE)[0]
    assert seen["webdriver"] == [False, True]
    assert {key: seen[key] for key in AUTOMATION} == {key: oracle[key] for key in AUTOMATION}
    said = json.dumps(seen).lower()
    assert "headless" not in said
    assert not (IDENTITIES[name].gpu and "swiftshader" in said)
    permission, state = seen["permission"]
    assert state == {"default": "prompt"}.get(permission, permission)


def _renamed(brands: list[list[str]]) -> list[list[str]]:
    """Give a headless browser's brands under the name its windowed build has."""
    return sorted(
        [brand.replace("HeadlessChrome", "Google Chrome"), version] for brand, version in brands
    )


@pytest.mark.parametrize("name", list(IDENTITIES))
def test_claimed_browser(read: Read, name: str) -> None:
    """The browser an identity claims is the one it runs on, but for the name.

    Its versions and its placeholder brand are the engine's own, and the shell is the pinned
    build. A user agent the identity does not set names the host's platform.
    """
    knobs = IDENTITIES[name].knobs
    seen, real = read(name)[0], read(knobs["engine"])[0]
    assert _renamed(seen["brands"]) == _renamed(real["brands"])
    assert _renamed(seen["high"]["full"]) == _renamed(real["high"]["full"])
    assert _major(seen["ua"]) == _major(real["ua"])
    if "user_agent" in knobs:
        assert seen["wire_ua"] == knobs["user_agent"]
    else:
        assert HOST_TOKEN[system()] in seen["wire_ua"]
    if knobs["engine"] == "shell":
        versions = {version for brand, version in real["high"]["full"] if "Brand" not in brand}
        assert versions == {CHROME_VERSION}

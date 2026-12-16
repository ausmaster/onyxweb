"""C11 real sites — a live site behaves as the local contracts promise.

Opt-in: the ``benchmark`` and ``real_sites`` markers keep it out of the default run (see
pyproject's ``addopts``). A live site changes, so no output is stored. Each input names the
few readings that must hold, and a site that is down or declines to serve skips.

General check, over a corpus:

- ``SITES``: a live page, fetched as the input says, gives the readings written beside it.
  Some inputs read the stealth preset's full page past a first-byte UA match, or a real
  certificate. Others read a live anti-bot widget's verdict, or real shadow DOM captured only
  when asked for.

The gauntlet below it measures throughput; it prints numbers and fails only on mass failure.

    uv run pytest -m real_sites -s tests/test_c11_real_sites.py
    uv run pytest -m benchmark -s tests/test_c11_real_sites.py   # + the gauntlet

Gauntlet environment variables: ONYXWEB_GAUNTLET_URLS (default 100, sweep URLs),
ONYXWEB_GAUNTLET_BIG (500, the largest run), ONYXWEB_GAUNTLET_MAX_C (128, sweep ceiling),
ONYXWEB_GAUNTLET_THREADS (32, Python threads), ONYXWEB_NAV_TIMEOUT_MS (10000, per URL).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from os import environ
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter
from typing import TYPE_CHECKING, Any, Final, Literal

import pytest
from onyxweb import Client, FetchResult, OnyxwebError, RenderResult
from onyxweb.presets.shell import stealth

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [pytest.mark.benchmark, pytest.mark.real_sites]

_TURNSTILE: Final[str] = "https://peet.ws/turnstile-test/"  # public pages with real sitekeys
_TURNSTILE_SETTLE_MS: Final[int] = 15_000
_TOKEN: Final[str] = 'input[name="cf-turnstile-response"]'  # noqa: S105  # a CSS selector
_LIT: Final[str] = "https://lit.dev/"  # about 76 shadow hosts; its cookie banner text is inside 1
_LIT_SETTLE_MS: Final[int] = 8_000
_COUNT_HOSTS: Final[str] = """
(() => { let n = 0;
  const walk = (r) => r.querySelectorAll('*').forEach(el => {
    if (el.shadowRoot) { n++; walk(el.shadowRoot); } });
  walk(document); return n; })()
"""


def _token(r: RenderResult) -> str:
    el = r.dom.query_one(_TOKEN)
    return (el.attr("value") or "") if el else ""


@dataclass(frozen=True)
class Site:
    """A live URL, how to fetch it, what to read off each result, and the readings."""

    url: str
    read: Callable[[RenderResult], object]
    expected: object
    client: dict[str, Any] = field(default_factory=dict)
    fetch: dict[str, Any] = field(default_factory=dict)
    shadow_too: bool = False  # also fetch with include_shadow_dom; read gives (plain, deep)
    skip_when: Callable[[RenderResult], str] = lambda _r: ""  # a reason the site declined


_FULL: Final[dict[str, Any]] = {"engine": "full", "navigation_timeout_ms": 45_000}
SITES: Final[dict[str, Site]] = {
    # Without stealth, Akamai answers about 250 bytes because the UA names HeadlessChrome.
    "stealth_basic_passes_a_first_byte_ua_match": Site(
        "https://cnn.com",
        lambda r: len(r.html) > 1_000_000,
        expected=True,
        client={**stealth.BASIC, "navigation_timeout_ms": 20_000},
    ),
    "a_real_certificate": Site(
        "https://example.com/",
        lambda r: (
            r.metadata.cert_info is not None
            and any("example" in san.lower() for san in r.metadata.cert_info.sans)
        ),
        expected=True,
    ),
    # The token field is light DOM, so a plain fetch must judge it right.
    "passive_turnstile_is_resolved": Site(
        _TURNSTILE + "non-interactive.html",
        lambda r: (
            r.anti_bot and r.anti_bot.vendor,
            r.anti_bot and r.anti_bot.resolved,
            _token(r) != "XXXX.DUMMY.TOKEN.XXXX",
        ),
        ("cloudflare", True, True),
        client=_FULL,
        fetch={"wait_after_ms": _TURNSTILE_SETTLE_MS},
        skip_when=lambda r: "" if _token(r) else "Cloudflare issued no token to this address",
    ),
    "managed_turnstile_is_unresolved": Site(
        _TURNSTILE + "managed.html",
        lambda r: r.anti_bot and r.anti_bot.resolved,
        expected=False,
        client=_FULL,
        fetch={"wait_after_ms": _TURNSTILE_SETTLE_MS},
        skip_when=lambda r: "the managed widget passed on its own" if _token(r) else "",
    ),
    # The widget lives in a closed shadow root.
    "turnstile_markup_needs_shadow_dom": Site(
        _TURNSTILE + "managed.html",
        lambda r: "challenges.cloudflare.com/cdn-cgi" in r.html,
        (False, True),
        client=_FULL,
        fetch={"wait_after_ms": _TURNSTILE_SETTLE_MS},
        shadow_too=True,
    ),
    "lit_renders_shadow_hosts": Site(
        _LIT,
        lambda r: r.post_load_results[0] >= 5,
        expected=True,
        client=_FULL,
        fetch={"wait_after_ms": _LIT_SETTLE_MS, "post_load_scripts": [_COUNT_HOSTS]},
    ),
    "lit_banner_text_needs_shadow_dom": Site(
        _LIT,
        lambda r: ("<litdev-cookie-banner" in r.html, "Cookies consent notice" in r.html),
        ((True, False), (True, True)),
        client=_FULL,
        fetch={"wait_after_ms": _LIT_SETTLE_MS},
        shadow_too=True,
    ),
}


def _fetch(site: Site, **extra: Any) -> RenderResult:
    try:
        with Client(**site.client, **extra) as c:
            r = c.fetch(site.url, **site.fetch)
    except (OnyxwebError, TimeoutError) as e:
        pytest.skip(f"{site.url} unreachable: {e}")
    if reason := site.skip_when(r):
        pytest.skip(reason)
    return r


@pytest.mark.parametrize("name", list(SITES))
def test_site(name: str) -> None:
    """A live page gives the readings written beside it."""
    site = SITES[name]
    reading = site.read(_fetch(site))
    if site.shadow_too:
        reading = (reading, site.read(_fetch(site, include_shadow_dom=True)))
    assert reading == site.expected


URL_FILE: Final[Path] = Path(__file__).resolve().parent / "urls_bench_big.txt"
SWEEP_URL_COUNT: Final[int] = int(environ.get("ONYXWEB_GAUNTLET_URLS", "100"))
BIG_URL_COUNT: Final[int] = int(environ.get("ONYXWEB_GAUNTLET_BIG", "500"))
MAX_CONCURRENCY: Final[int] = int(environ.get("ONYXWEB_GAUNTLET_MAX_C", "128"))
PYTHON_THREADS: Final[int] = int(environ.get("ONYXWEB_GAUNTLET_THREADS", "32"))
NAV_TIMEOUT_MS: Final[int] = int(environ.get("ONYXWEB_NAV_TIMEOUT_MS", "10000"))


def _classify(r: RenderResult | FetchResult | Exception) -> str:
    """Give ``ok`` for a 2xx or 3xx page, ``http4xx`` for an error status, ``fail`` for none."""
    if isinstance(r, Exception) or not r.status_code:
        return "fail"
    return "http4xx" if r.status_code >= 400 else "ok"


def _count_ok(results: list[RenderResult | FetchResult | bytes | Exception], capture: str) -> int:
    if capture == "png":
        return sum(1 for b in results if isinstance(b, bytes) and b)
    return sum(1 for r in results if not isinstance(r, bytes) and _classify(r) == "ok")


def _banner(msg: str) -> None:
    print(f"\n─── {msg} ───", flush=True)


def _expand(clean: list[str], n: int) -> list[str]:
    out: list[str] = []
    while len(out) < n:
        out.extend(clean)
    Random(42).shuffle(out)
    return out[:n]


@pytest.fixture(scope="module")
def clean_urls() -> list[str]:
    """Give the seed URLs that load twice in a row; this also warms DNS and Chrome's cache."""
    if not URL_FILE.is_file():
        pytest.skip(f"URL seed file missing: {URL_FILE}")
    seeds = [
        ln.strip()
        for ln in URL_FILE.read_text().splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    uniq = sorted(set(_expand(seeds, SWEEP_URL_COUNT)))
    _banner(f"prewarm + filter — probing {len(uniq)} unique URLs (2 passes)")
    survivors = set(uniq)
    with Client(concurrency=16, navigation_timeout_ms=NAV_TIMEOUT_MS) as client:
        for pass_n in (1, 2):
            t = perf_counter()
            results = client.batch(uniq, capture="html")
            bad = {
                url
                for url, r in zip(uniq, results, strict=True)
                if not isinstance(r, bytes) and _classify(r) != "ok"
            }
            survivors -= bad
            print(
                f"  pass {pass_n}: {len(uniq) - len(bad)}/{len(uniq)} ok"
                f" in {perf_counter() - t:.1f}s"
            )
    final = [u for u in uniq if u in survivors]
    if not final:
        pytest.skip("no URLs survived prewarm — network issue?")
    return final


@pytest.fixture(scope="module")
def best_concurrency(clean_urls: list[str]) -> int:
    """Sweep concurrency levels and give the fastest."""
    urls = _expand(clean_urls, SWEEP_URL_COUNT)
    levels = [c for c in (4, 8, 16, 32, 48, 64, 96, 128) if c <= MAX_CONCURRENCY]
    _banner(f"concurrency sweep — {len(urls)} URLs, nav_timeout={NAV_TIMEOUT_MS}ms")
    best_c, best_rate = 0, 0.0
    for c in levels:
        with Client(concurrency=c, navigation_timeout_ms=NAV_TIMEOUT_MS) as client:
            t0 = perf_counter()
            results = client.batch(urls, capture="html")
            elapsed = perf_counter() - t0
        rate = len(urls) / elapsed
        print(f"  {c:>4d}  {rate:>6.2f} URL/s  {_count_ok(results, 'html'):>3d}/{len(urls)} ok")
        if rate > best_rate:
            best_c, best_rate = c, rate
    assert best_rate > 1.0, f"peak throughput unreasonably low: {best_rate:.2f} URL/s"
    return best_c


CAPTURES: Final[dict[str, Literal["html", "png", "both"]]] = {
    "html": "html",
    "png": "png",
    "both": "both",
    "threads": "html",  # Python threads driving 1 client prove the extension releases the GIL
    "big_html": "html",
    "big_both": "both",
}


@pytest.mark.parametrize("shape", list(CAPTURES))
def test_throughput(clean_urls: list[str], best_concurrency: int, shape: str) -> None:
    """A run at the fastest concurrency, by capture mode, by Python threads, and at size."""
    urls = _expand(clean_urls, BIG_URL_COUNT if shape.startswith("big_") else SWEEP_URL_COUNT)
    capture = CAPTURES[shape]
    _banner(f"{shape} — {len(urls)} URLs, concurrency={best_concurrency}")
    latencies: list[float] = []
    with Client(concurrency=best_concurrency, navigation_timeout_ms=NAV_TIMEOUT_MS) as client:
        t0 = perf_counter()
        if shape == "threads":

            def work(url: str) -> RenderResult | Exception:
                t = perf_counter()
                try:
                    r = client.fetch(url)
                except Exception as e:  # noqa: BLE001  # a failed URL is counted, not raised
                    return e
                latencies.append(perf_counter() - t)
                return r

            with ThreadPoolExecutor(max_workers=PYTHON_THREADS) as pool:
                results: list[Any] = list(pool.map(work, urls))
        else:
            results = client.batch(urls, capture=capture)
        elapsed = perf_counter() - t0
    ok = _count_ok(results, capture)
    print(f"  {len(urls) / elapsed:.2f} URL/s   {ok}/{len(urls)} ok   wall {elapsed:.1f}s")
    if latencies:
        s = sorted(latencies)
        print(
            f"  per-URL latency: p50={median(s):.2f}s"
            f"  p95={s[min(int(len(s) * 0.95), len(s) - 1)]:.2f}s"
        )
    if capture == "both":
        fetches = [r for r in results if isinstance(r, FetchResult)]
        print(
            f"  payload: {sum(len(r.html) for r in fetches) / 1e6:.1f} MB html + "
            f"{sum(len(r.png) for r in fetches) / 1e6:.1f} MB png"
        )
    assert ok > len(urls) // 2, f"too many failures: {len(urls) - ok}/{len(urls)}"

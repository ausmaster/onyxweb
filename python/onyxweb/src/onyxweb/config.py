"""Configuration hierarchy for onyxweb.

All knobs live under ``ClientConfig``. Pydantic-settings auto-loads from env
(``ONYXWEB_<field>`` top-level, ``ONYXWEB_<section>__<field>`` for nested).

    onyxweb.Client()                                          # defaults + env
    onyxweb.Client(config=ClientConfig(...))                  # structured
    onyxweb.Client(viewport=(1920, 1080), concurrency=32)     # flat kwargs
"""

from __future__ import annotations

from re import compile
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_FORBIDDEN_HEADERS: dict[str, str] = {
    "cookie": (
        "Cookie cannot be set via extra_headers — chromium silently drops it. "
        "onyxweb does not yet expose a cookie-setting API."
    ),
    "cookie2": (
        "Cookie2 cannot be set via extra_headers — chromium silently drops it. "
        "onyxweb does not yet expose a cookie-setting API."
    ),
    "set-cookie": ("Set-Cookie is a response header; setting it on a request is meaningless."),
    "host": (
        "chromium computes Host from the request URL; setExtraHTTPHeaders override is ignored."
    ),
    "origin": (
        "chromium computes Origin from the request URL and CORS state; override is ignored."
    ),
    "content-length": "chromium computes Content-Length from the request body.",
    "transfer-encoding": (
        "Transfer-Encoding is set by chromium per HTTP framing; override is ignored."
    ),
    "connection": ("Connection is set by chromium per HTTP version; override is ignored."),
}
"""Headers that chromium silently drops or computes from request state when
set via ``Network.setExtraHTTPHeaders``. Values are user-facing error
messages that name a CDP alternative or note why the override is rejected.

``Referer`` is NOT in this list: onyxweb lifts ``Referer`` out of
``extra_headers`` and routes it through ``Page.navigate(referrer=...)``,
which is the supported CDP path for navigation referrer.
"""


# A URLPattern constructor string opens with its scheme: `*://`, `https:`, `data:`.
_URL_PATTERN_SCHEME: Final = compile(r"[^:/?#]+:")


def _validate_block_urls(v: list[str]) -> list[str]:
    """Drop blank entries and reject ones Chrome can't parse as a URLPattern.

    Chrome reads each entry as a URLPattern constructor string, so a bare glob such
    as ``*doubleclick*`` has no scheme and would fail every fetch. Used by
    ``NetworkConfig`` and ``FetchConfig``. Chrome's own parser rejects a few more
    shapes (regexp groups, an unescaped IPv6 host); a fetch reports those as
    ``kind="invalid_config"``.
    """
    kept = [p for p in v if p.strip()]
    for p in kept:
        if not _URL_PATTERN_SCHEME.match(p):
            raise ValueError(
                f"block_urls: {p!r} has no scheme, so Chrome can't parse it as a URLPattern; "
                f'write it with one, e.g. "*://*.doubleclick.net/*".'
            )
    return kept


def _validate_extra_headers(v: dict[str, str]) -> dict[str, str]:
    """Reject headers chromium silently drops or computes.

    Surfaces a clear error pointing to the right alternative. Used by
    ``NetworkConfig``, ``FetchConfig``, and ``ScreenshotConfig`` — every
    place a caller can set ``extra_headers``.
    """
    for k in v:
        msg = _FORBIDDEN_HEADERS.get(k.lower())
        if msg is not None:
            raise ValueError(f"extra_headers: cannot set '{k}' — {msg}")
    return v


class ViewportConfig(BaseModel):
    """Browser viewport dimensions."""

    model_config = ConfigDict(extra="forbid")

    width: int = Field(1200, ge=1, le=16384)
    height: int = Field(800, ge=1, le=16384)
    device_scale_factor: float = Field(1.0, gt=0.0, le=4.0)
    mobile: bool = False


class UserAgentBrandVersion(BaseModel):
    """One entry in the ``Sec-CH-UA`` brand list.

    Matches CDP's ``Emulation.UserAgentBrandVersion``.
    """

    model_config = ConfigDict(extra="forbid")

    brand: str
    version: str


class UserAgentMetadata(BaseModel):
    """Structured client-hint metadata.

    Matches CDP's ``Emulation.UserAgentMetadata`` shape, sent via
    ``Network.setUserAgentOverride`` alongside the plain UA header.

    Must be consistent with ``NetworkConfig.user_agent`` — a UA string that
    says Chrome 131 on Windows paired with ``brands=[{brand:"Firefox",…}]``
    is itself a fingerprintable tell.
    """

    model_config = ConfigDict(extra="forbid")

    brands: list[UserAgentBrandVersion] | None = None
    """Entries emitted in ``Sec-CH-UA``. E.g. ``[{"brand":"Google Chrome",
    "version":"131"}, {"brand":"Chromium","version":"131"},
    {"brand":"Not/A)Brand","version":"99"}]`` — the last is Chrome's rotating
    GREASE placeholder; verify it against a live browser before trusting it."""

    full_version_list: list[UserAgentBrandVersion] | None = None
    """Entries emitted in ``Sec-CH-UA-Full-Version-List``. Usually brand +
    full x.y.z.w version."""

    platform: str
    """e.g. ``"Windows"``, ``"Linux"``, ``"macOS"``. Emitted as
    ``Sec-CH-UA-Platform``."""

    platform_version: str
    """e.g. ``"10.0.0"`` for Windows 10, ``"14.2.1"`` for macOS."""

    architecture: str
    """CPU architecture, e.g. ``"x86"`` or ``"arm"``."""

    model: str
    """Device model — desktops send empty string."""

    mobile: bool
    """Whether the UA should be treated as mobile (sets ``Sec-CH-UA-Mobile``)."""

    bitness: str | None = None
    """e.g. ``"64"``. Emitted as ``Sec-CH-UA-Bitness``."""

    wow64: bool = False
    """Emitted as ``Sec-CH-UA-WoW64``. Only meaningful on 32-bit Windows."""

    form_factors: list[str] | None = None
    """e.g. ``["Desktop"]``, ``["Mobile"]``, ``["Tablet"]``. Emitted as
    ``Sec-CH-UA-Form-Factors``."""


class NetworkConfig(BaseModel):
    """HTTP headers, proxy, throttling, URL blocking."""

    model_config = ConfigDict(extra="forbid")

    user_agent: str | None = None

    user_agent_metadata: UserAgentMetadata | None = None
    """Structured ``Sec-CH-UA-*`` client-hint metadata. Paired with
    ``user_agent`` for consistent browser impersonation — without it, sites
    that compare the UA string against the client-hint brands see a
    mismatch. See :class:`UserAgentMetadata`."""

    proxy: str | None = None
    """Per-context proxy — ``http://host:port``, ``http://user:pass@host:port``
    (Basic auth, supplied via ``Fetch.authRequired``), or ``socks5://host:port``
    (SOCKS5 auth is unsupported — a chromium handshake limitation). Runtime-mutable:
    a change applies as pooled tabs cycle."""

    proxy_bypass_list: str | None = None
    """Chrome ``--proxy-bypass-list`` equivalent (per-context). Comma-separated
    hosts that skip the proxy; ``<-loopback>`` forces localhost through it
    (loopback is implicitly bypassed otherwise)."""

    extra_headers: dict[str, str] = Field(default_factory=dict)
    """Extra HTTP request headers applied to every fetch on this Client.

    Setting ``Referer`` here works for both same-origin and cross-origin
    values: onyxweb lifts the Referer out of the merged headers map and
    routes it through ``Page.navigate(referrer=...)``, bypassing chromium's
    URL-loader-level enforcement of the W3C Referrer Policy on
    ``Network.setExtraHTTPHeaders``.
    """

    ignore_https_errors: bool = True
    """Accept any certificate, which is what onyxweb has always done: Chromium's own client
    ignores certificate errors unless a caller asks it not to.

    Set it to ``False`` to validate: a bad certificate then raises ``tls_failure`` instead of
    silently trusting the page. A self-signed host in a recon sweep is the usual reason to
    leave this on."""

    block_urls: list[str] = Field(default_factory=list)
    """URLPattern strings (e.g. ``*://*.doubleclick.net/*``) to drop at the
    network layer. Each needs a scheme; blank entries are dropped. Applied via
    ``Network.setBlockedURLs`` per pooled page."""

    disable_cache: bool = False
    offline: bool = False
    latency_ms: float | None = None
    download_bps: int | None = None
    upload_bps: int | None = None

    @field_validator("block_urls")
    @classmethod
    def _url_patterns(cls, v: list[str]) -> list[str]:
        return _validate_block_urls(v)

    @field_validator("extra_headers")
    @classmethod
    def _no_forbidden_headers(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_extra_headers(v)


class EmulationConfig(BaseModel):
    """Browser-side locale / timezone / geolocation / color-scheme emulation."""

    model_config = ConfigDict(extra="forbid")

    locale: str | None = None
    """BCP-47 locale (e.g. ``fr-FR``). Drives ``Intl.*``, ``navigator.language``/
    ``.languages`` and the ``Accept-Language`` request header together, so a
    locale paired with a regional proxy doesn't leave those three disagreeing."""

    timezone: str | None = None
    """IANA timezone (e.g. ``America/New_York``)."""

    geolocation: tuple[float, float] | None = None
    """``(latitude, longitude)``."""

    prefers_color_scheme: Literal["light", "dark"] | None = None
    javascript_enabled: bool = True


class ScriptsConfig(BaseModel):
    """Declarative JavaScript injection for the Client's pooled pages.

    All entries are registered via CDP's
    ``Page.addScriptToEvaluateOnNewDocument``. Timing variants are
    implemented by wrapping the source inside a synchronous event-listener
    registration in an ``on_new_document`` wrapper.

    Known limitations (CDP-level, not onyxweb's):

    * Scripts do NOT propagate into cross-origin iframes. Anti-bot scripts
      that run inside a cross-origin iframe (e.g. Cloudflare Turnstile) are
      unaffected.
    * Scripts do NOT run in Service Workers / Shared Workers.
    * A runtime change applies from the next fetch: every pooled tab is
      rebuilt with the new registrations when it is next acquired.
    """

    model_config = ConfigDict(extra="forbid")

    on_new_document: list[str] = Field(default_factory=list)
    """Runs before any page script, on every navigation commit. The canonical
    CDP primitive (``Page.addScriptToEvaluateOnNewDocument``)."""

    on_dom_content_loaded: list[str] = Field(default_factory=list)
    """Runs when ``DOMContentLoaded`` fires. Sugar — implemented as
    ``document.addEventListener('DOMContentLoaded', ...)`` inside an
    on-new-document wrapper."""

    on_load: list[str] = Field(default_factory=list)
    """Runs when ``window.load`` fires. Sugar — implemented as
    ``window.addEventListener('load', ...)`` inside an on-new-document
    wrapper."""

    isolated_world: list[str] = Field(default_factory=list)
    """Runs in a named isolated JavaScript world (see ``isolated_world_name``)
    where page scripts cannot read or tamper with global state. Use for
    stealth patches that anti-bot JS shouldn't observe."""

    isolated_world_name: str = "util"
    """Name of the ``isolated_world`` JS world. Defaults to a generic ``"util"``
    rather than a branded string."""

    url_scoped: dict[str, list[str]] = Field(default_factory=dict)
    """Scripts gated to URLs containing the key as a substring. Sugar —
    each entry is wrapped as
    ``if (location.href.indexOf('<key>') !== -1) { ... }`` inside an
    on-new-document script. For richer matching (regex/glob), put the
    logic inside the script body and use ``on_new_document`` directly."""


class IncludeConfig(BaseModel):
    """Content to pull into the captured HTML beyond plain ``outerHTML``.

    Scope is deliberately narrow: content the live page already renders but
    ``outerHTML`` drops. Content that doesn't exist yet (lazy-loaded on scroll,
    behind a "show more") is an ``actions`` / ``wait_after_ms`` concern, not this.
    """

    model_config = ConfigDict(extra="forbid")

    shadow_dom: bool = False
    """Include shadow-root content. ``outerHTML`` never serializes shadow roots,
    so component-internal text is missing from ``.dom`` — on lit.dev that hides
    76 hosts' worth of rendered content. Enabling it registers an init script
    forcing every root open + serializable, then captures via ``getHTML()``.

    Off by default: forcing a closed root open is detectable by the widget that
    created it, so it trades a fingerprinting tell for the extra content."""

    iframes: bool = False
    """Inline same-origin iframe documents as ``<iframe>`` fallback children.
    An iframe is a separate document, so its content never appears in the
    parent's ``outerHTML``. Cross-origin frames are unreadable and skipped."""


class TimeoutConfig(BaseModel):
    """Per-operation time limits (ms)."""

    model_config = ConfigDict(extra="forbid")

    navigation_ms: int = Field(30000, ge=100)
    """Default fetch budget; ``FetchConfig.timeout_ms`` overrides per call."""

    launch_ms: int = Field(15000, ge=500)
    """Bounds ``Browser.launch`` itself — not page-pool warmup after it."""

    screenshot_ms: int = Field(5000, ge=100)
    """Default budget for a screenshot-only call (``Client.screenshot``);
    ``ScreenshotConfig.timeout_ms`` overrides per call."""

    queue_ms: int | None = Field(None, ge=1)
    """Longest a ``fetch``, ``screenshot`` or ``fetch_all`` waits for a free tab before it
    raises ``QueueTimeoutError``. ``None`` (default) waits as long as it takes. ``batch``
    ignores it: it queues every URL on purpose."""


class ChromeConfig(BaseModel):
    """Chrome launch options."""

    model_config = ConfigDict(extra="forbid")

    path: str | None = None
    """Override the resolved binary. Default: bundled → env → system."""

    args: list[str] = Field(default_factory=list)
    """Extra Chrome switches for the launch, written with or without the leading ``--``.

    Where the engine sets the same switch, this value replaces it; a feature list
    (``--disable-features=...``, ``--enable-features=...`` and the blink ones) joins the
    engine's own instead. Fixed at launch."""

    user_data_dir: str | None = None
    """None → ephemeral tempdir per launch, deleted when the client closes or is freed; a path
    → persistent profile, never deleted."""

    headless: bool = True

    sandbox: bool = True
    """Run Chrome with its sandbox, which contains a renderer exploit from a hostile page.

    On by default. Chrome cannot start its sandbox as root, in a container with Docker's
    default seccomp profile, or where user namespaces are restricted (Ubuntu 23.10 and
    later); the launch then fails and the error says so. In Docker, and for BBOT in Docker,
    pass ``sandbox=False`` or set ``ONYXWEB_CHROME__SANDBOX=false``. Off adds
    ``--no-sandbox``, so run it only on pages you would trust with your user account, or
    inside a container that is itself the boundary. Fixed at launch."""

    engine: Literal["full", "shell"] = "shell"
    """Which Chromium build to drive.

    - ``"shell"`` (default) — the small bundled
      ``chrome-headless-shell``. Fast and light, but old-headless: anti-bot
      vendors (Akamai etc.) flag it even with a spoofed UA.
    - ``"full"`` — a full Chrome/Chromium in ``--headless=new`` with
      ``--enable-automation`` dropped, ``AutomationControlled`` disabled, and a
      real Chrome UA. Near-indistinguishable from real Chrome; gets past
      Akamai/Cloudflare-class sites that hard-block the shell. Heavier. Requires
      a full Chrome binary (``path=`` / system / a future bundled build)."""


# Flat kwarg -> (sub-config, field). The one map `Client(**kw)` and
# `update_config(**kw)` both read, so the two entry paths can't drift apart.
_FLAT_KWARG_PATHS: Final[dict[str, tuple[str, str]]] = {
    "device_scale_factor": ("viewport", "device_scale_factor"),
    "mobile": ("viewport", "mobile"),
    "user_agent": ("network", "user_agent"),
    "user_agent_metadata": ("network", "user_agent_metadata"),
    "proxy": ("network", "proxy"),
    "proxy_bypass_list": ("network", "proxy_bypass_list"),
    "extra_headers": ("network", "extra_headers"),
    "ignore_https_errors": ("network", "ignore_https_errors"),
    "block_urls": ("network", "block_urls"),
    "disable_cache": ("network", "disable_cache"),
    "offline": ("network", "offline"),
    "latency_ms": ("network", "latency_ms"),
    "download_bps": ("network", "download_bps"),
    "upload_bps": ("network", "upload_bps"),
    "locale": ("emulation", "locale"),
    "timezone": ("emulation", "timezone"),
    "geolocation": ("emulation", "geolocation"),
    "prefers_color_scheme": ("emulation", "prefers_color_scheme"),
    "javascript_enabled": ("emulation", "javascript_enabled"),
    "navigation_timeout_ms": ("timeout", "navigation_ms"),
    "launch_timeout_ms": ("timeout", "launch_ms"),
    "screenshot_timeout_ms": ("timeout", "screenshot_ms"),
    "queue_timeout_ms": ("timeout", "queue_ms"),
    "chrome_path": ("chrome", "path"),
    "chrome_args": ("chrome", "args"),
    "user_data_dir": ("chrome", "user_data_dir"),
    "headless": ("chrome", "headless"),
    "engine": ("chrome", "engine"),
    "sandbox": ("chrome", "sandbox"),
    "include_shadow_dom": ("include", "shadow_dom"),
    "include_iframes": ("include", "iframes"),
}

# Flat kwargs that are `ClientConfig` fields themselves, passed through unchanged.
_TOP_LEVEL_KWARGS: Final[tuple[str, ...]] = (
    "concurrency",
    "wait_until",
    "wait_after_ms",
    "wait_after_post_load_ms",
    "bypass_anti_bot",
    "capture_console_level",
    "hash_navigation",
)

# Every flat kwarg, named in the error for an unknown one.
_FLAT_KWARG_NAMES: Final[str] = ", ".join(
    sorted(("viewport", "scripts", *_TOP_LEVEL_KWARGS, *_FLAT_KWARG_PATHS))
)


class ClientConfig(BaseSettings):
    """Top-level Client configuration. Loads ``ONYXWEB_*`` env vars."""

    model_config = SettingsConfigDict(
        env_prefix="ONYXWEB_",
        env_nested_delimiter="__",
        extra="forbid",
    )

    concurrency: int = Field(16, ge=1, le=512)
    """Max in-flight pages. Excess threads queue on an internal Semaphore."""

    wait_until: Literal["load", "domcontentloaded"] = "load"
    """Which lifecycle event returns control to the caller.

    - ``"load"`` (default) — window.onload; most complete, matches
      Playwright/Puppeteer.
    - ``"domcontentloaded"`` — parser done, may miss post-DCL SPA mutations.
      Faster on tracker-heavy pages, marginal on most. Falls back to load
      for tiny documents where DCL never fires.
    """

    wait_after_ms: int = Field(0, ge=0, le=60000)
    """Post-lifecycle-event settle (ms). Useful for SPAs that hydrate
    async after ``wait_until`` fires."""

    wait_after_post_load_ms: int = Field(0, ge=0, le=60000)
    """Default settle (ms) AFTER ``post_load_scripts`` run and BEFORE
    actions / capture. Distinct from ``wait_after_ms`` (which fires
    BEFORE post_load_scripts). Per-call overridable via
    :attr:`FetchConfig.wait_after_post_load_ms`."""

    bypass_anti_bot: bool = False
    """Default anti-bot handling for every fetch on this Client. One switch,
    two layers (vendor-agnostic — Akamai / Cloudflare / DataDome / PerimeterX /
    Imperva):

    - **Challenge wait**: when a fetch lands on a WAF challenge interstitial
      (a small "checking your browser / verify you're human" stub that runs a
      JS check then self-reloads to the real page), wait (poll) for it to
      resolve instead of capturing the stub. A page that runs script and shows
      almost no content may be a check that no rule names. It is watched too,
      for at most 8 s.
    - **Self-heal**: when a fetch hits a hard block (a 403/429 with a WAF
      signature), drop the tab's anti-bot cookies (``_abck`` / ``bm_*`` /
      ``datadome`` / ...) and retry once.

    Per-call ``FetchConfig.bypass_anti_bot`` overrides. Off by default; the
    ``recon`` and ``stealth`` presets enable it. Most effective on the ``full``
    engine (which gets *offered* the challenge; the shell is hard-blocked)."""

    capture_console_level: Literal["all", "warn", "error"] = "error"
    """Level threshold for ``RenderResult.console_messages`` capture.

    - ``"error"`` (default) — only ``console.error`` and uncaught exceptions;
      minimum overhead.
    - ``"warn"`` — adds ``console.warn``.
    - ``"all"`` — captures every standard ``console.*`` method (log, info,
      warning, error, debug, trace).

    A runtime change applies from the next fetch, like every other field: the
    pooled tabs are rebuilt with the new filter when next acquired.
    """

    hash_navigation: Literal["reload", "continue"] = "reload"
    """What a fetch does when its URL differs from the tab's page only after ``#``.

    - ``"reload"`` (default) — load the page fresh, like any other fetch, so a
      result never depends on what an earlier fetch left on the tab.
    - ``"continue"`` — move within the loaded page, as an in-page anchor does:
      no request is sent, and the page keeps its state and its response's
      metadata, so per-call headers and blocks have nothing to apply to. For
      hash-routed apps whose state should carry over. Per-call ``scripts`` still
      reload, since they run only on a new document.

    Per-call :attr:`FetchConfig.hash_navigation` overrides.
    """

    viewport: ViewportConfig = Field(default_factory=ViewportConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    emulation: EmulationConfig = Field(default_factory=EmulationConfig)
    scripts: ScriptsConfig = Field(default_factory=ScriptsConfig)
    include: IncludeConfig = Field(default_factory=IncludeConfig)
    timeout: TimeoutConfig = Field(default_factory=TimeoutConfig)
    chrome: ChromeConfig = Field(default_factory=ChromeConfig)

    @classmethod
    def from_flat(cls, **kwargs: Any) -> ClientConfig:
        """Build a ClientConfig from flat kwargs.

        Powers the ``Client(viewport=(w,h), user_agent=..., concurrency=16)``
        shortcut.
        """
        nested: dict[str, dict[str, Any]] = {
            "viewport": {},
            "network": {},
            "emulation": {},
            "timeout": {},
            "chrome": {},
            "include": {},
        }
        top: dict[str, Any] = {}

        # viewport=(w,h) tuple shortcut.
        if "viewport" in kwargs:
            v = kwargs.pop("viewport")
            if isinstance(v, tuple) and len(v) == 2:
                nested["viewport"]["width"] = int(v[0])
                nested["viewport"]["height"] = int(v[1])
            elif isinstance(v, ViewportConfig):
                top["viewport"] = v
            else:
                raise TypeError(
                    f"viewport must be (width, height) or ViewportConfig, got {type(v).__name__}"
                )

        # scripts={...} passes through as a whole sub-config (pydantic coerces
        # the dict to ScriptsConfig, or accepts a ScriptsConfig directly).
        if "scripts" in kwargs:
            top["scripts"] = kwargs.pop("scripts")

        for top_field in _TOP_LEVEL_KWARGS:
            if top_field in kwargs:
                top[top_field] = kwargs.pop(top_field)

        for k, val in kwargs.items():
            if k not in _FLAT_KWARG_PATHS:
                raise TypeError(
                    f"unknown ClientConfig kwarg: {k!r}; use one of: {_FLAT_KWARG_NAMES}"
                )
            sub, field = _FLAT_KWARG_PATHS[k]
            nested[sub][field] = val

        # Sections the caller touched go in as dicts, so the environment still fills the fields
        # they left out; a built sub-model would replace the whole section.
        for sub_name, sub_kw in nested.items():
            if sub_kw and sub_name not in top:
                top[sub_name] = sub_kw

        return cls(**top)


class _SelectorActionBase(BaseModel):
    """Internal base for selector-targeted actions (Click, Fill, Hover).

    Centralizes the four fields they all share so each subclass only
    declares its discriminator and any unique inputs. ``Wait`` is NOT a
    subclass — it has a different shape (no selector, no on_error).
    """

    model_config = ConfigDict(extra="forbid")
    selector: str
    wait_after_ms: int = Field(0, ge=0, le=60000)
    on_error: Literal["continue", "abort", "ignore"] = "continue"
    """Failure policy for this action.

    - ``"continue"`` (default) — record the error in
      ``RenderResult.errors`` (and ``console_messages``); subsequent
      actions still run. Right default for batch automation where partial
      failures should be reported, not crash the run.
    - ``"abort"`` — raise and short-circuit the fetch. When Chrome refuses the action, as when
      the selector matches nothing, the error's ``.kind`` is ``action_failed``.
    - ``"ignore"`` — silently skip; no error recorded. Useful when an
      action is best-effort (e.g., closing a cookie banner that may not
      be present).
    """


class Click(_SelectorActionBase):
    """Trusted CDP mouse click on the element matched by ``selector``.

    Dispatched via ``Input.dispatchMouseEvent`` so handlers see
    ``event.isTrusted === true`` — the difference vs page-side
    ``element.click()`` matters for pages that gate on user-action
    semantics (form submission, ``<a href="javascript:...">`` execution).

    Attributes:
        type: Discriminator literal ``"click"``.
        selector: CSS selector resolving to the target element.
        wait_after_ms: Sleep after the click, milliseconds.
        on_error: Failure policy (continue / abort / ignore).
    """

    type: Literal["click"] = "click"


class Fill(_SelectorActionBase):
    """Set the value of an input/textarea matched by ``selector``.

    Replaces any existing value (does not append). Fires bubbling
    ``input`` and ``change`` events so framework reactivity sees the
    change. Dispatched via JS, so the events themselves carry
    ``isTrusted === false`` — this is fine for value handoff and form
    submission. Form submit semantics (``submit`` event from a Click on
    the submit button) ARE trusted because the click that triggers them
    is dispatched via CDP.

    Attributes:
        type: Discriminator literal ``"fill"``.
        selector: CSS selector for the input/textarea.
        value: String to set as the element's ``.value``.
        wait_after_ms: Sleep after the fill, milliseconds.
        on_error: Failure policy (continue / abort / ignore).
    """

    type: Literal["fill"] = "fill"
    value: str


class Hover(_SelectorActionBase):
    """Trusted CDP mouse hover (``mouseMoved``) over the matched element.

    Fires ``mouseover`` / ``mouseenter`` handlers with
    ``event.isTrusted === true``. Useful for revealing dropdown menus,
    triggering hover-only UI state, etc.

    Attributes:
        type: Discriminator literal ``"hover"``.
        selector: CSS selector for the target element.
        wait_after_ms: Sleep after the hover, milliseconds.
        on_error: Failure policy (continue / abort / ignore).
    """

    type: Literal["hover"] = "hover"


class Wait(BaseModel):
    """Sleep for ``duration_ms`` milliseconds in the action sequence.

    Useful between actions when the page does async work that the next
    action depends on (e.g., a fade-in animation that mounts the next
    button into the DOM).

    Attributes:
        type: Discriminator literal ``"wait"``.
        duration_ms: Sleep duration, milliseconds.
    """

    model_config = ConfigDict(extra="forbid")
    type: Literal["wait"] = "wait"
    duration_ms: int = Field(..., ge=0, le=60000)


class FetchConfig(BaseModel):
    """Per-call override for ``Client.fetch()`` / ``fetch_all()``.

    Unset fields fall through to the Client's base config.
    """

    model_config = ConfigDict(extra="forbid")

    extra_headers: dict[str, str] = Field(default_factory=dict)
    """Merged on top of the Client's base ``network.extra_headers``."""

    scripts: list[str] = Field(default_factory=list)
    """JavaScript snippets to register via
    ``Page.addScriptToEvaluateOnNewDocument`` BEFORE navigation. Each
    string is a complete script body; it runs before any page-side script.
    Stacks on top of any Client-level ``scripts.on_new_document``. Removed
    after capture so they don't leak to subsequent fetches on the same
    pooled tab. Use this for detector implants, environment setup, or
    anything that must run before page scripts. For "do JS work on the
    fully-loaded page" use ``post_load_scripts`` instead."""

    post_load_scripts: list[str] = Field(default_factory=list)
    """JavaScript snippets to run via ``page.evaluate(src)`` AFTER the
    lifecycle event and any ``wait_after_ms`` settle, AFTER any
    ``block_navigation`` arms, BEFORE the ``actions`` list, BEFORE HTML
    capture. Each entry runs once on the fully-loaded page with full
    DOM access — single CDP roundtrip per script.

    This is the primary primitive for "click everything matching a
    selector" / "fill form and submit" / "post a message" flows. For
    most use cases it's simpler and faster than ``actions`` (which is
    pre-batched CDP-trusted dispatch — needed only when
    ``event.isTrusted === true`` is required, e.g., bot-detection
    evasion).

    Verified: synthetic JS-side ``element.click()`` executes
    ``href="javascript:..."`` URLs and fires ``onclick`` handlers in
    modern Chrome — no need for trusted-events to make those work."""

    block_urls: list[str] = Field(default_factory=list)
    """URLPattern strings to block at the network layer for this call, e.g.
    ``*://*.doubleclick.net/*``. Additive over the Client's base
    ``network.block_urls`` — both apply. Each needs a scheme; blank entries
    are dropped. Restored to the Client-level base list after capture so
    the per-call block doesn't leak to subsequent fetches on the same
    pooled tab."""

    actions: list[Annotated[Click | Fill | Hover | Wait, Field(discriminator="type")]] = Field(
        default_factory=list
    )
    """Post-load actions to run after the lifecycle event and any
    ``wait_after_ms`` settle, before HTML capture. Click and Hover
    dispatch CDP-trusted mouse events (``Input.dispatchMouseEvent``);
    Fill sets the element's ``.value`` and fires synthetic ``input`` /
    ``change`` events for framework reactivity; Wait sleeps the action
    loop."""

    block_navigation: bool = False
    """When True, post-load navigation (JS-driven ``location.href``,
    ``window.open`` of self, target=_blank clicks, etc.) is intercepted
    and aborted via CDP ``Fetch.requestPaused``. The page stays on its
    current URL through the action sequence and HTML capture. The
    initial page load is NOT affected — the listener arms AFTER the
    lifecycle event. Used by DOMino's ``ClickJSElements`` to click
    multiple ``[href^="javascript:"]`` links on the same page state.
    Cleanup disables the Fetch domain before the page returns to the
    pool.

    Unavailable with an authenticated proxy: chromiumoxide owns the Fetch
    domain to answer proxy auth, so navigation blocking is skipped (a warning
    is logged) rather than break authentication."""

    bypass_anti_bot: bool | None = None
    """Per-call override for anti-bot handling (``None`` inherits the Client's
    ``bypass_anti_bot``). When active: wait out a WAF challenge interstitial
    (a "checking your browser" stub that self-reloads to the real page) instead
    of capturing it, AND, on a hard block (403/429 with a WAF signature), drop
    the tab's anti-bot cookies and retry once. Vendor-agnostic (Akamai /
    Cloudflare / DataDome / PerimeterX / Imperva). See
    :attr:`ClientConfig.bypass_anti_bot`."""

    hash_navigation: Literal["reload", "continue"] | None = None
    """Per-call override of :attr:`ClientConfig.hash_navigation` (``None`` inherits)."""

    timeout_ms: int | None = Field(None, ge=100)
    wait_until: Literal["domcontentloaded", "load"] | None = None
    wait_after_ms: int | None = Field(None, ge=0, le=60000)
    wait_after_post_load_ms: int | None = Field(None, ge=0, le=60000)
    """Settle delay AFTER ``post_load_scripts`` run and BEFORE actions /
    capture. Distinct from ``wait_after_ms`` (which fires BEFORE
    post_load_scripts). Default ``None`` (inherit Client base, which itself
    defaults to 0 — opt-in)."""

    @field_validator("extra_headers")
    @classmethod
    def _no_forbidden_headers(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_extra_headers(v)

    @field_validator("block_urls")
    @classmethod
    def _url_patterns(cls, v: list[str]) -> list[str]:
        return _validate_block_urls(v)


class ScreenshotConfig(BaseModel):
    """Per-call override for ``Client.screenshot()``."""

    model_config = ConfigDict(extra="forbid")

    viewport: tuple[int, int] | None = None
    full_page: bool = False
    """Scroll and capture beyond the viewport height."""

    timeout_ms: int | None = Field(None, ge=100)
    extra_headers: dict[str, str] = Field(default_factory=dict)

    format: Literal["png", "jpeg", "webp"] = "png"
    quality: int | None = Field(None, ge=0, le=100)
    """0-100 for jpeg/webp. Ignored by png."""

    wait_until: Literal["domcontentloaded", "load"] | None = None
    wait_after_ms: int | None = Field(None, ge=0, le=60000)
    wait_after_post_load_ms: int | None = Field(None, ge=0, le=60000)
    """See :attr:`FetchConfig.wait_after_post_load_ms`."""

    @field_validator("extra_headers")
    @classmethod
    def _no_forbidden_headers(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_extra_headers(v)


__all__ = [
    "IncludeConfig",
    "ChromeConfig",
    "ClientConfig",
    "EmulationConfig",
    "FetchConfig",
    "NetworkConfig",
    "ScreenshotConfig",
    "ScriptsConfig",
    "TimeoutConfig",
    "UserAgentBrandVersion",
    "UserAgentMetadata",
    "ViewportConfig",
]

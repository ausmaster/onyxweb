"""C9 anti-bot — a response's status, headers and body map to one ``AntiBot`` verdict.

Two tables. ``VERDICTS`` pins detection: each row serves one response, and
``RenderResult.anti_bot`` must report its verdict whether or not
``bypass_anti_bot`` is on — the indicator is a recon signal in its own right.
``SCENARIOS`` pins what bypass does with a verdict: heal a hard block by
dropping the tab's anti-bot cookies and retrying once, or wait out a challenge
until the real page arrives.

A marker counts only on a page with no content of its own: little text, and few links
into its own site. A page that quotes a marker, or protects a form with a widget, has
content. The page's size in bytes says nothing, since a check can carry 60 KB of script.
Every row declares whether its page has content, and the table checks that. So a fixture
that drifts fails as a fixture error, and never passes for the wrong reason.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from time import perf_counter, sleep
from typing import Any

import pytest
from conftest import NEEDS_SEAMS, reloaded, seam
from onyxweb import AntiBot, Client, RenderResult
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request, Response

CONTENT_MIN_CHARS = 2_000  # mirrors CONTENT_MIN_CHARS in src/dom.rs
OWN_LINKS_MAX = 3  # mirrors OWN_LINKS_MAX in src/dom.rs
CHALLENGE_MAX_WAIT_S = 20.0  # mirrors CHALLENGE_MAX_WAIT_MS in src/engine.rs
WALL_S = 2.0  # mirrors WALL_PROBE_TIMEOUT in src/engine.rs
AT_ONCE_S = 1.5  # a verdict given at once, inside the time a wall is given to move


@dataclass(frozen=True)
class Served:
    """One response a verdict row serves."""

    body: str
    status: int = 200
    headers: tuple[tuple[str, str], ...] = ()
    full: bool = False  # the page has content of its own


def _stub(inner: str) -> str:
    """A small, ordinary page carrying ``inner``."""
    return f"<html><head><title>Sign in</title></head><body><h1>Welcome</h1>{inner}</body></html>"


def _full(inner: str) -> Served:
    """Serve ``inner`` on a page with much text of its own."""
    return Served(f"<html><body>{inner}{'<p>page content row</p>' * 2000}</body></html>", full=True)


def _linked(inner: str) -> Served:
    """Serve ``inner`` on a page with little text and a menu into its own site."""
    menu = "".join(f'<a href="/section/{n}">Section</a>' for n in range(OWN_LINKS_MAX + 1))
    return Served(_stub(menu + inner), full=True)


# Links a check can carry: to other hosts, and to places in the check itself.
_LINKS_AWAY = "".join(
    f'<a href="https://example.com/{n}">About</a><a href="#part-{n}">Part</a>'
    for n in range(OWN_LINKS_MAX + 1)
)


def _heavy(inner: str) -> Served:
    """Serve ``inner`` on a page of 60 KB of script that shows nothing of its own."""
    return Served(_stub(f"{inner}<script>var pad='{'x' * 60_000}';</script>"))


_TURNSTILE = (
    "<html><body><div class='cf-turnstile'>"
    "<input name='cf-turnstile-response' type='hidden'{value}></div>{rest}</body></html>"
)


def _altcha_form(fields: str = "") -> str:
    """Guard a form that asks for ``fields`` with an ALTCHA widget, as the widget draws itself."""
    return (
        f'<form method="post" action="/verify">{fields}<altcha-widget challenge="/challenge">'
        '<input type="checkbox" required><label>I am not a robot</label></altcha-widget>'
        '<input type="hidden" name="altcha"></form>'
    )


def _held_gate(label: str = "Continue", opens_after_ms: int = 0, leads_to: str = "") -> str:
    """A waiting room that holds its own control closed, shaped like a capture of a real one.

    The control is a ``role=button`` holding its label in a child, closed by a ``disabled``
    attribute its own script removes after a delay; only then does a click lead anywhere. Element
    ids differ on every response, so the script's own names are what the page is known by.
    ``leads_to`` is where a click goes; the script appends how many presses it took.
    """
    return (
        f'<div disabled="" id="GfYR0" role="button" tabindex="0"><div>{label}</div></div>'
        "<script>(function(){var button_id='GfYR0';"
        f"var delayMillis={opens_after_ms};var redirectUrl='{leads_to}';var presses=0;"
        "(function(){var continueBtn = document.getElementById(button_id);"
        "var targetUrl = redirectUrl;"
        "setTimeout(function(){continueBtn.removeAttribute('disabled');"
        "continueBtn.addEventListener('click',function(){presses+=1;if(presses===1){"
        "setTimeout(function(){window.location.replace(targetUrl+presses);},1200);}});"
        "},delayMillis);})();})();</script>"
    )


def _challenge(vendor: str, resolved: bool = False) -> AntiBot:
    return AntiBot(vendor=vendor, kind="challenge", resolved=resolved)


def _block(vendor: str | None) -> AntiBot:
    return AntiBot(vendor=vendor, kind="block", resolved=False)


# Row -> (response served, verdict expected, premise the capture must meet or None).
VERDICTS: dict[str, tuple[Served, AntiBot | None, Callable[[RenderResult], bool] | None]] = {
    # --- no signal ---------------------------------------------------------
    "clean": (Served("<html><body>hello world</body></html>"), None, None),
    "plain_403": (Served("<html><body>forbidden</body></html>", status=403), None, None),
    # --- leaky markers on a full page are not a gate ---------------------------
    "cloudflare_beacon_full": (
        _full(
            '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
            '<div class="cf-turnstile" data-sitekey="x"></div>'
        ),
        None,
        None,
    ),
    "imperva_resource_full": (
        _full('<script src="/_Incapsula_Resource?SWJIYW=719d34d31c8e3a6e."></script>'),
        None,
        None,
    ),
    "recaptcha_form_full": (
        _full('<form><div class="g-recaptcha" data-sitekey="x"></div></form>'),
        None,
        None,
    ),
    # `px-captcha` is a cookie-consent category key on real pages.
    "px_captcha_consent_full": (
        _full('<script>window.consent={"px-captcha":"NECESSARY"};</script>'),
        None,
        None,
    ),
    # `aws-waf-token` is set on passed pages too.
    "aws_token_cookie_full": (
        Served(
            _full("").body,
            headers=(("Set-Cookie", "aws-waf-token=abc123; Path=/"),),
            full=True,
        ),
        None,
        None,
    ),
    # A solved AWS page keeps the config var but drops the loader.
    "aws_envelope_without_loader_full": (
        _full("<script>window.awsWafCookieDomainList=['x'];</script>"),
        None,
        None,
    ),
    # --- a page that quotes markers has content of its own -----------------------
    "quoted_markers_full": (
        _full(
            "<h1>Awesome WAF</h1><p>Imperva says <code>Incapsula incident ID</code>, Akamai "
            "<code>sec-if-cpt-container</code>, Cloudflare <code>window._cf_chl_opt</code>.</p>"
            "<p>AWS sets <code>gokuProps</code> and loads <code>token.awswaf.com</code>.</p>"
        ),
        None,
        None,
    ),
    "recaptcha_form_linked": (
        _linked(
            '<form><input name="email"><div class="g-recaptcha" data-sitekey="x"></div></form>'
        ),
        None,
        None,
    ),
    "challenge_phrase_linked": (_linked("<p>Just a moment, the list is loading</p>"), None, None),
    # --- markers that ship on ordinary small pages are not a gate ---------------
    # Cloudflare adds its beacon to every page of a zone, whatever the page holds.
    "cloudflare_beacon_alone": (
        Served(_stub('<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>')),
        None,
        None,
    ),
    # reCAPTCHA v3 is scoreless and invisible; its badge sits on login pages.
    "recaptcha_v3_badge": (
        Served(
            _stub(
                "<script src='https://www.gstatic.com/recaptcha/releases/abc/recaptcha__en.js'>"
                "</script><div class='grecaptcha-badge' style='display:none'></div>"
                "<textarea id='g-recaptcha-response' name='g-recaptcha-response'></textarea>"
            )
        ),
        None,
        None,
    ),
    # A control called `continueBtn` sits on checkout pages and sign-up forms everywhere, and
    # any status line can say a request is being verified: neither is a gate by itself.
    "continue_button_alone": (
        Served(_stub('<button id="continueBtn">Continue</button>')),
        None,
        None,
    ),
    "continue_button_alone_full": (_full('<button id="continueBtn">Continue</button>'), None, None),
    "continue_button_named_in_a_script": (
        Served(_stub("<script>var continueBtn = document.getElementById('main');</script>")),
        None,
        None,
    ),
    "verifying_phrase_alone": (Served(_stub("<p>Verifying your request</p>")), None, None),
    # `akam/13` loads on every Akamai-fronted page, challenged or not.
    "akamai_sensor_alone": (Served(_stub("<script src='/akam/13/abc123'></script>")), None, None),
    "anubis_markup_quoted": (
        Served(_stub('<pre>&lt;script id="anubis_challenge" type="application/json"&gt;</pre>')),
        None,
        None,
    ),
    # A form that asks for more than its widget is a form the widget guards.
    "altcha_contact_form": (Served(_stub(_altcha_form('<input name="email">'))), None, None),
    "altcha_comment_form": (
        Served(_stub(_altcha_form("<textarea name='comment'></textarea>"))),
        None,
        None,
    ),
    # --- challenges --------------------------------------------------------
    "cloudflare_stub": (
        Served(
            "<html><head><title>Just a moment...</title></head><body>"
            "<script>window._cf_chl_opt={cvId:'3',cType:'managed'};</script>"
            "<h1>Verifying you are human. This may take a few seconds.</h1></body></html>"
        ),
        _challenge("cloudflare"),
        None,
    ),
    "imperva_stub": (
        Served(
            "<html><body>"
            '<script src="/_Incapsula_Resource?SWKMTFSR=1&e=abc"></script></body></html>'
        ),
        _challenge("imperva"),
        None,
    ),
    "imperva_pardon_our_interruption": (
        Served(_stub("<h2>Pardon Our Interruption</h2><p>you are browsing quickly</p>")),
        _challenge("imperva"),
        None,
    ),
    "akamai_interstitial_stub": (
        Served('<html><body><div id="sec-if-cpt-container"></div></body></html>'),
        _challenge("akamai"),
        None,
    ),
    "akamai_interstitial_heavy": (
        _heavy('<div id="sec-if-cpt-container"></div>'),
        _challenge("akamai"),
        None,
    ),
    # A challenge phrase on a stub is a challenge, and names no vendor.
    "challenge_phrase_stub": (
        Served(_stub("<p>Checking if the site connection is secure</p>")),
        AntiBot(vendor=None, kind="challenge", resolved=False),
        None,
    ),
    "akamai_sensor_with_cosignal": (
        Served(_stub("<script src='/akam/13/abc'></script><script>sensor_data='x'</script>")),
        _challenge("akamai"),
        None,
    ),
    "akamai_abck_cookie_marker": (
        Served(_stub("<script>document.cookie='_abck=xyz~-1~';</script>")),
        _challenge("akamai"),
        None,
    ),
    "recaptcha_stub": (
        Served(
            "<html><head><title>Verify</title></head><body>"
            '<div class="g-recaptcha" data-sitekey="x"></div></body></html>'
        ),
        _challenge("recaptcha"),
        None,
    ),
    "recaptcha_checkbox": (
        Served(
            _stub(
                "<iframe src='https://www.google.com/recaptcha/api2/anchor?k=x'></iframe>"
                "<div class='g-recaptcha' data-sitekey='x'></div>"
            )
        ),
        _challenge("recaptcha"),
        None,
    ),
    "recaptcha_checkbox_heavy": (
        _heavy(
            "<p>One more step. Please complete the security check.</p>"
            f"{_LINKS_AWAY}"
            "<iframe src='https://www.google.com/recaptcha/api2/anchor?k=x'></iframe>"
            "<div id='g-recaptcha'></div>"
        ),
        _challenge("recaptcha"),
        None,
    ),
    "hcaptcha_stub": (
        Served(
            "<html><head><title>Verify</title></head><body>"
            '<div class="h-captcha" data-sitekey="x"></div></body></html>'
        ),
        _challenge("hcaptcha"),
        None,
    ),
    "perimeterx_press_and_hold_entity": (
        Served(_stub("<p>Press &amp; Hold to confirm you are human</p>")),
        _challenge("perimeterx"),
        None,
    ),
    "perimeterx_press_and_hold_ampersand": (
        Served(_stub("<script>var say = 'Press & Hold to confirm you are human';</script>")),
        _challenge("perimeterx"),
        None,
    ),
    "perimeterx_press_and_hold_words": (
        Served(_stub("<p>press and hold to confirm you are human</p>")),
        _challenge("perimeterx"),
        None,
    ),
    # A site can reword or translate the check, so it is known by the data its script reads.
    "anubis_check": (
        Served(
            "<html><head><title>Kollar att du inte är en bot</title>"
            '<script id="anubis_version" type="application/json">"v1.27.0"</script>'
            '<script id="anubis_challenge" type="application/json">{"rules":{}}</script></head>'
            "<body><p>Vi kollar att du inte är en bot</p></body></html>",
            status=202,
        ),
        _challenge("anubis"),
        None,
    ),
    # The gate sits inside the site's own menu, so the page has links and still asks for nothing
    # but the check.
    "altcha_gate_linked": (_linked(_altcha_form()), _challenge("altcha"), None),
    # Kasada serves 200 shells too, not only 403/429.
    "kasada_body_marker": (
        Served(_stub("<script src='/ips.js'></script><script>window._kpsdk=1</script>")),
        _challenge("kasada"),
        None,
    ),
    # The AWS envelope with its live loader is an active challenge.
    "aws_loader_heavy": (
        _heavy(
            "<script>window.gokuProps={};</script>"
            "<script src='https://token.awswaf.com/x/challenge.js'></script>"
        ),
        _challenge("aws"),
        None,
    ),
    # Turnstile writes its token into a light-DOM input: filled means passed.
    "turnstile_token": (
        Served(_TURNSTILE.format(value=" value='0.abc123token'", rest="")),
        _challenge("cloudflare", resolved=True),
        None,
    ),
    "turnstile_empty_token": (
        Served(_TURNSTILE.format(value=" value=''", rest="")),
        _challenge("cloudflare"),
        None,
    ),
    "turnstile_no_value_yet": (
        Served(_TURNSTILE.format(value="", rest="")),
        _challenge("cloudflare"),
        None,
    ),
    # The widget's iframe hides in a closed shadow root; the token still reads.
    "turnstile_token_beside_closed_shadow": (
        Served(
            _TURNSTILE.format(
                value=" value='0.tok'",
                rest="<script>document.querySelector('.cf-turnstile')"
                ".attachShadow({mode:'closed'})"
                ".innerHTML = '<iframe title=\"widget\"></iframe>';</script>",
            )
        ),
        _challenge("cloudflare", resolved=True),
        lambda r: r.dom.query_one("iframe") is None,
    ),
    # Google's waiting room: a 200 with no WAF vendor and no captcha, holding its own Continue
    # control closed while it checks. Its wording is translated and its ids are random, so it
    # is known by its script, whose names appear together in every capture of the gate and in
    # no capture of a results page.
    "google_waiting_room": (
        Served(
            "<html><head><title>Search</title></head><body>"
            f"<h1>Verifying your request</h1>{_held_gate()}</body></html>"
        ),
        _challenge("google"),
        None,
    ),
    "google_waiting_room_in_another_language": (
        Served(f"<html><body><h1>Anfrage wird geprüft</h1>{_held_gate('Weiter')}</body></html>"),
        _challenge("google"),
        None,
    ),
    # The real one is about 88 KB, so its size must not excuse it.
    "google_waiting_room_heavy": (_heavy(_held_gate()), _challenge("google"), None),
    # --- header and status signals ----------------------------------------------
    # `cf-mitigated: challenge` marks a challenge on a 403 even with no body markers.
    "cloudflare_cf_mitigated_header": (
        Served(
            _full("").body,
            status=403,
            headers=(("Server", "cloudflare"), ("cf-mitigated", "challenge")),
            full=True,
        ),
        _challenge("cloudflare"),
        None,
    ),
    "aws_challenge_action_header": (
        Served(
            "<html><body>challenge</body></html>",
            status=202,
            headers=(("x-amzn-waf-action", "challenge"),),
        ),
        _challenge("aws"),
        None,
    ),
    # CAPTCHA is interactive, so onyxweb can't solve it.
    "aws_captcha_action_header": (
        Served(
            "<html><body>captcha</body></html>",
            status=405,
            headers=(("x-amzn-waf-action", "captcha"),),
        ),
        _challenge("aws"),
        None,
    ),
    # A bare 429 is the origin refusing this client for now, and naming no vendor does not make
    # that less so: the status alone is the signal, so a rate-limit page is not read as an ordinary
    # page that happens to be empty. No vendor is invented from its wording.
    "rate_limited_429_no_vendor": (
        Served("<html><body><div id=root></div></body></html>", status=429),
        _block(None),
        None,
    ),
    # A 429 whose page is a challenge the detector knows stays that challenge: the status rule is
    # for the page that names nothing, and must not shadow a verdict that says more.
    "challenge_on_a_429_keeps_its_vendor": (
        Served(
            "<html><head><title>Just a moment...</title></head><body>"
            "<script>window._cf_chl_opt={cvId:'3',cType:'managed'};</script>"
            "<h1>Verifying you are human. This may take a few seconds.</h1></body></html>",
            status=429,
        ),
        _challenge("cloudflare"),
        None,
    ),
    "akamai_block_403": (
        Served(
            "<html><head><title>Access Denied</title></head><body>"
            "You don't have permission. Reference #18.abcdef</body></html>",
            status=403,
            headers=(("Server", "AkamaiGHost"),),
        ),
        _block("akamai"),
        None,
    ),
    "kasada_ct_header_429": (
        Served("", status=429, headers=(("x-kpsdk-ct", "01HZ...token"),)),
        _block("kasada"),
        None,
    ),
    # A vendor's own header on a refusal names that vendor.
    "datadome_header_403": (
        Served("<html><body>blocked</body></html>", status=403, headers=(("x-datadome", "1"),)),
        _block("datadome"),
        None,
    ),
    # Imperva's servers still answer as Incapsula.
    "incapsula_server_403": (
        Served("<html><body>no</body></html>", status=403, headers=(("Server", "Incapsula"),)),
        _block("imperva"),
        None,
    ),
    # Kasada's header on a 200 is its challenge shell, not a block.
    "kasada_header_200": (
        Served("<html><body></body></html>", headers=(("x-kpsdk-ct", "01HZ"),)),
        _challenge("kasada"),
        None,
    ),
    # Fastly / Signal Sciences block with 406, not 403/429.
    "fastly_406_signature": (
        Served("<title>Access Denied</title>", status=406),
        _block(None),
        None,
    ),
}


@pytest.fixture(scope="module")
def client() -> Iterator[Client]:
    with Client(concurrency=1) as c:
        yield c


@pytest.mark.parametrize("row", list(VERDICTS))
def test_verdict(client: Client, httpserver: HTTPServer, row: str) -> None:
    """Each response maps to its verdict; detection runs with bypass off."""
    served, expected, premise = VERDICTS[row]
    httpserver.expect_request(f"/{row}").respond_with_response(
        Response(
            served.body,
            status=served.status,
            headers=list(served.headers),
            content_type="text/html",
        )
    )
    r = client.fetch(httpserver.url_for(f"/{row}"))
    assert r.status_code == served.status
    own = {a.attr("href") for a in r.dom.query('a[href^="/"]')}
    assert (len(r.text) >= CONTENT_MIN_CHARS or len(own) > OWN_LINKS_MAX) == served.full, (
        "fixture sits on the wrong side of the content gate"
    )
    if premise is not None:
        assert premise(r), "the capture doesn't meet the row's premise"
    assert r.anti_bot == expected
    assert reloaded(r).anti_bot == expected  # the verdict survives a snapshot


@dataclass
class Site:
    """A stateful server-side behavior, plus what it saw."""

    handler: Callable[[Request], Response]
    cookies: list[str] = field(default_factory=list)  # Cookie header of each request


def _poisoning() -> Site:
    """200 that sets `_abck` and a benign cookie; 403 from Akamai once `_abck` comes back."""
    site = Site(handler=lambda _r: Response())

    def handler(request: Request) -> Response:
        cookie = request.headers.get("Cookie", "")
        site.cookies.append(cookie)
        if "_abck=flagged" in cookie:
            resp = Response(
                "<html><head><title>Access Denied</title></head>"
                "<body>You don't have permission. Reference #18.abcdef</body></html>",
                status=403,
                content_type="text/html",
            )
            resp.headers["Server"] = "AkamaiGHost"
        else:
            resp = Response(
                "<html><head><title>Real Page</title></head><body>ok</body></html>",
                content_type="text/html",
            )
        resp.headers.add("Set-Cookie", "_abck=flagged; Path=/")
        resp.headers.add("Set-Cookie", "sess=keepme; Path=/")
        return resp

    site.handler = handler
    return site


def _plain_403() -> Site:
    site = Site(handler=lambda _r: Response())

    def handler(request: Request) -> Response:
        site.cookies.append(request.headers.get("Cookie", ""))
        return Response("<html><body>forbidden</body></html>", status=403, content_type="text/html")

    site.handler = handler
    return site


def _late_page() -> Iterator[str]:
    """Serve a page that arrives thin, as a challenge's reload does, and stays so for 1.5 s.

    It then grows for 0.6 s, longer than 1 poll, and only then says it is whole.
    """
    yield (
        "<html><head><title>Real Page</title></head><body><div id='main'></div>"
        "<script>setTimeout(function(){var m=document.getElementById('main');"
        "m.textContent='x'.repeat(20000);var n=0;var t=setInterval(function(){"
        "m.insertAdjacentHTML('beforeend','<p>row</p>');n+=1;if(n===6){"
        "clearInterval(t);m.insertAdjacentHTML('beforeend','<p>'+'whole'+' page</p>');}"
        "},100);},1500);</script></body></html>"
    )


def _slow_page() -> Iterator[str]:
    """Serve a title at once, and the page under it later than a wall is given to move."""
    yield "<html><head><title>Real Page</title></head><body>"
    sleep(WALL_S + 1)
    yield "<p>whole page</p></body></html>"


def _small_page() -> Iterator[str]:
    """Serve a page of 6 KB that has content of its own."""
    yield f"<html><body>{'<p>help row</p>' * 400}<p>whole page</p></body></html>"


def _bare_page() -> Iterator[str]:
    """Serve a page that shows only a line."""
    yield "<html><body><p>whole page</p></body></html>"


_AKAMAI = '<div id="sec-if-cpt-container"></div>'


def _challenge_then(real: Callable[[], Iterator[str]], shows: str = _AKAMAI) -> Site:
    """Serve a challenge that ``shows`` a marker, sets `solved` and reloads into ``real``."""
    site = Site(handler=lambda _r: Response())

    def handler(request: Request) -> Response:
        cookie = request.headers.get("Cookie", "")
        site.cookies.append(cookie)
        if "solved=1" in cookie:
            return Response(real(), content_type="text/html")
        return Response(
            f"<html><body>{shows}"
            '<script>document.cookie="solved=1;path=/";'
            "setTimeout(function(){location.reload();},800);</script></body></html>",
            content_type="text/html",
        )

    site.handler = handler
    return site


def _bare(script: str, status: int = 200) -> Site:
    """Serve a page that shows a line and runs ``script``, whatever the request."""
    return Site(
        handler=lambda _r: Response(
            f"<html><body><p>one line</p>{script}</body></html>",
            status=status,
            content_type="text/html",
        )
    )


def _retrying_check() -> Site:
    """Serve the same bare page 4 times, each reloading after 700 ms, and then the content."""
    site = Site(handler=lambda _r: Response())

    def handler(request: Request) -> Response:
        site.cookies.append(request.headers.get("Cookie", ""))
        if len(site.cookies) > 4:
            return Response(_small_page(), content_type="text/html")
        return Response(
            "<html><body><p>one line</p>"
            "<script>setTimeout(function(){location.reload();},700);</script></body></html>",
            content_type="text/html",
        )

    site.handler = handler
    return site


def _redirect() -> Site:
    """Serve a bare page whose script leads to another address, where the content is."""

    def handler(request: Request) -> Response:
        if request.args.get("lang"):
            return Response(_small_page(), content_type="text/html")
        return Response(
            "<html><body><p>one line</p><script>setTimeout(function(){"
            "location.replace('/?lang=en');},800);</script></body></html>",
            content_type="text/html",
        )

    return Site(handler=handler)


_DRAWS_LATE = (
    "<script>setTimeout(function(){document.body.insertAdjacentHTML('beforeend',"
    "'<p>drawn row</p>'.repeat(400)+'<p>'+'whole'+' page</p>');},1200);</script>"
)


def _captcha_wall() -> Site:
    """A rate-limit page carrying an interactive captcha: not something a wait can pass."""
    return Site(
        handler=lambda _r: Response(
            "<html><head><title>Unusual traffic</title></head><body>"
            "<p>Our systems have detected unusual traffic from your computer network.</p>"
            '<div class="g-recaptcha" data-sitekey="abc"></div>'
            "<p>This page checks to see if it's really you sending the requests.</p>"
            "</body></html>",
            content_type="text/html",
        )
    )


def _refused_challenge() -> Site:
    """Serve a Cloudflare challenge on a 403: the host has refused, and no wait passes it."""
    return Site(
        handler=lambda _r: Response(
            "<html><head><title>Just a moment...</title></head><body>"
            "<script>window._cf_chl_opt={cvId:'3',cType:'managed'};</script></body></html>",
            status=403,
            content_type="text/html",
        )
    )


def _wall() -> Site:
    """A challenge that never moves and offers nothing to press: a refusal dressed as a page."""
    return Site(
        handler=lambda _r: Response(
            '<html><body><div id="cf-browser-verification"></div>'
            "<p>Checking your browser before accessing.</p></body></html>",
            content_type="text/html",
        )
    )


def _gated_waiting_room(opens_after_ms: int) -> Site:
    """Serve a waiting room that never reloads itself: it opens its control, and a press leads on.

    Passing it takes both waiting for the control and pressing it. The real page says how many
    presses it took. Its control says "Weiter", so a heal that looks for an English label
    never presses it.
    """
    site = Site(handler=lambda _r: Response())

    def handler(request: Request) -> Response:
        site.cookies.append(request.headers.get("Cookie", ""))
        presses = request.args.get("presses")
        if presses is not None:  # where the control leads
            body = (
                "<html><head><title>Real Page</title></head><body>"
                f"<p>pressed {presses} time(s)</p>" + "x" * 20_000 + "</body></html>"
            )
        else:
            gate = _held_gate("Weiter", opens_after_ms=opens_after_ms, leads_to="/?presses=")
            body = f"<html><head><title>Search</title></head><body>{gate}</body></html>"
        return Response(body, content_type="text/html")

    site.handler = handler
    return site


_NEVER_CLICKED = (
    '<p id="state">never clicked</p><button id="continueBtn" '
    "onclick=\"document.getElementById('state').textContent='clicked'\">Continue</button>"
)


# A sign-in page's own button, closed until its script has run.
_OPENS_ITS_BUTTON = (
    f"{_NEVER_CLICKED}<script>var own = document.getElementById('continueBtn');"
    "own.disabled = true; setTimeout(function(){own.disabled = false;}, 800);</script>"
)


def _ordinary_page() -> Site:
    """An ordinary page with a Continue button of its own, which is nobody's to press."""
    return Site(
        handler=lambda _r: Response(
            f"<html><head><title>Checkout</title></head><body>{_NEVER_CLICKED}"
            f"{'<p>page content row</p>' * 2000}</body></html>",
            content_type="text/html",
        )
    )


def _ordinary_page_that_changes() -> Site:
    """Serve a page with content, whose script changes it before a watch would look twice."""
    return Site(
        handler=lambda _r: Response(
            "<html><body><p id='state'>as loaded</p><script>setTimeout(function(){"
            "document.getElementById('state').textContent='later';},450);</script>"
            f"{'<p>page content row</p>' * 2000}</body></html>",
            content_type="text/html",
        )
    )


def _wall_with_an_open_control() -> Site:
    """A challenge that never moves, beside a control it never held closed."""
    return Site(
        handler=lambda _r: Response(
            '<html><body><div id="cf-browser-verification"></div>'
            f"<p>Checking your browser before accessing.</p>{_NEVER_CLICKED}</body></html>",
            content_type="text/html",
        )
    )


@dataclass(frozen=True)
class Scenario:
    """Fetches against one site; the last fetch is judged."""

    site: Callable[[], Site]
    client: dict[str, Any]
    fetches: tuple[dict[str, Any], ...]
    status: int
    shows: str  # text the judged page contains
    verdict: AntiBot | None
    requests: int | None = None  # total server hits, when retries matter
    keeps_cookie: str | None = None  # benign cookie the judged request still sent
    drops_cookie: str | None = None  # anti-bot cookie it no longer sent
    max_s: float | None = None  # wall time of the judged fetch
    late: bool = False  # every tab takes in the record of each document's outcome late


_HEALED = AntiBot(vendor="akamai", kind="block", resolved=True)
SCENARIOS: dict[str, Scenario] = {
    # The first fetch poisons the tab's jar; the second meets the block.
    "heals_a_block_per_fetch": Scenario(
        _poisoning,
        {},
        ({}, {"bypass_anti_bot": True}),
        200,
        "Real Page",
        _HEALED,
        keeps_cookie="sess=keepme",
        drops_cookie="_abck",
    ),
    "heals_a_block_by_client_default": Scenario(
        _poisoning,
        {"bypass_anti_bot": True},
        ({}, {}),
        200,
        "Real Page",
        _HEALED,
        keeps_cookie="sess=keepme",
        drops_cookie="_abck",
    ),
    "leaves_a_block_without_bypass": Scenario(
        _poisoning,
        {},
        ({}, {}),
        403,
        "Access Denied",
        _block("akamai"),
        requests=2,
    ),
    "never_retries_a_plain_403": Scenario(
        _plain_403,
        {},
        ({"bypass_anti_bot": True},),
        403,
        "forbidden",
        None,
        requests=1,
    ),
    "captures_a_challenge_without_bypass": Scenario(
        lambda: _challenge_then(_late_page),
        {},
        ({},),
        200,
        "sec-if-cpt-container",
        _challenge("akamai"),
    ),
    # Waiting ends when the real page arrives, far short of the cap.
    "waits_out_a_challenge_with_bypass": Scenario(
        lambda: _challenge_then(_late_page),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "whole page",
        _challenge("akamai", resolved=True),
        max_s=CHALLENGE_MAX_WAIT_S / 2,
    ),
    "waits_for_a_page_still_arriving": Scenario(
        lambda: _challenge_then(_slow_page),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "whole page",
        _challenge("akamai", resolved=True),
        max_s=CHALLENGE_MAX_WAIT_S / 2,
    ),
    "ends_the_wait_at_a_small_page": Scenario(
        lambda: _challenge_then(_small_page),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "whole page",
        _challenge("akamai", resolved=True),
        max_s=WALL_S + 0.8,
    ),
    "ends_the_wait_at_a_bare_page": Scenario(
        lambda: _challenge_then(_bare_page),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "whole page",
        _challenge("akamai", resolved=True),
        max_s=CHALLENGE_MAX_WAIT_S / 4,
    ),
    # A check no rule names is known by what it does: it shows nothing, and gives way to the
    # page at its own address.
    "names_a_check_by_its_reload": Scenario(
        lambda: _challenge_then(_small_page, shows="<p>one line</p>"),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "whole page",
        AntiBot(vendor=None, kind="challenge", resolved=True),
        max_s=WALL_S + 0.8,
    ),
    "waits_for_a_check_that_retries": Scenario(
        _retrying_check,
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "whole page",
        AntiBot(vendor=None, kind="challenge", resolved=True),
        max_s=CHALLENGE_MAX_WAIT_S / 2,
    ),
    # It never gives way to content, and the watch leaves the fetch time to answer.
    "reports_a_check_that_only_reloads": Scenario(
        lambda: _bare("<script>setTimeout(function(){location.reload();},700);</script>"),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 5_000},),
        200,
        "one line",
        AntiBot(vendor=None, kind="challenge", resolved=False),
    ),
    "follows_a_redirect_without_a_verdict": Scenario(
        _redirect, {"bypass_anti_bot": True}, ({},), 200, "whole page", None, max_s=WALL_S + 0.8
    ),
    "waits_for_a_page_that_draws_late": Scenario(
        lambda: _bare(_DRAWS_LATE),
        {"bypass_anti_bot": True},
        ({},),
        200,
        "whole page",
        None,
        max_s=WALL_S + 1.5,
    ),
    "leaves_a_bare_page_that_never_moves": Scenario(
        lambda: _bare("<script>var still = 1;</script>"),
        {"bypass_anti_bot": True},
        ({},),
        200,
        "one line",
        None,
        max_s=CHALLENGE_MAX_WAIT_S / 4,
    ),
    "never_watches_a_page_with_content": Scenario(
        _ordinary_page_that_changes, {"bypass_anti_bot": True}, ({},), 200, "as loaded", None
    ),
    "never_presses_a_bare_pages_control": Scenario(
        lambda: _bare(_OPENS_ITS_BUTTON),
        {"bypass_anti_bot": True},
        ({},),
        200,
        "never clicked",
        None,
    ),
    "never_watches_a_page_without_script": Scenario(
        lambda: _bare(""), {"bypass_anti_bot": True}, ({},), 200, "one line", None, max_s=AT_ONCE_S
    ),
    "never_watches_a_refusal": Scenario(
        lambda: _bare("<script>var still = 1;</script>", status=404),
        {"bypass_anti_bot": True},
        ({},),
        404,
        "one line",
        None,
        max_s=AT_ONCE_S,
    ),
    # A waiting room that never reloads itself opens its control late. The heal waits for the
    # control, presses it once, and the caller gets the page it leads to.
    "presses_a_gate_in_any_language": Scenario(
        lambda: _gated_waiting_room(3000),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "pressed 1 time(s)",
        _challenge("google", resolved=True),
        max_s=CHALLENGE_MAX_WAIT_S / 2,
    ),
    "presses_a_gate_that_opens_early": Scenario(
        lambda: _gated_waiting_room(300),
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "pressed 1 time(s)",
        _challenge("google", resolved=True),
        max_s=CHALLENGE_MAX_WAIT_S / 2,
    ),
    # A control the challenge never held closed is not the gate's, so it is never pressed.
    "never_presses_a_control_the_gate_did_not_hold": Scenario(
        _wall_with_an_open_control,
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "never clicked",
        _challenge("cloudflare"),
        max_s=CHALLENGE_MAX_WAIT_S / 4,
    ),
    # An ordinary page is returned as it is, at once, with its own controls untouched.
    "leaves_an_ordinary_page_alone": Scenario(
        _ordinary_page,
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "never clicked",
        None,
        max_s=CHALLENGE_MAX_WAIT_S / 4,
    ),
    # A refusal that never moves and offers nothing to press is reported at once rather than
    # waited out: waiting cannot pass it, and the caller needs the verdict, not the delay.
    "reports_a_wall_without_waiting_it_out": Scenario(
        _wall,
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "Checking your browser",
        _challenge("cloudflare"),
        max_s=CHALLENGE_MAX_WAIT_S / 4,
    ),
    # An interactive captcha cannot be waited out or pressed: report it as it stands, at once.
    "reports_an_interactive_captcha_at_once": Scenario(
        _captcha_wall,
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        200,
        "unusual traffic",
        _challenge("recaptcha"),
        max_s=AT_ONCE_S,
    ),
    "reports_a_refused_challenge_at_once": Scenario(
        _refused_challenge,
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        403,
        "Just a moment",
        _challenge("cloudflare"),
        max_s=AT_ONCE_S,
    ),
    "reports_a_refused_challenge_recorded_late": Scenario(
        _refused_challenge,
        {"bypass_anti_bot": True},
        ({"timeout_ms": 30_000},),
        403,
        "Just a moment",
        _challenge("cloudflare"),
        max_s=AT_ONCE_S,
        late=True,
    ),
}


@pytest.mark.parametrize(
    "name",
    [pytest.param(name, marks=[NEEDS_SEAMS] if s.late else []) for name, s in SCENARIOS.items()],
)
def test_bypass_scenario(httpserver: HTTPServer, name: str) -> None:
    """What ``bypass_anti_bot`` does with a verdict; each scenario gets a fresh cookie jar."""
    s = SCENARIOS[name]
    site = s.site()
    httpserver.expect_request("/").respond_with_handler(site.handler)
    url = httpserver.url_for("/")
    with Client(concurrency=1, **s.client) as client:
        for kwargs in s.fetches[:-1]:
            client.fetch(url, **kwargs)
        if s.late:
            seam("_late_records")(record="outcome")
        try:
            started = perf_counter()
            r = client.fetch(url, **s.fetches[-1])
            elapsed = perf_counter() - started
        finally:
            if s.late:
                seam("_late_records")(record="")
    assert r.status_code == s.status
    assert s.shows in r
    assert r.anti_bot == s.verdict
    if s.requests is not None:
        assert len(site.cookies) == s.requests
    if s.keeps_cookie is not None:
        assert s.keeps_cookie in site.cookies[-1]
    if s.drops_cookie is not None:
        assert s.drops_cookie not in site.cookies[-1]
    if s.max_s is not None:
        assert elapsed < s.max_s, f"waited {elapsed:.1f} s for a page that resolved"

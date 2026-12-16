"""C12 CLI — arguments map to an exit code, stdout, stderr and written files.

``main(argv)`` runs in-process against a local page. Exit codes follow the module docstring:
0 success, 1 bad argument, 2 fetch error. 2 general checks read 1 run of each invocation:

- what it gives equals the stored outcome: exit code, stdout, stderr, the files it wrote,
  the installs it asked for and its page request's headers.

- a bad argument exits 1 with a usage line, a fetch error exits 2 with ``onyxweb:`` first,
  and no exit shows a traceback.

``onyxweb page`` queries a saved snapshot offline, so its inputs need no Chrome. 2 more checks
need 2 runs or another process: JPEG quality trades size, and both entry points start.
"""

from __future__ import annotations

import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from importlib.metadata import version
from io import StringIO
from json import dumps, loads
from pathlib import Path
from re import findall, sub
from socket import socket
from struct import unpack
from subprocess import run
from traceback import format_exc
from typing import Any, Final

import pytest
from conftest import BUCKET_PAGE, JPEG_MAGIC, PNG_MAGIC, check_stored, is_webp
from onyxweb import RenderResult
from onyxweb.__main__ import main
from pytest_httpserver import HTTPServer

NEVER_FETCHED: Final[str] = "http://127.0.0.1:9/"  # argument errors stop before any fetch
# The script's marker is put together at run time, so it shows only if JavaScript ran.
_PAGE: Final[str] = (
    "<html><head><meta charset='utf-8'><title>CLI Page</title></head>"
    "<body><p>CLI_PAGE</p><script>document.body.append('JS_' + 'RAN')</script></body></html>"
)
_SHOT: Final[tuple[str, ...]] = ("{url}", "--screenshot-only")

INVOCATIONS: Final[dict[str, tuple[str, ...]]] = {
    # Bad arguments never reach Chrome.
    "no_url": (),
    "unknown_preset": ("--preset", "stealth.NOPE", NEVER_FETCHED),
    "malformed_preset": ("--preset", "stealthBASIC", NEVER_FETCHED),
    "screenshot_only_with_output": (NEVER_FETCHED, "--screenshot-only", "{tmp}/x", "-o", "{tmp}/y"),
    "screenshot_only_with_json": (NEVER_FETCHED, "--screenshot-only", "{tmp}/x", "--json"),
    "quality_out_of_range": (NEVER_FETCHED, "--screenshot-only", "{tmp}/x.jpg", "--quality", "150"),
    "malformed_header": (NEVER_FETCHED, "-H", "no-separator"),
    # A flag that does nothing is an error, not a silent no-op.
    "force_without_install": (NEVER_FETCHED, "--force"),
    # Config validation refuses it; Chromium would drop it without a word.
    "forbidden_header": (NEVER_FETCHED, "-H", "Cookie: ***"),
    # Where the page goes.
    "stdout_is_html": ("{url}",),
    "output_dash_is_stdout": ("{url}", "-o", "-"),
    "json": ("{url}", "--json"),
    "meta_goes_to_stderr": ("{url}", "--meta"),
    "output_file_silences_stdout": ("{url}", "-o", "{tmp}/page.html"),
    "screenshot_keeps_stdout_html": ("{url}", "-s", "{tmp}/shot.png"),
    "screenshot_only_silences_html": (*_SHOT, "{tmp}/shot.png"),
    "output_and_screenshot": ("{url}", "-o", "{tmp}/page.html", "-s", "{tmp}/page.png"),
    "jpeg_from_extension": (*_SHOT, "{tmp}/shot.jpg"),
    "webp_from_extension": (*_SHOT, "{tmp}/shot.webp"),
    "format_overrides_extension": (*_SHOT, "{tmp}/shot.png", "--format", "jpeg"),
    "width_and_height": (*_SHOT, "{tmp}/shot.png", "--width", "400", "--height", "300"),
    # --json is a snapshot; -o names where it goes, as it does for the HTML.
    "json_to_a_file_is_a_snapshot": ("{url}", "--json", "-o", "{tmp}/page.json"),
    "json_with_a_screenshot_file": ("{url}", "--json", "-s", "{tmp}/shot.png"),
    # The extension never picks the format: only --json makes a snapshot.
    "output_named_json_is_still_html": ("{url}", "-o", "{tmp}/page.json"),
    "preset_recon_fast_turns_js_off": (
        "--preset",
        "shell.recon.FAST",
        "{url}",
        "-o",
        "{tmp}/page.html",
    ),
    # -H takes KEY: VALUE and KEY=VALUE; both arrive on the page request.
    "headers_reach_the_server": ("{url}", "-H", "X-Foo: bar", "-H", "X-Baz=qux"),
    "fetch_error": ("{refused}",),
    # Informational flags print and exit 0 without fetching.
    "help": ("--help",),
    "version": ("--version",),
    "preset_list": ("--preset", "list"),
    # --install asks for every engine, --engine narrows it, --force downloads again.
    "install_every_engine": ("--install",),
    "install_the_shell": ("--install", "--engine", "shell"),
    "install_full": ("--install", "--engine", "full"),
    "install_forced": ("--install", "--force"),
    "install_full_forced": ("--install", "--engine", "full", "--force"),
    # `onyxweb page` reads a saved snapshot: no Chrome, no network.
    "page_help": ("page", "--help"),
    "page_overview": ("page", "overview", "{snap}"),
    "page_search_every_bucket": ("page", "search", "{snap}", "INLINE_JS_ONE"),
    "page_search_ignores_case": ("page", "search", "{snap}", "inline_js_one"),
    "page_search_case_sensitive": ("page", "search", "{snap}", "inline_js_one", "--case-sensitive"),
    "page_search_one_bucket_by_regex": (
        "page",
        "search",
        "{snap}",
        r'"apiKey":"(\w+)"',
        "--bucket",
        "scripts",
        "--regex",
    ),
    "page_search_one_field": ("page", "search", "{snap}", "deep", "--field", "url"),
    "page_search_finds_nothing": ("page", "search", "{snap}", "zzz_absent"),
    "page_text_prints_a_whole_body": ("page", "text", "{snap}", "scripts", "1"),
    "page_no_command": ("page",),
    "page_text_index_past_the_end": ("page", "text", "{snap}", "scripts", "99"),
    "page_unknown_bucket": ("page", "text", "{snap}", "nonsense", "0"),
    "page_invalid_regex": ("page", "search", "{snap}", "(?<=a)b", "--regex"),
    "page_file_missing": ("page", "overview", "{tmp}/missing.json"),
    "page_not_a_snapshot": ("page", "overview", "{tmp}/junk.json"),
}


@dataclass(frozen=True)
class Ran:
    """What 1 invocation gave, with this run's addresses, paths and version named."""

    name: str
    code: int
    out: str
    err: str
    files: dict[str, bytes]  # every file it left in its temp dir, by name
    installs: list[dict[str, object]]  # what each install call asked for
    headers: dict[str, str]  # the page request's own headers, the ones a test set
    places: dict[str, str]  # this run's addresses, paths and version, by name


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Give ``BUCKET_PAGE`` as a saved snapshot, made without a browser."""
    path = tmp_path_factory.mktemp("snapshot") / "page.json"
    RenderResult(BUCKET_PAGE, final_url="http://127.0.0.1/page.html").save(path)
    return path


@pytest.fixture(
    scope="module",
    # The checks of 1 input run on 1 worker, so the input is run once.
    params=[
        pytest.param(name, marks=pytest.mark.xdist_group(f"c12-{name}")) for name in INVOCATIONS
    ],
)
def ran(
    request: pytest.FixtureRequest,
    make_httpserver: HTTPServer,
    tmp_path_factory: pytest.TempPathFactory,
    snapshot: Path,
) -> Ran:
    """Run 1 invocation in-process, once for every check, with installs recorded, not made."""
    installs: list[dict[str, object]] = []

    def install(**kwargs: object) -> int:
        installs.append(kwargs)
        return 0

    tmp = tmp_path_factory.mktemp("cli")
    (tmp / "junk.json").write_text("not json")
    make_httpserver.clear()
    make_httpserver.expect_request("/").respond_with_data(_PAGE, content_type="text/html")
    out, err = StringIO(), StringIO()
    # A bound port that never listens refuses the connection.
    with pytest.MonkeyPatch.context() as patch, socket() as closed:
        closed.bind(("127.0.0.1", 0))
        places = {
            "base": make_httpserver.url_for("").rstrip("/"),
            "tmp": str(tmp),
            "snap": str(snapshot),
            "refused": f"http://127.0.0.1:{closed.getsockname()[1]}",
            "version": version("onyxweb"),
        }
        patch.setattr("onyxweb.download.install_chrome", install)
        fill = {"url": places["base"] + "/", "refused": places["refused"] + "/"}
        argv = [arg.format(tmp=tmp, snap=snapshot, **fill) for arg in INVOCATIONS[request.param]]
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as exit_:  # argparse exits for --help and usage errors
                code = exit_.code if isinstance(exit_.code, int) else 1
            except Exception:  # noqa: BLE001  # an escape from main is a traceback its caller sees
                code = -1
                err.write(format_exc())
    sent = [req for req, _ in make_httpserver.log if req.path == "/"]
    return Ran(
        request.param,
        code,
        out.getvalue(),
        err.getvalue(),
        {p.name: p.read_bytes() for p in sorted(tmp.iterdir()) if p.name != "junk.json"},
        installs,
        {k: v for k, v in sent[0].headers.items() if k.startswith("X-")} if sent else {},
        places,
    )


def _image(data: bytes) -> dict[str, Any] | None:
    """Give an image's format, and a PNG's size; None for bytes that are no image."""
    if data[:8] == PNG_MAGIC:
        return {"image": "png", "size": list(unpack(">II", data[16:24]))}
    if data[:3] == JPEG_MAGIC:
        return {"image": "jpeg"}
    return {"image": "webp"} if is_webp(data) else None


def _text(text: str) -> object:
    """Give printed text as stored: a snapshot as its fixed parts, a usage text in short.

    argparse lays out its usage text differently between Python versions. So a usage text is
    stored as its program, the options and commands it names, and its error lines.
    """
    if text.startswith("usage:"):
        return {
            "program": text.split("\n", 1)[0].split(" [", 1)[0],
            "options": sorted(set(findall(r"(?<![\w-])--?[a-zA-Z][\w-]*", text))),
            "commands": sorted(set(findall(r"onyxweb (\w+)", text))),
            "errors": [line for line in text.splitlines() if "error:" in line],
        }
    if text.startswith("{"):
        data = loads(text)
        fixed = ("url", "final_url", "status_code", "errors", "html")
        return {"keys": sorted(data), **{key: data[key] for key in fixed}}
    return text


def test_stored(ran: Ran) -> None:
    """An invocation's exit code, output, files, installs and request headers are stored."""
    shown = {
        "code": ran.code,
        "stdout": _text(ran.out),
        "stderr": _text(ran.err),
        "files": {name: _image(data) or _text(data.decode()) for name, data in ran.files.items()},
        "installs": ran.installs,
        "headers": ran.headers,
    }
    text = dumps(shown, ensure_ascii=False)
    for name, place in ran.places.items():
        text = text.replace(place, f"{{{name}}}")
    check_stored("c12", ran.name, loads(sub(r"elapsed=[\d.]+s", "elapsed={s}", text)))


def test_exits(ran: Ran) -> None:
    """A bad argument exits 1 with usage, a fetch error exits 2, and no exit shows a traceback."""
    assert "Traceback" not in ran.err
    assert ran.code in (0, 1, 2)
    if ran.code == 1:
        assert ran.err.startswith("usage:"), ran.err
    if ran.code == 2:
        assert ran.err.startswith("onyxweb: "), ran.err


def test_jpeg_quality(
    capsys: pytest.CaptureFixture[str], httpserver: HTTPServer, tmp_path: Path
) -> None:
    """``--quality`` reaches the encoder: quality 5 is smaller than quality 95."""
    httpserver.expect_request("/").respond_with_data(_PAGE, content_type="text/html")
    url = httpserver.url_for("/")
    for quality in ("95", "5"):
        assert (
            main(
                [url, "--screenshot-only", str(tmp_path / f"q{quality}.jpg"), "--quality", quality]
            )
            == 0
        )
    capsys.readouterr()
    assert (tmp_path / "q5.jpg").stat().st_size < (tmp_path / "q95.jpg").stat().st_size


def test_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    """``python -m onyxweb`` starts and reaches ``page``.

    The console script's ``main()`` needs no arguments.
    """
    for args, usage in (
        (["--help"], "python -m onyxweb ["),
        (["page", "--help"], "python -m onyxweb page"),
    ):
        p = run(
            [sys.executable, "-m", "onyxweb", *args], capture_output=True, text=True, timeout=60
        )
        assert p.returncode == 0, p.stderr
        assert p.stdout.startswith(f"usage: {usage}")
    monkeypatch.setattr(sys, "argv", ["onyxweb", "--version"])
    assert main() == 0

"""C16 server CLI — arguments, environment and limits map to an exit code and output.

General check, over a corpus:

- ``INVOCATIONS``: an ``onyxweb-server`` invocation gives its stored outcome — exit code,
  stdout, stderr, what it started and how, and the open-file limit it asked for. A bad
  argument exits 1 with a usage line, and a fault exits 1 with ``onyxweb-server:`` first.
  Nothing starts on exit 1, and no invocation prints a traceback.

A started front-end serves until its client leaves, so its ``run`` is replaced by a recorder;
serving is C13's (MCP) and C15's (HTTP). The open-file limit is the process's own, so
``getrlimit`` and ``setrlimit`` are replaced too. An invocation whose interpreter lacks a
front-end's package runs in a subprocess.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from re import MULTILINE, findall, match
from subprocess import run
from sys import executable
from typing import TYPE_CHECKING, Any, Final

import pytest
import uvicorn
from conftest import check_stored
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from onyxweb_server.__main__ import main as server_main

if TYPE_CHECKING:
    from fastapi import FastAPI

_SOFT: Final[int] = 1024  # the soft open-file limit every invocation starts under
_ROOMY: Final[int] = 1 << 20  # a hard limit with room for any start


@dataclass(frozen=True)
class Invocation:
    """Arguments, the environment beside them, and the open-file limits they start under."""

    argv: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    hard: int = _ROOMY  # the hard open-file limit
    refused: bool = False  # the system refuses to raise the soft limit
    missing: str | None = None  # a package the interpreter cannot import; runs in a subprocess


_TOKEN: Final[str] = "ONYXWEB_SERVER_TOKEN"  # noqa: S105  # a variable's name, not a secret
_TEN_TABS: Final[dict[str, str]] = {"ONYXWEB_SERVER_CONCURRENCY": "10"}  # 640 places, 1856 files
INVOCATIONS: Final[dict[str, Invocation]] = {
    "help": Invocation(("--help",)),
    "mcp_help": Invocation(("mcp", "--help")),
    "http_help": Invocation(("http", "--help")),
    "no_command": Invocation(()),
    "unknown_command": Invocation(("ftp",)),
    "unknown_argument": Invocation(("mcp", "--bogus")),
    "http_port_not_a_number": Invocation(("http", "--port", "abc")),
    "mcp": Invocation(("mcp",)),
    "http_on_a_port": Invocation(("http", "--port", "8001")),
    # Only a loopback address starts without a token.
    "http_on_loopback": Invocation(("http", "--host", "127.0.0.1")),
    "http_on_localhost": Invocation(("http", "--host", "localhost")),
    "http_on_ipv6_loopback": Invocation(("http", "--host", "::1")),
    "http_on_every_interface_with_a_token": Invocation(
        ("http", "--host", "0.0.0.0"),  # noqa: S104  # the input under test
        {_TOKEN: "s3cret"},
    ),
    "http_on_every_interface": Invocation(("http", "--host", "0.0.0.0")),  # noqa: S104
    "http_on_ipv6_any": Invocation(("http", "--host", "::")),
    "http_on_a_private_address": Invocation(("http", "--host", "192.168.1.5")),
    "http_on_a_host_name": Invocation(("http", "--host", "myhost.internal")),
    "http_with_an_empty_token": Invocation(("http", "--host", "0.0.0.0"), {_TOKEN: ""}),  # noqa: S104
    # A start of 10 tabs needs 1856 open files.
    **{
        f"{command}_{name}": Invocation((command,), _TEN_TABS, hard, refused)
        for command in ("mcp", "http")
        for name, hard, refused in (
            ("under_a_hard_limit_too_low", 1855, False),
            ("with_room_to_raise_its_limit", 1856, False),
            ("whose_raise_the_system_refuses", 4096, True),
        )
    },
    "mcp_without_its_extra": Invocation(("mcp",), missing="mcp"),
    "http_without_its_extra": Invocation(("http",), missing="fastapi"),
}


@dataclass
class Ran:
    """What 1 invocation did."""

    code: int
    out: str
    err: str
    started: list[dict[str, Any]] = field(default_factory=list)
    raised: list[list[int]] = field(default_factory=list)


def _in_process(row: Invocation, mp: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> Ran:
    ran = Ran(0, "", "")

    def raise_to(_resource: int, limits: tuple[int, int]) -> None:
        if row.refused:
            raise PermissionError("the cap said no")
        ran.raised.append(list(limits))

    def serve_http(app: FastAPI, **kw: Any) -> None:
        gate = None
        if kw["host"] != "127.0.0.1" and row.env.get(_TOKEN):
            with TestClient(app) as client:  # the gate needs no browser to show itself
                gate = client.post("/fetch", json={"url": "http://93.184.216.34/"}).status_code
        ran.started.append({"front": "http", **kw, "unauthorized_fetch": gate})

    for name in ("ONYXWEB_SERVER_TOKEN", "ONYXWEB_SERVER_CONCURRENCY", "ONYXWEB_SERVER_MAX_PAGES"):
        mp.delenv(name, raising=False)
    for name, value in row.env.items():
        mp.setenv(name, value)
    mp.setattr("onyxweb_server.core.getrlimit", lambda _resource: (_SOFT, row.hard))
    mp.setattr("onyxweb_server.core.setrlimit", raise_to)
    mp.setattr(uvicorn, "run", serve_http)
    mp.setattr(FastMCP, "run", lambda _server: ran.started.append({"front": "mcp"}))
    try:
        ran.code = server_main(list(row.argv))
    except SystemExit as exit_:  # argparse exits for --help and usage errors
        ran.code = exit_.code if isinstance(exit_.code, int) else 1
    ran.out, ran.err = capfd.readouterr()
    return ran


def _in_subprocess(row: Invocation) -> Ran:
    block = (
        f"import sys; sys.modules[{row.missing!r}] = None; "
        "from onyxweb_server.__main__ import main; "
        f"raise SystemExit(main({list(row.argv)!r}))"
    )
    done = run(  # noqa: S603  # this interpreter, on a block of the test's own
        [executable, "-c", block], capture_output=True, text=True, timeout=60, check=False
    )
    return Ran(done.returncode, done.stdout, done.stderr)


def _text(text: str) -> object:
    """Give printed text as stored: without log lines, and a usage text in short.

    A log line carries the time. Python's argparse lays out its usage text differently between
    versions. A usage text is therefore stored as its program, the options and commands it names,
    the environment variables it names, and its error lines.
    """
    lines = [line for line in text.splitlines() if not match(r"\d\d:\d\d:\d\d\.\d{3} \[", line)]
    text = "\n".join(lines)
    if not text.startswith("usage:"):
        return text
    return {
        "program": text.split("\n", 1)[0].split(" [", 1)[0],
        "options": sorted(set(findall(r"(?<![\w-])--[a-z][\w-]*", text))),
        # argparse lists each command on its own line, 4 spaces in; `metavar` hides `{mcp,http}`.
        "commands": findall(r"^ {4}(\w+)(?: |$)", text, MULTILINE),
        "variables": sorted(set(findall(r"ONYXWEB_\w+", text))),
        "errors": [line for line in lines if "error:" in line],
    }


@pytest.mark.parametrize("name", list(INVOCATIONS))
def test_invocation(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], name: str
) -> None:
    """An invocation keeps the exit rules, and gives its stored outcome."""
    row = INVOCATIONS[name]
    ran = _in_subprocess(row) if row.missing else _in_process(row, monkeypatch, capfd)
    assert "Traceback" not in ran.err, ran.err
    assert ran.code in (0, 1), ran.err
    if ran.code == 1:
        assert ran.err.startswith(("usage: onyxweb-server", "onyxweb-server: ")), ran.err
        assert (ran.out, ran.started) == ("", []), ran.out
    check_stored(
        "c16",
        name,
        {
            "code": ran.code,
            "stdout": _text(ran.out),
            "stderr": _text(ran.err),
            "started": ran.started,
            "raised": ran.raised,
        },
    )

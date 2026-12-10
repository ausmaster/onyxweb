"""C16 server CLI — arguments map to an exit code, stdout and stderr.

``SERVER_COMMANDS`` drive ``onyxweb-server``'s own arguments in-process: help, a missing or
unknown command, and a bad option each exit with a usage line and a message naming the problem,
never a traceback. Starting a server is C13's (MCP) and C15's (HTTP) business, since a running
server serves until its client leaves. One subprocess case per front-end proves a missing extra
exits 1 and names the fix. ``BINDS`` pin which addresses ``http`` listens on: loopback freely,
anything else only with ``ONYXWEB_SERVER_TOKEN`` set. ``LIMITED`` pin a start under an open-file
limit. A hard limit too low for the egress proxy's places exits 1 and names the limit, and so
does a raise the system refuses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from subprocess import run
from sys import executable
from typing import Any, Final, Literal

import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from onyxweb_server.__main__ import main as server_main

# `onyxweb-server` arguments -> exit code, stdout fragment, stderr fragment.
SERVER_COMMANDS: dict[str, tuple[list[str], int, str, str]] = {
    "help": (["--help"], 0, "usage: onyxweb-server", ""),
    "mcp_help": (["mcp", "--help"], 0, "usage: onyxweb-server mcp", ""),
    "no_command": ([], 1, "", "command"),
    "unknown_command": (["ftp"], 1, "", "invalid choice"),
    "unknown_argument": (["mcp", "--bogus"], 1, "", "unrecognized arguments: --bogus"),
    "http_help": (["http", "--help"], 0, "usage: onyxweb-server http", ""),
    "http_help_names_the_token": (["http", "--help"], 0, "ONYXWEB_SERVER_TOKEN", ""),
    "http_port_not_a_number": (["http", "--port", "abc"], 1, "", "invalid int value"),
}


@pytest.mark.parametrize("name", list(SERVER_COMMANDS))
def test_server_command(capsys: pytest.CaptureFixture[str], name: str) -> None:
    """``onyxweb-server``'s own arguments; starting the server is C13's.

    New test: the server serves until its client leaves, so no output table can drive it.
    """
    argv, code, prints, complains = SERVER_COMMANDS[name]
    try:
        got = server_main(argv)
    except SystemExit as se:  # argparse exits for --help and usage errors
        got = se.code if isinstance(se.code, int) else 1
    captured = capsys.readouterr()
    assert got == code, captured.err
    assert prints in captured.out and complains in captured.err
    if code == 1:
        assert captured.err.startswith("usage: onyxweb-server")
        assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    ("command", "missing", "extra"), [("mcp", "mcp", "mcp"), ("http", "fastapi", "http")]
)
def test_server_without_its_extra_exits_1_and_names_the_fix(
    command: str, missing: str, extra: str
) -> None:
    """Without a front-end's package ``onyxweb-server`` says what to install, not a traceback.

    New test: it needs an interpreter that can't import the package, so it runs in a subprocess.
    """
    block = (
        f"import sys; sys.modules[{missing!r}] = None; from onyxweb_server.__main__ import main; "
        f"raise SystemExit(main([{command!r}]))"
    )
    p = run(  # noqa: S603  # this interpreter, on a block of the test's own: no outside input
        [executable, "-c", block], capture_output=True, text=True, timeout=60, check=False
    )
    assert p.returncode == 1, p.stderr
    assert f"onyxweb-server[{extra}]" in p.stderr
    assert "Traceback" not in p.stderr


# --host, ONYXWEB_SERVER_TOKEN -> whether `http` starts listening.
BINDS: dict[str, tuple[str, str | None, bool]] = {
    "loopback": ("127.0.0.1", None, True),
    "localhost": ("localhost", None, True),
    "ipv6_loopback": ("::1", None, True),
    "every_interface_with_a_token": ("0.0.0.0", "s3cret", True),
    "every_interface": ("0.0.0.0", None, False),
    "ipv6_any": ("::", None, False),
    "a_private_address": ("192.168.1.5", None, False),
    "a_host_name": ("myhost.internal", None, False),
    "an_empty_token_is_no_token": ("0.0.0.0", "", False),
}


@pytest.mark.parametrize("name", list(BINDS))
def test_a_public_bind_needs_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """Only a loopback address starts without a token, and the token the CLI read is the app's.

    New test: starting is the one thing ``test_server_command`` cannot do, so ``uvicorn.run`` is
    replaced by a recorder.
    """
    host, token, starts = BINDS[name]
    started: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append((app, kw)))
    monkeypatch.delenv("ONYXWEB_SERVER_TOKEN", raising=False)
    if token is not None:
        monkeypatch.setenv("ONYXWEB_SERVER_TOKEN", token)
    try:
        code = server_main(["http", "--host", host])
    except SystemExit as se:
        code = se.code if isinstance(se.code, int) else 1
    err = capsys.readouterr().err
    if starts:
        assert code == 0, err
        [(app, kwargs)] = started
        assert kwargs["host"] == host
        if token:
            with TestClient(app) as client:  # the gate is on, and no browser is needed to see it
                assert (
                    client.post("/fetch", json={"url": "http://93.184.216.34/"}).status_code == 401
                )
    else:
        assert code == 1 and started == []
        assert err.startswith("usage: onyxweb-server")
        assert "ONYXWEB_SERVER_TOKEN" in err and host in err


@dataclass(frozen=True)
class Start:
    """A front-end started under an open-file limit, and what it says."""

    command: Literal["mcp", "http"]
    hard: int  # the hard open-file limit; the soft limit is 1024
    code: int  # the exit code
    says: tuple[str, ...] = ()  # fragments of stderr after the shared start, for exit 1
    refused: bool = field(default=False, kw_only=True)  # the system refuses to raise the limit


# A row is a start of 10 tabs, whose 640 places need 1856 open files.
TOO_LOW: Final = ("may open 1855", "RLIMIT_NOFILE", "ONYXWEB_SERVER_CONCURRENCY")
# A refused raise also prints the error the raise returned, and only a refused raise does.
REFUSED: Final = ("refused to raise", "from 1024 to 1856", "the system said: the cap said no")
LIMITED: Final[dict[str, Start]] = {
    "mcp_under_a_hard_limit_too_low": Start("mcp", 1855, 1, TOO_LOW),
    "http_under_a_hard_limit_too_low": Start("http", 1855, 1, TOO_LOW),
    "mcp_with_room_to_raise_its_limit": Start("mcp", 1856, 0),
    "http_with_room_to_raise_its_limit": Start("http", 1856, 0),
    "mcp_whose_raise_the_system_refuses": Start("mcp", 4096, 1, REFUSED, refused=True),
    "http_whose_raise_the_system_refuses": Start("http", 4096, 1, REFUSED, refused=True),
}


@pytest.mark.parametrize("name", list(LIMITED))
def test_open_file_limit(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], name: str
) -> None:
    """A server that may not open the files its egress proxy needs says so, and exits 1.

    It stands alone because the limit is the process's own: it is replaced here, and each
    front-end's ``run`` with it. ``SERVER_COMMANDS`` drives arguments only.
    """
    row = LIMITED[name]
    started: list[object] = []
    raised: list[tuple[int, int]] = []

    def run_mcp(server: FastMCP) -> None:
        started.append(server)

    def raise_to(_resource: int, limits: tuple[int, int]) -> None:
        if row.refused:
            raise PermissionError("the cap said no")
        raised.append(limits)

    monkeypatch.setenv("ONYXWEB_SERVER_CONCURRENCY", "10")
    monkeypatch.setattr("onyxweb_server.core.getrlimit", lambda _resource: (1024, row.hard))
    monkeypatch.setattr("onyxweb_server.core.setrlimit", raise_to)
    monkeypatch.setattr(uvicorn, "run", lambda app, **_kw: started.append(app))
    monkeypatch.setattr(FastMCP, "run", run_mcp)
    exited = server_main([row.command])
    captured = capfd.readouterr()
    assert exited == row.code, captured.err
    if row.code == 0:
        assert (len(started), raised) == (1, [(1856, row.hard)]), captured.err
        return
    assert (started, raised, captured.out) == ([], [], "")
    assert captured.err.startswith(
        "onyxweb-server: the egress proxy's 640 places need 1856 open files"
    )
    for fragment in row.says:
        assert fragment in captured.err, captured.err
    assert ("the system said" in captured.err) is row.refused, captured.err
    assert "Traceback" not in captured.err

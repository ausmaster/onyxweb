"""C7 lifecycle — launch, close and Chrome install leave nothing half-done.

5 general checks, each over a corpus:

- ``LIVES``: however a client lives and ends, it ends in time and leaves no Chrome process
  and no profile. A Chrome that died under it is named by every call, at once.

- ``OWNERS``: Chrome dies with the process that owns it, even one killed with no cleanup.

- ``PLACES``: the resolver finds a Chrome wherever one is, at that place's stage, and a Chrome
  that dies at launch is explained.

- ``CALLS``: an install call asks the downloader for what its arguments say.

- ``INSTALLS``: an install leaves the pinned build whole or changes nothing, and keeps every
  file that is not its engine's own.

A case is an input. ``test_engine_layout`` and ``test_find_chrome`` are small written tables.
"""

from __future__ import annotations

import signal
import sys
import urllib.request
from asyncio import iscoroutine, run
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from email.message import Message
from gc import collect
from io import BytesIO
from json import dumps
from os import environ, getpid, kill, listdir, pathsep
from pathlib import Path
from shutil import copy, rmtree, which
from subprocess import Popen
from subprocess import run as run_process
from tempfile import gettempdir
from threading import Thread, current_thread
from time import monotonic, perf_counter, sleep
from typing import Any, Final, Literal
from urllib.error import URLError
from urllib.response import addinfourl
from warnings import warn
from zipfile import ZipFile

import onyxweb.download as dl
import pytest
from onyxweb import (
    AsyncClient,
    ChromeExitedError,
    Client,
    OnyxwebDownloadError,
    OnyxwebError,
    aensure_chrome,
    ensure_chrome,
    find_chrome,
)
from psutil import AccessDenied, NoSuchProcess, Process, ZombieProcess, pid_exists

Engine = Literal["shell", "full"]
Ending = Literal["close", "context_manager", "aclose", "freed"]
Knobs = dict[str, Any]

PROC: Final[bool] = Path("/proc").is_dir()  # Chrome's processes are found by reading it
URL: Final[str] = "data:text/html,x"
CLOSE_BUDGET_S: Final[float] = 1.0  # a healthy close takes about 10 ms; generous for a loaded box
CLOSE_TIMEOUT_S: Final[float] = 3.0  # mirrors CLOSE_TIMEOUT in src/client.rs
# Full Chrome takes 0.15 s to exit, and over 1 s when 6 exit at once. A close that gave up on it
# takes `CLOSE_TIMEOUT_S`, so any faster one is whole. A slow one still gives a warning.
FULL_CLOSE_S: Final[float] = CLOSE_TIMEOUT_S
# Off Linux a close is held to the documented bound, and a warning gives its time.
SLOW_CLOSE_S: Final[float] = CLOSE_TIMEOUT_S + 1.0
DEAD_CALL_S: Final[float] = 1.0  # a call on a dead Chrome fails at once, not at a timeout
GONE_S: Final[float] = 5.0  # how long a killed process or a removed profile may take to go
ENGINES: Final[tuple[Engine, ...]] = ("shell", "full")
ENDINGS: Final[tuple[Ending, ...]] = ("close", "context_manager", "aclose", "freed")


def _now(value: object) -> object:
    """Give a call's result, run to its end when the call gave a coroutine."""
    return run(value) if iscoroutine(value) else value


def _chrome_children(*, zombies: bool = False) -> set[int]:
    """Chrome processes started by this test process; zombies (unreaped) only when asked."""
    pids: set[int] = set()
    for entry in (path.name for path in Path("/proc").iterdir()) if PROC else ():
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                stat = f.read()
        except OSError:
            continue
        name = stat[stat.index("(") + 1 : stat.rindex(")")]
        state, ppid = stat[stat.rindex(")") + 2 :].split()[:2]
        if int(ppid) == getpid() and "chrome" in name and (zombies or state != "Z"):
            pids.add(int(entry))
    return pids


def _settled(pids: set[int], within_s: float = CLOSE_BUDGET_S) -> bool:
    """Whether every pid has stopped: gone, or a zombie whose last thread has exited.

    A SIGKILLed leader shows `Z` while its other threads unwind, and `waitpid` — so
    `client.alive` — succeeds only after the last one.
    """
    deadline = monotonic() + within_s
    while monotonic() < deadline:
        busy = set()
        for pid in pids:
            try:
                with open(f"/proc/{pid}/stat") as f:
                    stat = f.read()
                threads = len(listdir(f"/proc/{pid}/task"))
            except OSError:
                continue  # already reaped
            if stat[stat.rindex(")") + 2 :].split()[0] != "Z" or threads > 1:
                busy.add(pid)
        if not busy:
            return True
        sleep(0.001)
    return False


def _own_profiles() -> set[Path]:
    """The temporary profiles this process's clients made (named ``onyxweb-<pid>-<n>``)."""
    return set(Path(gettempdir()).glob(f"onyxweb-{getpid()}-*"))


def _within(seconds: float, end: Callable[[Any], object], client: object) -> bool:
    """Run a blocking end on a thread, and say whether it returned in time.

    On a thread, an end that never returns fails its test, and does not hang the run.
    """
    thread = Thread(target=end, args=(client,), daemon=True)
    thread.start()
    thread.join(seconds)
    return not thread.is_alive()


def _failure(client: object, call: str) -> BaseException:
    """Give what a call on a dead Chrome raises, or for ``batch`` returns in the URL's place."""
    try:
        got = _now(getattr(client, call)([URL] if call == "batch" else URL))
    except BaseException as error:  # noqa: BLE001  # a panic is a BaseException, so it shows
        return error
    assert call == "batch", got
    assert isinstance(got, list), got  # `batch` returns a list on both clients
    assert isinstance(got[0], BaseException), got
    return got[0]


@dataclass(frozen=True)
class Life:
    """How 1 client lives and ends."""

    engine: Engine = "shell"
    ending: Ending = "close"
    chrome: Literal["running", "killed", "frozen"] = "running"  # Chrome's state at the end


LIVES: Final[dict[str, Life]] = {
    **{f"{engine}_{ending}": Life(engine, ending) for engine in ENGINES for ending in ENDINGS},
    # A Chrome that died under a live client is named by every call, and the client still ends.
    **{f"killed_{ending}": Life(ending=ending, chrome="killed") for ending in ENDINGS},
    # A frozen Chrome answers no shutdown command, so `CLOSE_TIMEOUT_S` bounds its close.
    "frozen": Life(chrome="frozen"),
}
ENDS: Final[dict[str, Callable[[Any], object]]] = {
    "close": lambda client: client.close(),
    "context_manager": lambda client: client.__exit__(None, None, None),
    "aclose": lambda client: run(client.aclose()),
}
DEAD_CALLS: Final[tuple[str, ...]] = ("fetch", "screenshot", "fetch_all", "batch")


def _kill_under(client: Client | AsyncClient, launched: set[int]) -> None:
    """Kill Chrome under a live client, and check every call shape names its exit at once."""
    for pid in launched:
        kill(pid, signal.SIGKILL)
    assert _settled(launched, within_s=GONE_S), "Chrome survived SIGKILL"
    deadline = monotonic() + DEAD_CALL_S
    while client.alive and monotonic() < deadline:
        sleep(0.001)
    assert not client.alive, f"alive still read true {DEAD_CALL_S} s after Chrome was gone"
    for call in DEAD_CALLS * 3:
        began = perf_counter()
        error = _failure(client, call)
        assert perf_counter() - began < DEAD_CALL_S
        assert isinstance(error, ChromeExitedError), f"{type(error).__name__}: {error}"
        assert (error.kind, error.url) == ("chrome_exited", URL)
        assert "exited" in str(error), str(error)
        assert "create a new" in str(error), str(error)


def _end_within(budget: float, life: Life, held: list[Any], launched: set[int]) -> bool:
    """End the held client as `life` says, and give whether the end returned within `budget`.

    A frozen Chrome is killed once the end returns or overruns.
    """
    began = perf_counter()
    try:
        if life.ending == "freed":
            held.clear()
            collect()
            return perf_counter() - began < budget
        return _within(budget, ENDS[life.ending], held[0])
    finally:
        if life.chrome == "frozen":
            for pid in launched:
                kill(pid, signal.SIGKILL)  # also unblocks an end that overran


@pytest.mark.parametrize("name", list(LIVES))
def test_life(name: str, capfd: pytest.CaptureFixture[str]) -> None:
    """However a client lives and ends, it ends in time and leaves no Chrome and no profile.

    After its end a second end does nothing and a fetch is refused. A Chrome killed under it
    is named by every call shape, 3 times over.
    """
    life = LIVES[name]
    if life.chrome != "running" and not PROC:
        pytest.skip("stopping Chrome from outside reads /proc")
    children, profiles = _chrome_children(), _own_profiles()
    made = AsyncClient if life.ending == "aclose" else Client
    held: list[Any] = [made(concurrency=1, engine=life.engine)]  # the only reference to it
    if life.ending == "context_manager":
        held[0].__enter__()
    _now(held[0].fetch(URL))
    launched, profile = _chrome_children() - children, _own_profiles() - profiles
    assert held[0].alive
    assert len(profile) == 1
    assert launched or not PROC

    if life.chrome == "killed":
        _kill_under(held[0], launched)
    if life.chrome == "frozen":
        for pid in launched:
            kill(pid, signal.SIGSTOP)

    budget = CLOSE_BUDGET_S
    if life.chrome == "frozen":
        budget = CLOSE_TIMEOUT_S + 1.0
    elif not PROC:
        budget = SLOW_CLOSE_S
    elif life.engine == "full":
        budget = FULL_CLOSE_S
    began = perf_counter()
    assert _end_within(budget, life, held, launched), f"the end was still running after {budget} s"
    if life.chrome != "frozen" and (took := perf_counter() - began) > CLOSE_BUDGET_S:
        warn(f"{name}: the end took {took:.2f} s", stacklevel=1)
    if life.chrome == "frozen":
        # The warning shows the budget was hit, so the bound above is not vacuous. Chrome is
        # then killed when the client is freed, so its process is looked for after that.
        assert "did not shut down" in capfd.readouterr().err
    else:
        assert _settled(launched), "Chrome still runs after the end, with the client referenced"
        assert not launched & _chrome_children(zombies=True), "Chrome left unreaped"
    if held:
        assert not held[0].alive
        assert _within(CLOSE_BUDGET_S, ENDS[life.ending], held[0])  # a second end does nothing
        with pytest.raises(RuntimeError, match="closed"):
            _now(held[0].fetch(URL))
        held.clear()
        collect()

    deadline = monotonic() + GONE_S
    while profile & _own_profiles() and monotonic() < deadline:
        sleep(0.05)
    assert not profile & _own_profiles(), f"profile left behind: {profile}"
    assert _settled(launched, within_s=GONE_S), "Chrome still runs after the client is freed"


def _chrome_tree(root_pid: int) -> set[int]:
    """Every live Chrome process descended from `root_pid`, on any platform."""
    try:
        root = Process(root_pid)
        candidates = [root, *root.children(recursive=True)]
    except NoSuchProcess:
        return set()
    tree: set[int] = set()
    for p in candidates:
        with suppress(NoSuchProcess, ZombieProcess, AccessDenied):
            if "chrome" in p.name().lower():
                tree.add(p.pid)
    return tree


# Engine and sandbox as the owning process launches Chrome: the wrapper stops every one.
OWNERS: Final[list[tuple[Engine, bool]]] = [
    ("shell", True),
    ("full", True),
    ("shell", False),
    ("full", False),
]


@pytest.mark.parametrize(("engine", "sandbox"), OWNERS)
def test_owner_killed(tmp_path: Path, engine: Engine, *, sandbox: bool) -> None:
    """Chrome's whole tree dies with the process that owns it, killed with no cleanup.

    `Browser`'s own drop needs the owning process's runtime to get a turn, which an abrupt
    kill never gives. Only the owner is killed here, not its process group.
    """
    if engine == "full" and find_chrome(engine="full") is None:
        pytest.skip("full Chrome is not installed")
    script = tmp_path / "spawn_client.py"
    ready = tmp_path / "ready"
    script.write_text(
        "import onyxweb\n"
        f"c = onyxweb.Client(concurrency=1, engine={engine!r}, sandbox={sandbox!r})\n"
        "c.fetch('data:text/html,<html></html>')\n"
        f"open({str(ready)!r}, 'w').close()\n"
        "import time; time.sleep(60)\n"
    )
    proc = Popen([sys.executable, str(script)])
    try:
        deadline = monotonic() + 15.0
        while not ready.exists():
            assert monotonic() < deadline, "Client() in the subprocess never became ready"
            sleep(0.1)
        sleep(0.5)  # let the pool's tab finish opening (zygote/GPU/renderer too)
        tree = _chrome_tree(proc.pid)
        assert tree, "expected the subprocess to have a live Chrome process tree"
        proc.kill()  # only the owning process — SIGKILL on POSIX, TerminateProcess on Windows
        deadline = monotonic() + GONE_S
        while monotonic() < deadline and any(pid_exists(pid) for pid in tree):
            sleep(0.05)
        assert not any(pid_exists(pid) for pid in tree), f"orphaned Chrome survived: {tree}"
    finally:
        # A launch that never became ready is still running; kill it so the failure reports that,
        # rather than this wait timing out.
        proc.kill()
        proc.wait(timeout=5)
        for pid in _chrome_tree(proc.pid):
            with suppress(NoSuchProcess, AccessDenied):
                Process(pid).kill()
        # A killed owner removes nothing, so its profile is removed here.
        for left in Path(gettempdir()).glob(f"onyxweb-{proc.pid}-*"):
            rmtree(left, ignore_errors=True)


@dataclass(frozen=True)
class Place:
    """Where a stub Chrome sits, the knobs that look for it, and what its failed launch says."""

    stage: Literal["explicit arg", "bundled", "PATH"]  # as the resolver's log names it
    knobs: Knobs = field(default_factory=dict)
    says: tuple[str, ...] = ()
    silent: tuple[str, ...] = ()


# The stub exits at once, so a Chrome that was found fails to launch, and is not "not found".
# Chrome's stderr may not reach the error, so the sandbox hint rests on the early exit.
PLACES: Final[dict[str, Place]] = {
    "explicit_names_the_sandbox_fix": Place(
        "explicit arg", says=("sandbox=False", "ONYXWEB_CHROME__SANDBOX", "Docker", "BBOT")
    ),
    # The hint would mislead with the sandbox already off.
    "explicit_with_the_sandbox_off": Place(
        "explicit arg", {"sandbox": False}, silent=("sandbox=False",)
    ),
    # A bundled stub sits where the downloader puts that engine's build.
    "bundled_shell": Place("bundled"),
    "bundled_full": Place("bundled", {"engine": "full"}),
    "on_path": Place("PATH"),
}
_LAUNCH: Final[str] = (
    "import json, sys, onyxweb\n"
    "try:\n"
    "    onyxweb.Client(launch_timeout_ms=5000, **json.loads(sys.argv[1]))\n"
    "except (onyxweb.OnyxwebError, TimeoutError) as error:\n"
    "    print(error)\n"
    "else:\n"
    "    print('launched')\n"
)


@pytest.mark.parametrize("name", list(PLACES))
def test_resolver(tmp_path: Path, name: str) -> None:
    """The resolver finds a Chrome where one is, at that place's stage, and explains its exit.

    The launch runs in a process of its own, with the resolver's log on: the log names the
    stage and the binary. A system Chrome is found before ``PATH`` is searched.
    """
    place = PLACES[name]
    windows = sys.platform == "win32"
    exits_at_once = which("hostname" if windows else "true")
    assert exits_at_once, "no stub binary to copy"
    knobs, env = dict(place.knobs), {**environ, "ONYXWEB_LOG": "debug"}
    if place.stage == "explicit arg":
        stub = tmp_path / ("chrome.exe" if windows else "chrome")
        knobs["chrome_path"] = str(stub)
    elif place.stage == "bundled":
        key = dl.current_platform_key()
        if key not in dl.CFT_PLATFORM:
            pytest.skip("no downloadable build for this platform")
        _, binary, sub = dl._engine_download(  # noqa: SLF001  # the downloader's own layout
            knobs.get("engine", "shell"), dl.CFT_PLATFORM[key]
        )
        stub = tmp_path / "_binaries" / key / sub / binary
        env["ONYXWEB_PKG_DIR"] = str(tmp_path)
    else:
        stub = tmp_path / "bin" / ("chrome.exe" if windows else "chrome")
        env["ONYXWEB_PKG_DIR"] = str(tmp_path)
        env["PATH"] = str(stub.parent) + pathsep + environ["PATH"]
    stub.parent.mkdir(parents=True, exist_ok=True)
    copy(exits_at_once, stub)
    out = run_process(  # noqa: S603  # fixed argv: the interpreter, a constant and the case's knobs
        [sys.executable, "-c", _LAUNCH, dumps(knobs)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    said, log = out.stdout.strip(), out.stderr.replace("\\", "/")
    if place.stage == "PATH" and "resolved from system" in log:
        pytest.skip("a system Chrome is found before PATH is searched")
    assert f"resolved from {place.stage}: {stub.as_posix()}" in log, out.stderr
    assert said, out.stderr
    assert said != "launched", out.stderr
    for fragment in place.says:
        assert fragment in said, said
    for fragment in place.silent:
        assert fragment not in said, said


@dataclass(frozen=True)
class Call:
    """An install call, and the downloads it must ask for."""

    make: Callable[[Path], object]  # given the temp dir: the call's result, or its coroutine
    asks: tuple[tuple[Engine, bool], ...]  # engine and force of each download, in order
    dest: Literal["tmp", "default"] = "tmp"  # "default" is the package's own `_binaries`
    env: dict[str, str] = field(default_factory=dict)
    code: bool = False  # it returns an exit code, not the binary's path
    off_thread: bool = False  # the download runs off the caller's thread


CALLS: Final[dict[str, Call]] = {
    "ensure_dest_as_path": Call(
        lambda tmp: ensure_chrome(dest=tmp, engine="shell"), (("shell", False),)
    ),
    "ensure_dest_as_str": Call(lambda tmp: ensure_chrome(dest=str(tmp)), (("shell", False),)),
    "ensure_default_dest": Call(lambda _tmp: ensure_chrome(), (("shell", False),), dest="default"),
    "ensure_force": Call(lambda tmp: ensure_chrome(dest=tmp, force=True), (("shell", True),)),
    "ensure_full": Call(lambda tmp: ensure_chrome(dest=tmp, engine="full"), (("full", False),)),
    # The awaited form keeps the event loop free: its download runs on another thread.
    "aensure": Call(
        lambda tmp: aensure_chrome(dest=tmp, engine="full"), (("full", False),), off_thread=True
    ),
    # `install_chrome` is behind `onyxweb --install`: every engine, unless 1 is named.
    "install_every_engine": Call(
        lambda tmp: dl.install_chrome(dest=tmp), (("shell", False), ("full", False)), code=True
    ),
    "install_the_shell": Call(
        lambda tmp: dl.install_chrome(dest=tmp, engine="shell"), (("shell", False),), code=True
    ),
    "install_full": Call(
        lambda tmp: dl.install_chrome(dest=tmp, engine="full"), (("full", False),), code=True
    ),
    # The configured engine picks what `Client()` drives, not what a setup step leaves out.
    "install_with_an_engine_configured": Call(
        lambda tmp: dl.install_chrome(dest=tmp),
        (("shell", False), ("full", False)),
        env={"ONYXWEB_CHROME__ENGINE": "full"},
        code=True,
    ),
    "install_force": Call(
        lambda tmp: dl.install_chrome(dest=tmp, force=True),
        (("shell", True), ("full", True)),
        code=True,
    ),
}


@pytest.mark.parametrize("name", list(CALLS))
def test_install_arguments(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    """An install call asks the downloader for what its arguments say, and returns its answer."""
    call = CALLS[name]
    monkeypatch.delenv("ONYXWEB_CHROME__ENGINE", raising=False)  # the default engine reads it
    for key, value in call.env.items():
        monkeypatch.setenv(key, value)
    caller, asked = current_thread(), []

    def download_for(
        internal_key: str,
        *,
        engine: str,
        dest_root: Path,
        force: bool = False,
        verbose: bool = True,
    ) -> Path:
        asked.append((engine, dest_root, force, current_thread() is not caller))
        return dest_root / internal_key / engine

    monkeypatch.setattr(dl, "download_for", download_for)
    got = _now(call.make(tmp_path))
    dest = tmp_path.resolve() if call.dest == "tmp" else dl.default_dest_dir().resolve()
    assert asked == [(engine, dest, force, call.off_thread) for engine, force in call.asks]
    assert got == (0 if call.code else dest / dl.current_platform_key() / call.asks[-1][0])


def _archive(members: dict[str, bytes]) -> bytes:
    """Give a zip archive holding these members."""
    held = BytesIO()
    with ZipFile(held, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return held.getvalue()


def _refuse(_zip_base: str, _binary: str) -> bytes:
    raise URLError("name resolution failed")


PLATFORM: Final[str] = "linux_x86_64"
BUILD: Final[dict[str, bytes]] = {"icudtl.dat": b"ICU"}  # a build's files beside its binary
# What the origin answers, given the archive's top directory and the binary's name in it.
SERVES: Final[dict[str, Callable[[str, str], bytes]]] = {
    "build": lambda base, binary: _archive(
        {f"{base}/{name}": data for name, data in {binary: b"NEW", **BUILD}.items()}
    ),
    "nothing": _refuse,
    "garbage": lambda _base, _binary: b"this is not a zip",
    "escape": lambda base, _binary: _archive({f"{base}/../../evil": b"pwned"}),
}


@dataclass(frozen=True)
class Install:
    """What is installed before, what the origin serves, and how the install must fail."""

    engine: Engine = "shell"
    binary: bytes | None = b"OLD"  # None is nothing installed
    marker: str | None = dl.CHROME_VERSION  # the version the install recorded, or nothing
    force: bool = False
    serves: Literal["build", "nothing", "garbage", "escape"] = "build"
    fails: str = ""  # what the error says, for an install that must fail
    platform: str = PLATFORM
    alone: bool = False  # nothing at all sits in the platform directory before


INSTALLS: Final[dict[str, Install]] = {
    "nothing_installed": Install(binary=None, marker=None, alone=True),
    "the_pinned_build": Install(),
    "an_older_build": Install(marker="1.0.0.0"),
    "a_build_that_recorded_nothing": Install(marker=None),
    "the_pinned_build_forced": Install(force=True),
    "an_empty_binary": Install(binary=b""),
    # The full engine keeps its binary and its marker in `full/`.
    "full_an_older_build": Install("full", marker="1.0.0.0"),
    "full_the_pinned_build": Install("full"),
    # A URLError is an OSError; a host app catches 1 onyxweb type, not urllib's.
    "the_network_fails": Install(force=True, serves="nothing", fails="failed to install"),
    "a_corrupt_archive": Install(force=True, serves="garbage", fails="failed to install"),
    "a_member_that_escapes": Install(force=True, serves="escape", fails="unsafe path"),
    # Chrome for Testing publishes no linux-arm64 build; the error says what to do instead.
    "a_platform_with_no_build": Install(
        force=True, serves="nothing", fails="linux-arm64", platform="linux_aarch64"
    ),
}


def _tree(root: Path) -> dict[str, bytes]:
    """Give every file under a directory, by its path from there."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("name", list(INSTALLS))
def test_install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    """An install leaves the pinned build whole or changes nothing, and keeps what is not its own.

    A build is kept only when its binary holds bytes, it recorded the pinned version and the
    install is not forced. Every other install downloads, with a socket timeout, and leaves
    the served build and nothing of the one before. A failed install changes no file. The other
    engine's build and the bundled wrapper sit in the same platform directory, and survive.
    No install leaves a directory of its own beside the platform's.
    """
    install = INSTALLS[name]
    zip_base, binary, sub = dl._engine_download(  # noqa: SLF001  # the downloader's own layout
        install.engine, "linux64"
    )
    other = dl._engine_download(  # noqa: SLF001  # the other engine's layout
        "full" if install.engine == "shell" else "shell", "linux64"
    )
    home = tmp_path / install.platform
    own = (sub + "/") if sub else ""
    foreign = {"wrapper/onyxweb_wrapper": b"WRAPPER", Path(other[2], other[1]).as_posix(): b"OTHER"}
    if install.alone:
        foreign = {}
    before = dict(foreign)
    if install.binary is not None:
        before |= {own + binary: install.binary, own + "old.pak": b"STALE"}
    if install.marker is not None:
        before[own + dl.VERSION_MARKER] = install.marker.encode()
    for path, data in before.items():
        (home / path).parent.mkdir(parents=True, exist_ok=True)
        (home / path).write_bytes(data)
    timeouts: list[float | None] = []

    def urlopen(url: str, timeout: float | None = None) -> addinfourl:
        timeouts.append(timeout)
        return addinfourl(BytesIO(SERVES[install.serves](zip_base, binary)), Message(), url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    def download() -> Path:
        return dl.download_for(
            install.platform,
            engine=install.engine,
            dest_root=tmp_path,
            force=install.force,
            verbose=False,
        )

    kept = bool(install.binary) and install.marker == dl.CHROME_VERSION and not install.force
    after = before
    if install.fails:
        with pytest.raises(OnyxwebDownloadError, match=install.fails) as caught:
            download()
        assert isinstance(caught.value, OnyxwebError)
        assert isinstance(caught.value, RuntimeError)
    else:
        assert download() == home / sub / binary
        assert timeouts == ([] if kept else [dl.DOWNLOAD_TIMEOUT_S])
    if not kept and not install.fails:
        served = {binary: b"NEW", **BUILD, dl.VERSION_MARKER: dl.CHROME_VERSION.encode()}
        after = foreign | {own + path: data for path, data in served.items()}
    assert _tree(home) == after
    assert [entry.name for entry in tmp_path.iterdir()] == [install.platform]


def test_engine_layout() -> None:
    """The downloader's layout for each engine is the one the Rust resolver looks in."""
    assert dl._engine_download("full", "linux64") == ("chrome-linux64", "chrome", "full")
    assert dl._engine_download("shell", "linux64") == (
        "chrome-headless-shell-linux64",
        "chrome-headless-shell",
        "",
    )
    assert dl._engine_download("full", "win64")[1] == "chrome.exe"
    # The macOS zip holds an app bundle, and Chrome's executable sits inside it, not beside it.
    for mac in ("mac-arm64", "mac-x64"):
        assert dl._engine_download("full", mac) == (
            f"chrome-{mac}",
            "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
            "full",
        )
    assert dl._engine_download("shell", "mac-arm64")[1] == "chrome-headless-shell"
    with pytest.raises(ValueError):
        dl._engine_download("bogus", "linux64")


def _unknown_platform() -> str:
    raise OnyxwebDownloadError("unsupported host platform: FreeBSD/amd64")


@pytest.mark.parametrize("state", ["absent", "present", "unknown_platform"])
def test_find_chrome(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: str) -> None:
    """``find_chrome`` answers "installed?" with a path or None, and never raises."""
    if state == "unknown_platform":
        # A host app calls it to decide whether to download, on hosts we can't map too.
        monkeypatch.setattr(dl, "current_platform_key", _unknown_platform)
        assert find_chrome(dest=tmp_path) is None
        return
    key = dl.current_platform_key()
    cft = dl.CFT_PLATFORM.get(key)
    if cft is None:
        pytest.skip("no downloadable build for this platform")
    _, binary_name, _ = dl._engine_download("shell", cft)
    binary = tmp_path / key / binary_name
    if state == "present":
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"x")
    expected = binary if state == "present" else None
    assert find_chrome(dest=tmp_path, engine="shell") == expected

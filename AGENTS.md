# onyxweb

onyxweb turns a URL into fully rendered HTML, and optionally a screenshot. A Rust core drives
Chrome over the Chrome DevTools Protocol (CDP). Python is a thin typed API over that core.
`onyxweb-server` is a second distribution that presents the library over MCP and HTTP.

This file holds what stays true about the repository: its layout, its invariants and how work
is done here. It holds no history and no measurement.

- Dated decisions, and the numbers behind them, are in `DECISIONS.md`.
- What changed for a caller is in each project's `CHANGELOG.md`.
- The public API is documented in the docstrings of `python/onyxweb/src/onyxweb/__init__.py`
  and `config.py`. For a field or a signature, read the code.

## Layout

```
Cargo.toml  src/  README.md  LICENSE  # the Rust crate, at the repo root
python/onyxweb/                       # the library (maturin): pyproject.toml, CHANGELOG.md
    src/onyxweb/  tests/              #   package (with onyxweb.testing), contracts C1-C12, C17
python/server/                        # onyxweb-server (hatchling): pyproject.toml, CHANGELOG.md
    onyxweb_server/  tests/           #   package, contracts C13-C16, C18
```

- Each project owns its build, tests, tool settings and `dev` group. The root `pyproject.toml`
  is a virtual uv workspace only.
- Run `pytest`, `ruff` and `mypy` from inside a project, 1 project at a time. Both have a
  top-level `conftest.py`.
- No test imports across projects, except the server's use of the public `onyxweb.testing`.
  The page fixture `BUCKET_PAGE` is copied into the server's conftest on purpose.

## Architecture

```
Python (python/onyxweb/src/onyxweb/)   thin typed API
  __init__.py   Client / AsyncClient, results, module-level fetch
  config.py     pydantic config models;  presets/{shell,full}/
  records.py    bucket records, lazy Bucket, views, overview
  download.py   install and find the pinned Chrome
  testing.py    FakeClient, a stand-in for AsyncClient
  │  PyO3
  ▼
Rust extension (src/, built as _onyxweb)
  lib.rs      module entry, logging init
  client.rs   Client pyclass; sync and async methods over shared do_*_inner
  engine.rs   capture_page: navigate, wait, capture; anti-bot detection
  pool.rs     PagePool / PageGuard: reusable tabs per client
  dom.rs      Dom, Element, Buckets over 1 lazy parse
  config.rs   Rust mirror of the pydantic config
  chrome.rs   Chrome resolver: explicit path, bundled, system, PATH
  error.rs    OnyxError to TimeoutError / OnyxwebError, and the kinds
  result.rs   data carried from Rust to Python
  hash.rs     md5 / sha256 / mmh3 digests of body and headers
  runtime.rs  the process-wide tokio runtime
  seams.rs    fault injectors for the tests (cargo feature test-seams)
  │  spawns, through src/bin/onyxweb_wrapper.rs
  ▼
chrome-headless-shell or full Chrome, over CDP (chromiumoxide)

python/server/onyxweb_server/
  core.py     ServerCore: all policy
  egress.py   EgressProxy: the address guard
  mcp.py  http.py  __main__.py   the front-ends
```

2 engines exist. The shell is fast and gets blocked more; full Chrome passes more
anti-bot checks. A change to navigation, capture or anti-bot holds on both, or says which
engine it leaves out.

### Threading

- `Client` and `AsyncClient` hold `Arc<Browser>`, `Arc<PagePool>` and
  `Arc<RwLock<ClientConfigRs>>`. 1 client is safe to share across threads.
- Each operation has 1 async `do_*_inner`. A sync method runs it as
  `py.detach(|| runtime.block_on(...))`, with the GIL released.
- An async method returns `future_into_py(...)`, with no `detach`. Never fork a body for the
  second shape.
- The pool's `Semaphore` caps pages in flight at `concurrency`. Further callers queue in
  `acquire()`.

### Page pool

- The pool opens `concurrency` tabs at launch. A fetch takes a warm tab, navigates, captures
  and gives it back. No tab is opened or closed per URL.
- Each tab has its own browser context, so cookies and storage are per tab. What a site stored
  under its own origin stays on that tab for the tab's life.
- The context carries the proxy. Proxy credentials go through chromiumoxide's
  `page.authenticate`, which owns the `Fetch` domain on that tab.
- `block_navigation` uses `Fetch` too. Under an authenticated proxy the engine warns and
  skips it.
- A config change bumps the pool's `generation`. A stale tab is made again at its next
  `acquire`, because a tab applies its settings only at creation.
- `PageGuard` gives the tab back on drop. It holds the semaphore permit for the tab's life.

- Native dialogs are dismissed, so a page that calls `alert` cannot hang the lifecycle.
- A fetch that does not end cleanly has its tab replaced in the same browser context. That
  covers a timeout, a failure and a return before `load`.

### Per-fetch cleanup

Per-call state that changes the tab is undone before the tab goes back, on success and on
error. That state is init scripts, URL blocks, extra headers and navigation blocking.
`engine::capture_page` registers it before the navigation and undoes it after the capture.
C4 checks every such setting against a fresh client.

### Navigation and capture

- The engine subscribes to lifecycle events before `page.goto`. It navigates, awaits the
  `wait_until` event, settles, then captures.
- A URL that differs from the tab's page only by fragment leaves for `about:blank` first, so
  it loads fresh. `hash_navigation="continue"` opts out and moves inside the loaded document.
- Capture reads URL, main response and HTML as 1 snapshot of 1 document.
- A page can replace itself during the read. Capture then waits for the replacing document
  and reads again, at most `MAX_DOCUMENT_REPLACEMENTS` times.

### Errors

- A timeout is the builtin `TimeoutError`. Everything else is `onyxweb.OnyxwebError`, a
  `RuntimeError` subclass.
- Each carries `.kind` and `.url`, attached by `OnyxError::into_py_err`. It carries
  `.status_code` when the origin's own answer is the cause.
- `error::navigation_failure` is the 1 place a refused navigation is classified.
- `error::ALL_KINDS` is the closed list of kinds, exported as `onyxweb.error_kinds()`. The
  server's `http.STATUS` maps every kind, and C15 fails when it lacks 1.
- `batch` returns a failure as an exception instance in the URL's place. It never raises.

### Anti-bot

- `RenderResult.anti_bot` is set on every fetch, whatever `bypass_anti_bot` says.
- `engine.rs` runs 3 detectors in order: `header_signal`, `block_vendor`, `challenge_vendor`.
- A marker only an interstitial can carry matches at any size. A marker an ordinary page can
  carry matches only on a small stub, or together with others.
- A vendor name is used to detect, never to remedy. The bypass presses only a control the page
  held closed and then opened, once.
- An origin's refusal is reported as the origin's, never as a browser fault. A challenge stub
  is never handed back without `.anti_bot` saying so.

### Output model

- `RenderResult` is the page sorted into lazy buckets. `.html` is the string.
- Buckets, `dom`, `text`, `main_text`, `published`, `overview` and search read 1 lazy parse in
  `src/dom.rs`. No view can disagree with another, and a display never builds a body.
- Output is deterministic: the same input gives the same bytes. Callers store it and compare.
- An `Element` keeps its place in that parse, and a query on it selects there.

### onyxweb-server

- `core.ServerCore` holds all policy: the URL guard, the option ceilings, the page store and
  the browser clients. MCP and HTTP only present it.
- A front-end reaches the browser only through the core's `fetch`, `screenshot`, `fetch_all`
  and `batch`. None of them takes caller JavaScript or actions.
- `FetchOptions` and `ShotOptions` are the only knobs a caller has, each with a ceiling.
  `CoreConfig` reads the limits from `ONYXWEB_SERVER_*`.
- Every refusal is a `Refused` subclass that carries its `code`. `http._problem` is the 1
  place a failure becomes a status and a kind.
- `core.VIEWS` is the registry of views a caller may `select`. A route is a capture; a view
  of it is an option, never a route.
- The server fetches and presents. What a caller does with a page is the caller's.

- `egress.EgressProxy` is a loopback forward proxy that every default client uses. It resolves
  a host once, refuses any address that is not public, and connects to the checked address.
- A proxy carries TCP only, so the clients also launch with WebRTC held to proxied routes.
- stdout carries the page or the protocol and nothing else. Logs go to stderr, 1 line per
  call, with host and path only.
- `onyxweb.testing` (C17) gives `FakeClient`, whose signatures are pinned to the real
  client's. The server's tests use it.

## Build

```bash
uv sync --all-packages --group dev            # venv, both projects, their dev tools
onyxweb --install                             # fetch both pinned Chrome builds
cd python/onyxweb                             # maturin builds from the project folder
maturin develop --uv --features test-seams    # rebuild the extension for the tests
maturin build --release --out ../../dist      # a release wheel: no test seams
```

- Chrome is fetched after install, not shipped in the wheel.
- The cargo feature `test-seams` adds the fault injectors C4 drives. The gate and CI's tested
  wheels build with it, and a release wheel holds none.

## Test

```bash
cd python/onyxweb                     # or python/server
uv run pytest                         # the project's suite, on up to 8 workers
uv run pytest -n 0 tests/test_x.py    # 1 file, serially
uv run pytest -m benchmark -s tests/test_c11_real_sites.py   # live sites, opt-in
```

- The suite is Python end to end; it has no Rust unit tests, by choice.
- Each xdist worker has its own Chrome and its own profile.
- Never run 2 test runs at once.
- Never pipe a test runner through `tail` or `head`: on a hang it shows nothing. Write its
  output to a file and read the file after it exits.

### Contracts

Every test pins a contract: a promise that an input gives an expected output. A contract is
tested as a few general checks, and each check runs over a corpus of inputs. The suite grows
by inputs, not by a test per change or per edge case. The rules are in
`python/onyxweb/tests/AGENTS.md`; read that file before any test.

Each contract owns 1 test file in its own project's `tests/`. The file's docstring states the
contract in full. This table is the registry.

| ID | Contract | Promise | File |
|---|---|---|---|
| C1 | Capture | A page and capture knobs give HTML, console, script results and screenshot at the configured wait point. | `test_c1_capture` |
| C2 | Response metadata | A server response gives status, headers, redirects, certificate and hashes for the main frame only. | `test_c2_response` |
| C3 | Config | A knob through any entry path validates, lands at its path, and takes effect when its rule says. | `test_c3_config` |
| C4 | Isolation | A fetch after any earlier fetches gives what a fresh client gives. | `test_c4_isolation` |
| C5 | Failure | A failure cause gives 1 exception with exact `.kind` and `.url`, soon, and the tab serves the next fetch. | `test_c5_failures` |
| C6 | API shapes | 1 input through sync, async, module-level, `batch`, `fetch_all` or threads gives the same result. | `test_c6_api_shapes` |
| C7 | Lifecycle | Launch, close, a dead Chrome and Chrome install leave no process, no profile and no hung call. | `test_c7_lifecycle` |
| C8 | Output model | Buckets, views, overview, search, `dom` and `text` agree with the HTML and each other. | `test_c8_output_model` |
| C9 | Anti-bot | Status, headers and body give 1 `AntiBot` verdict or `None`; bypass recovers a block or waits out a challenge. | `test_c9_anti_bot` |
| C10 | Stealth identity | A stealth preset makes every fingerprint surface report 1 consistent identity. | `test_c10_stealth` |
| C11 | Real sites | A live site behaves as the local contracts promise; opt-in by marker. | `test_c11_real_sites` |
| C12 | CLI | Arguments give an exit code, stdout, stderr and written files. | `test_c12_cli` |
| C13 | Agent tools | A tool call gives bounded text or an image that agrees with the page, under the untrusted label. | `test_c13_agent_tools` |
| C14 | Server core | A core call on any input and limits gives 1 outcome and every effect. | `test_c14_server_core` |
| C15 | HTTP API | A request gives a status, body shape, headers and encoding; a failure maps from its kind to 1 status. | `test_c15_http_api` |
| C16 | Server CLI | Arguments to `onyxweb-server` give an exit code, stdout and stderr; a refusal to start names its fix. | `test_c16_server_cli` |
| C17 | Testing helpers | The fake client acts as `AsyncClient` does: same signatures, same errors, its calls recorded. | `test_c17_testing_helpers` |
| C18 | Egress guard | The server connects only to public addresses, whatever asks; a full proxy turns a connection away in bounded time. | `test_c18_egress_guard` |

Classify, then extend. Before a red test:

1. Name the contract each part of the change belongs to.

2. When no contract fits, add a row to the registry first, with its own file.

3. Find the general check that states the behavior, and run it on an input that shows the
   fault. Add the input to the corpus only when no input there shows it.

4. Add a general check only when no check in the contract states the behavior. Run it over
   the whole corpus; its docstring states the property.

Every input follows these rules:

- Invalid input is an input too. Its check asserts the exception type and a message that
  names the fix.
- Assert the code path: an error's `.kind`, and a positive control beside every "must not
  happen". An earlier validation step can otherwise hollow a check out.
- A test that cannot fail is deleted or repaired, never kept.

## Conventions

The maintainer keeps 2 rule files outside this repo, 1 for Python and 1 for prose. They bind
every Python line here and every line of prose: docstrings, comments, README, CHANGELOG and
commit messages. Each project's ruff and mypy settings carry the part a tool can check. This
file wins where it differs. Check each commit's diff against both files before it is made, and
report the rule, the line and the fix. A commit with a known violation is not done.

### Rust

- Edition 2024, stable toolchain. `thiserror` for every error type. `Arc` and `parking_lot`
  for shared state, since `Client` is `Send`.
- `cargo fmt --all -- --check` passes. `cargo clippy --all-targets -- -D warnings` passes as
  it is and with `--features test-seams`.
- The wrapper builds with `cargo build --release --bin onyxweb_wrapper --no-default-features`.
  Every extension dependency sits behind the default `extension` feature, so the wrapper
  skips them.

### Python

- Python 3.11 is the floor, so `type` statements, `@override` and `lazy` imports wait.
- pydantic owns all config validation. Rust accepts `.model_dump()` dicts.
- mypy strict and ruff pass. Public symbols carry Google-style docstrings.
- A comment explains why, not what. It carries no date and no history.
- Extract a helper only at 3 real callsites. The `do_*_inner` pair is the 1 exception.

### Test first

- Classify the change into its contract and make the red step there.
- Run it and see it fail for the intended reason. Then write the least code that passes, and
  refactor while green.
- A bug fix starts red too, on an input the contract should have held.
- When a green test goes red, find the cause first. Never change the test to make it pass.

### Changelog

Every change a caller could notice gets an entry under `## [Unreleased]` in its project's
`CHANGELOG.md`, in the same piece of work. Put it under Added, Changed, Deprecated, Removed
or Fixed, and mark a breaking one **Breaking:**. Write plain sentences that name the effect a
caller sees. Tests, comments and refactors with no visible effect are the only exemption.
`publish.yml` refuses a release with no matching section.

### Quality gate

Before any work is called done, run the gate and fix what it shows:

- `cargo fmt`, both `cargo clippy` runs and the wrapper build;
- `ruff check .` and `mypy` in each project;
- both suites, 1 at a time, on a build with `test-seams`;
- a changelog entry for every change a caller could notice.

Then review the work, hardest questions first:

- State the assumption the work rests on in 1 sentence, and show the probe or test that
  proves it.
- Name the simplest alternative. Could primitives that already exist meet the goal?
- Is it the smallest thing that works? No speculative field, no abstraction below 3
  callsites, no unexplained `#[allow]`, `# noqa` or `# type: ignore`, no workaround.
- Do the pool, the threading model and the parity of sync and async still hold?

## Design decisions

`DECISIONS.md` holds the measurements behind these.

- **CDP through chromiumoxide** drives a real Chrome, so pages render as they do for a user.
- **`scraper` answers `.dom` in Rust**, so Python pays no parse per page.
- **`onyxweb_wrapper` stands in for the Chrome binary**, because chromiumoxide gives no hook
  before it spawns. Through the wrapper, Chrome dies with an onyxweb process that is killed.

- **Full Chrome launches with its back/forward cache off.** With it on, every page a tab left
  stays alive in a renderer of its own. C3 pins the switch.
- **Launch switches go through `client::Switches`.** chromiumoxide adds the leading `--`
  itself, and Chrome keeps the last of a repeated switch. `Switches` strips dashes, holds
  each name once and merges feature lists.
- **A client freed without `close` is closed the same way.** `Drop for ClientState` runs
  `stop_chrome`, then removes the temporary profile. Chrome is asked to exit, never killed
  first: a killed Chrome's helpers write into the removed profile.
- **A pooled tab keeps its browser context for its whole life.** That is what lets a site's
  clearance be reused. Recycling the context per fetch was measured and rejected.

## Dependencies

Versions are in `Cargo.toml` and each `pyproject.toml`; the pinned Chrome is in `download.py`.
The mmh3 digest equals Python's `mmh3.hash()`.

## Runbook

- **Every session:** read this file, then every file the change touches, in full. That is the
  source of each module involved and the test file of each contract involved. Read
  `python/onyxweb/tests/AGENTS.md` before any test.
- **Bump the pinned Chrome:** edit `CHROME_VERSION` in `download.py`, then run
  `onyxweb --install`. Each engine's directory records the version that installed it, so an
  older build is replaced without `--force`.

- **Branches:** `edge` is bleeding edge and `master` is stable. Every change is a work
  branch and a pull request into `edge`.
- `master` moves only by a pull request from `edge`, titled `merge: <what> from edge` and
  merged with a merge commit. A squash there makes the next pull request from `edge` conflict.
- Never merge into either branch locally, and never commit to either directly.

- **Release the library:** on a work branch, rename `## [Unreleased]` to `## [X.Y.Z] - date`
  and add its compare link. Bump `version` in `Cargo.toml` and
  `python/onyxweb/pyproject.toml`, and refresh `Cargo.lock` and `uv.lock`.
- Take it to `edge` and then to `master` by pull request. Run `publish.yml` against `master`,
  never against `edge`. The run tags `vX.Y.Z` and creates the GitHub release itself.

- **Release the server:** it is a separate PyPI project with its own workflow,
  `publish-server.yml`, and its own tags, `server-vX.Y.Z`.
- On a work branch, rename `## [Unreleased]` in `python/server/CHANGELOG.md` and bump
  `version` in `python/server/pyproject.toml`. Raise its `onyxweb>=` floor only to a library
  version PyPI already shows.
- Take it to `master` by pull request, then run `publish-server.yml` against `master`.

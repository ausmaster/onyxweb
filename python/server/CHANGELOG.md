# Changelog

All notable changes to onyxweb-server. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.2.1] - 2026-12-29

### Security
- A refused URL's message names the URL without its `user:pass@`. Before, a refusal repeated
  the password to the caller, in the HTTP body and the MCP tool's text. The log already left
  it out.

### Changed
- The `onyxweb` floor is 0.3.4. A page with content no longer comes back with an unresolved
  `anti_bot` verdict, and Anubis and ALTCHA checks no longer come back without 1.

### Fixed
- A refusal of an IPv4-mapped IPv6 address names it dotted, as `::ffff:127.0.0.1`, on every
  Python. Python 3.11 and 3.12 wrote it in hex, as `::ffff:7f00:1`. The egress proxy compares
  and records such a host in the same dotted form.
- The library's `action_failed` kind maps to HTTP 400, beside `post_load_script`. Without a row
  it fell through to 500, the server's own fault.

## [0.2.0] - 2026-12-13

### Changed
- The `onyxweb` floor is 0.3.3, which carries the fixes below that name it.
- The egress proxy has 64 places for each tab of `ONYXWEB_SERVER_CONCURRENCY`, and never fewer
  than 256 places. That is 256 places from 1 tab to 4 tabs, as 0.1.3 had at any count, and 640
  places at 10 tabs. A full-engine tab held up to 64 connections at once (measured on Chrome
  148), so a server with more than 4 tabs filled them.
- **Breaking:** At start the server raises its soft open-file limit (`RLIMIT_NOFILE`) to what
  its places need, when the limit is lower. It needs 2 open files for each place, 32 open
  files for each tab and 256 open files more. That is 800 open files at 1 tab, 896 open files
  at 4 tabs and 1856 open files at 10 tabs. Under a hard limit below that, `onyxweb-server`
  exits 1 and names the limit. When the system refuses the raise, it exits 1, names the
  system's cap as the limit to raise, and prints the error the raise returned.

  Either way, it names `ONYXWEB_SERVER_CONCURRENCY` as a way out only from 2 tabs up. It does so
  only when 1 tab (800 open files) fits under the hard limit. A `ServerCore` raises `OpenFileLimit`
  (an `OSError`) in both cases. On Windows, which has no such limit, nothing is checked.
- **Breaking:** Over HTTP, a refused URL is a 400 of kind `refused_url`, and a refused option a
  400 of kind `refused_option`. 0.1.3 named both `invalid_request`, so the cause was lost; MCP
  and a batch's `stats` already used these names.
- **Breaking:** A redirect over https to a private address fails as `cdp` (a 502), where 0.1.3
  named it `refused_url` (a 400). The browser reports a failed tunnel there, and not which host
  it was for. The address is not reached either way. A private start URL, and a plain-http
  redirect to a private address, are `refused_url` as before.

### Fixed
- With the onyxweb library that fixes it, an MCP `fetch` its client cancels no longer hands
  its `headers` to that tab's next call.
- With the onyxweb library that fixes it, a `screenshot` with a `viewport` no longer sizes
  that tab's later calls.
- With the onyxweb library that fixes it, a page that asks to stay when it is left no longer
  fails that tab's next call.
- With the onyxweb library that fixes it, the full engine fetches a site that has no https,
  where it answered 502 `cdp`.
- With the onyxweb library that fixes it, a call that times out answers within its
  `timeout_ms`. One with `headers` took up to 650 ms longer.
- With the onyxweb library that fixes it, a call after a page slow to leave its tab no longer
  fails as `timeout` after 500 ms.
- A fetch is named `refused_url` only on the proxy's own record of refusing that fetch's
  address. In 0.1.3 a fetch whose https host was down was named `refused_url` when the proxy
  refused another address meanwhile. Another page's blocked request was enough.
- A full egress proxy no longer leaves a connection waiting without limit, which a busy server
  showed as `navigation_timeout` on fast pages. A connection that finds no place free closes
  the tunnel silent longest, and the freed place goes to the connection that has waited longest.
- The proxy keeps each tunnel until it has been silent for `ONYXWEB_SERVER_MAX_TIMEOUT_MS` (60 s
  by default), and never for less than 30 s. That covers a fetch's wait for its page. It does
  not cover the settle that follows (`wait_ms`, up to 30 s). A tunnel silent through all of
  that can be closed on a full proxy.
- The wait for a place is bounded at 10 s. The proxy then answers `503` marked
  `X-Onyxweb-Egress: full`, and logs `egress full: turned away host:port`. A page's own request
  that is turned away fails alone, and the page loads without it.
- A page whose origin sends `X-Onyxweb-Egress: refused` is no longer reported as `refused_url`.
  The server asks the proxy whether it gave that verdict for that host. A page that only carries
  the header comes back as the page.
- `EgressProxy.aclose()` ends every connection the proxy is serving and closes each of their
  sockets, also behind a peer that is not reading. From Python 3.12 such a peer kept `aclose()`
  from returning. A connection accepted as `aclose()` is called is closed unserved. A connection
  asyncio accepted and never hands over stays open until it is garbage collected.
- An https URL that writes an IP address another way is named for the proxy's verdict too. The
  proxy writes the address as the browser sends it, on both sides. That covers an IPv6 address
  in full (`[2606:4700:4700:0:0:0:0:1111]`), and an IPv4 address in short, octal, hex or
  1-number form (`1.1`, `1.1.1.01`, `0x1.0x1.0x1.0x1`, `16843009`).
- The proxy's 503 text and the `egress_full` message each say the cause and the way out in 1
  sentence.

### Added
- `RaiseRefused`, a subclass of `OpenFileLimit`: what a `ServerCore` raises when the system
  refuses to raise its open-file limit. Its `__cause__` is the error the raise returned.
- `egress_full`: what a fetch fails as when a full proxy turned its own connection away. It is a
  503 over HTTP, the failure in the URL's place in a batch, and a tool error over MCP. The
  README lists the fetches a full proxy stops without that name.
- `/health` shows what the proxy's places are doing: `egress_places`, `egress_held`,
  `egress_waiting`, `egress_evictions` and `egress_turned_away`.
- `EgressProxy(places=, evict_floor_s=, place_wait_s=)` set its 3 numbers, which are attributes
  of the same names. `held`, `waiting`, `evictions` and `turned_away` read its state. A
  `ServerCore` raises its proxy's `evict_floor_s` to its longest navigation budget.
- `EgressProxy.verdicts(urls)` opens a set of the verdicts the proxy gives while a fetch of
  `urls` runs. `Verdicts.gave(verdict, url)` asks it whether the proxy refused (`refused`) or
  turned away (`full`) a connection for that URL's host and port. A set keeps every verdict for
  its own URLs, and the last 1024 the proxy gave for other targets. So no page can push out
  another fetch's verdict for its own URL. A page can push out a verdict for a redirect's
  target, by having the proxy refuse more than 1024 targets while that fetch runs.
- The proxy keeps each verdict once for all open sets, so a verdict costs 1 write however many
  fetches are in flight. `EgressProxy.watching` counts the sets open now. A closed set answers
  no, and a set dropped unclosed is let go as it is collected.

## [0.1.3] - 2026-11-24

### Changed
- A session keeps its tab through a fetch that fails, so a run of requests is not moved onto a
  fresh tab — with none of what its pages stored — by one bad page. The tab is reset to a blank
  page and its browser context is untouched; a session is still dropped when its browser is gone.
- `onyxweb-server` configures its own `onyxweb_server` logger, with the same timestamped line on
  stderr as before. onyxweb now configures only its own logger, so an application does this for
  itself; nothing here touches the root logger.

### Added
- Sessions: `session` on `POST /fetch` and `POST /batch` names an id of the caller's own, and
  every request naming it runs on one tab, so a page and the pages that follow from it share what
  the first left behind — a cookie, a `localStorage` entry. That is what a link whose next step
  depends on the page above it needs: search engines hand out redirect tokens that resolve only in
  the tab that rendered the results, which is why following them from a pool of tabs failed. A
  session leases one tab for as long as it lives, so it costs one of
  `ONYXWEB_SERVER_CONCURRENCY`; the tabs it does not hold serve sessionless requests as before.
  `POST /batch` with a session runs its URLs in turn on that one tab, not across the pool.
- `POST /session/close` with `{"session": <id>}` gives the tab back: `{"closed": true}`, or
  `{"closed": false}` when no such session was open, which is not an error. A run of searches can
  hold one session per search and close each as it ends.
- `ONYXWEB_SERVER_MAX_SESSIONS` (default 16) and `ONYXWEB_SERVER_SESSION_TTL_MS` (default 120000,
  counted from the session's last use) bound the tabs sessions may hold. The server closes a
  session that idles past the TTL by itself, no later than a quarter of the TTL (5 s at most) after
  it runs out, so a caller that goes away without closing cannot keep a tab.
- A session ends with the browser its tab lived in. Its next call is answered once with
  `chrome_exited` (503) and is not retried on a fresh tab, which would hold none of what the
  session's pages stored and could answer a page that looks right and is not; the id then opens a
  new session. In a `/batch`, each URL left is answered with that failure under its own URL. Such
  a session holds no tab, so it stops counting against the cap and in `/health` at once.
- `refused_session`: 503 when the cap is reached, because the server's state is the reason; the
  message names the way out. An id that is empty or over 200 characters is `RefusedOption`, 400,
  because that is the caller's error rather than a full server.
- `stats()` reports `sessions` and `max_sessions`, so `/health` shows them.

### Changed
- `ServerCore.fetch` and `ServerCore.batch` take `session: str | None = None`. Absent, nothing
  changes for a caller that does not use it.
- Sessions are the HTTP front-end's: the MCP tools take no session, since nothing that calls them
  needs two visits to share a tab.
- The release depends on `onyxweb>=0.3.2`, the first library with `session()`. The metadata keeps
  `onyxweb>=0.3.1` until that release exists, so a development build installs beside a 0.3.2.dev
  wheel, which PEP 440 orders below 0.3.2.

## [0.1.2] - 2026-11-23

### Added
- `select` on `POST /fetch` and `POST /batch`: a list of view names answers with just those views
  of the page instead of its snapshot, as `{"onyxweb_page": 1, ...}` (a batch line as
  `{"url", "page"}`). The names are the page's own views — `title`, `published` (the date the page
  states, and the claim it came from), `main_text` (the content block, without navigation,
  headers, footers or forms), `text`, `html`, `elapsed_s`, `errors`, `console_messages`,
  `metadata`, `headers`, and each bucket's records — encoded as the snapshot encodes them.
  `final_url`, `status_code` and `anti_bot` come with every selection, so a challenge page always
  arrives with its verdict. Only the views named are computed, the keys come in one fixed order so
  the same names over the same HTML give the same bytes, and `ONYXWEB_SERVER_MAX_PAGE_BYTES`
  measures the selection rather than the page. A name that is no view is refused with the list of
  those that are, and a view the library gains is one row in `core.VIEWS`.

### Changed
- `CoreConfig.from_env` takes its optional mapping as `env` instead of `environ`; a caller passing it by keyword must rename the argument.
- The package metadata lists Python 3.14 and 3.15 as supported, which needs an onyxweb release that ships 3.15 wheels: 0.3.0 does not, 0.3.1 does. The dependency is `onyxweb>=0.3.1` for that reason, so a 0.3.1 wheel must be on PyPI before this package is installed.
- A failure the origin or the network caused now answers 502 with its own kind — `http_status` (plus the origin's code as `error.status`), `dns_failure`, `connection_refused`, `tls_failure` or `redirect_loop` — instead of one `cdp` bucket, so a caller can tell a refusing host from a broken browser; a batch carries the same on its line.

### Fixed
- Behind the egress guard, a page's WebRTC can no longer reach a private address. The guard is a proxy, and a proxy carries only TCP, so the STUN datagrams a page sends went around it to any host it named, on both engines. The browser is now told to send no UDP it cannot proxy.

## [0.1.1] - 2026-09-23

### Fixed
- The MCP server's instructions fit in the 2048 characters Claude Code shows of them, with the warning that page content is untrusted data first. The 0.1.0 text was 2349 characters, so the client cut that warning off.

### Changed
- The MCP instructions are 959 characters, down from 2349, and carry only what decides between tools; an agent reads them before any tool description loads. Option details live in the description of the tool that takes them, how the page text is derived moved to `page_text`, how `query` ranks moved to `query`, and tool descriptions no longer carry docstring indentation (591 characters over the nine tools). `fetch`'s "Next" line routes by need: `query` for questions, `page_text` for the page in order.
- Measured in headless sessions on 19 tasks: Sonnet 5 picks the right tool in 60 of 63 runs and falls back from a blocked WebFetch in the other 3, where the 1333-character draft launched a browser for 3 plain pages; Opus 5 picks it in 19 of 19; every answer is correct. The instructions also tell an agent given a URL to read the page rather than answer from memory, which Sonnet 5 did in 6 of 9 runs without that line.

## [0.1.0] - 2026-09-22

### Changed
- A JSON body sent to an HTTP route without `Content-Type: application/json` is a 422 that names the fix, where `POST /fetch` read it anyway.
- The default engine is `full`, a real Chrome, and the server's own clients wait out bot-check pages unless a call passes `bypass_anti_bot: false`. On 22 popular sites the full engine passed 18 and the shell 10. `engine="shell"` is lighter and faster; `onyxweb --install` fetches both.

### Added
- The MCP server offers `screenshot` and `batch`, and `fetch` takes every option the core allows: `timeout_ms`, `wait_until`, `headers`, `block_urls`, `bypass_anti_bot`, and `screenshot` for an image from the same visit.
- An MCP image over 5 MB is refused by `screenshot` and left out of `fetch` with a note, since an image cannot be cut. `batch` fetches up to 50 URLs, holds each page and lists an id per URL, with a failure in its place.
- The core owns every policy, so MCP and HTTP refuse the same things: `FetchOptions` and `ShotOptions` allow only `engine`, `wait_ms`, `timeout_ms`, `wait_until`, headers, `block_urls`, `bypass_anti_bot` and the image options, each within a ceiling; `ServerCore.screenshot`, `fetch_all` and `batch` join `fetch`; every refusal is a `Refused`, whose subclasses `RefusedUrl`, `RefusedOption` and `TooLarge` carry the `code` a front-end maps (`refused_url`, `refused_option`, `too_large`), so a caller can catch one cause or all of them.
- `ONYXWEB_SERVER_*` limits: pages and bytes held, the largest page or image, batch size, wait and timeout ceilings, tabs per engine, and a queue timeout (10 s), so a saturated server answers `queue_timeout` instead of waiting forever.
- An egress proxy on 127.0.0.1 that the browser is pointed at. It refuses any private, loopback or link-local address at connect time, so a redirect, a DNS rebinding host or a page's own script cannot reach one. `ONYXWEB_SERVER_EGRESS=0` turns it off.
- A Chrome that dies mid-call is replaced and the call retried once. `ServerCore.stats()` and `GET /health` report requests, failures by kind, retries, restarts, pages held and egress refusals, and each call logs one line to the `onyxweb_server` logger without its query string.
- `POST /fetch` answers 413 with kind `too_large` for a page over the size limit.
- `POST /screenshot`, `POST /fetch_all` and `POST /batch`. `/screenshot` returns the image itself; `/fetch_all` returns the page and its image as base64 in one JSON object; `/batch` returns one NDJSON line per URL in the order given, with a URL that failed as an `error` line in its place. `/fetch` takes `timeout_ms`, `wait_until`, `headers`, `block_urls` and `bypass_anti_bot`.
- `ONYXWEB_SERVER_TOKEN` requires `Authorization: Bearer <token>` on every HTTP route but `/health`. `onyxweb-server http` exits 1 for a non-loopback `--host` unless it is set.
- `onyxweb-server http`, an HTTP front-end: `POST /fetch` returns the page as a snapshot (zstd when the caller accepts it), `GET /health` reports each engine's Chrome. It holds nothing between requests, refuses `scripts`, `post_load_scripts` and `actions` by name, and binds loopback by default. Install it with `pip install "onyxweb-server[http]"`.
- `onyxweb-server mcp`, an MCP server that lets an agent fetch a page, ask several questions of it in one `query` call, then find and read the details. Install it with `pip install "onyxweb-server[mcp]"`.
  Pages stay in memory for the session, and every tool caps its output. It runs no caller-supplied scripts and never fetches a private, loopback or link-local address. Everything a page wrote, its title and URL included, appears below the untrusted label.
- `onyxweb_server.core.ServerCore`, the part every front-end shares: a guarded, stateless `fetch`, held pages, and a browser client per engine that is rebuilt after its Chrome dies. `ONYXWEB_SERVER_MAX_PAGES` (default 50) sets how many pages it holds.

[Unreleased]: https://github.com/ausmaster/onyxweb/compare/server-v0.2.1...HEAD
[0.2.1]: https://github.com/ausmaster/onyxweb/compare/server-v0.2.0...server-v0.2.1
[0.2.0]: https://github.com/ausmaster/onyxweb/compare/server-v0.1.3...server-v0.2.0
[0.1.3]: https://github.com/ausmaster/onyxweb/compare/server-v0.1.2...server-v0.1.3
[0.1.2]: https://github.com/ausmaster/onyxweb/compare/server-v0.1.1...server-v0.1.2
[0.1.1]: https://github.com/ausmaster/onyxweb/compare/server-v0.1.0...server-v0.1.1
[0.1.0]: https://github.com/ausmaster/onyxweb/releases/tag/server-v0.1.0

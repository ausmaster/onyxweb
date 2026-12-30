# onyxweb-server

Serves [onyxweb](https://github.com/ausmaster/onyxweb)'s browser to agents over MCP and to programs over HTTP.

Requires Python 3.11+ and the browsers from `onyxweb --install`, which fetches both the headless shell and full Chrome. The default engine is the full Chrome; `engine="shell"` is lighter and faster, and many sites block it. Running in Docker, or as BBOT does, needs `sandbox=False`: see "Docker and BBOT" in the [onyxweb README](../../README.md).

## HTTP

```bash
uv tool install "onyxweb-server[http]"       # or: pip install "onyxweb-server[http]"
onyxweb-server http --port 8000              # binds 127.0.0.1
```

| Route | Returns |
|---|---|
| `POST /fetch` | the whole page as `RenderResult.snapshot()` JSON; `RenderResult.load` rebuilds it. With `select`, only the views named: `{"onyxweb_page", "final_url", "status_code", "anti_bot", ...}`. With `session`, the fetch runs on that session's tab |
| `POST /screenshot` | the image itself, as `image/png`, `image/jpeg` or `image/webp` |
| `POST /fetch_all` | `{"snapshot": {...}, "image": "<base64>", "format": "png"}`: the page and its image from one visit |
| `POST /batch` | NDJSON in the order given, one line per URL: `{"url", "snapshot"}`, `{"url", "page"}` with `select`, or `{"url", "error"}` for a URL that failed. With `session`, its URLs run in turn on that one tab |
| `POST /session/close` | `{"session": "<id>"}` → `{"closed": true}`, or `{"closed": false}` when no such session was open. Gives the tab back; see [Sessions](#sessions) |
| `GET /health` | `{"status": "ok", "engines": {"full": true}, "stats": {...}}`: each engine built so far and whether its Chrome is alive. `stats` counts requests, failures by kind, retries, restarts, pages held and egress refusals, and shows the egress proxy's places (`egress_*`) |

Every body is a JSON object sent with `Content-Type: application/json`. A route accepts the fields below and refuses any other by name:

| Route | Fields |
|---|---|
| `/fetch` | `url`, `engine`, `wait_ms`, `timeout_ms`, `wait_until`, `headers`, `block_urls`, `bypass_anti_bot`, `select` |
| `/screenshot` | `url`, `engine`, `wait_ms`, `timeout_ms`, `wait_until`, `headers`, `full_page`, `format`, `quality`, `viewport` |
| `/fetch_all` | the `/fetch` fields but `select`, plus `full_page`, `format` and `quality` |
| `/batch` | `urls` in place of `url`, and the other `/fetch` fields, applied to every URL |

`select` asks for views of the page instead of the page: a list of names, answered with 1 key per name. Each name is 1 of the page's own views. They come back in this order, after `final_url`, `status_code` and `anti_bot`:
- `title`;
- `published`, the date the page states it was published, as `{"date", "source"}` with the claim it came from;
- `main_text`, the content block with navigation, headers, footers and forms left out;
- `text`, everything the page displays;
- `html`, `elapsed_s`, `errors`, `console_messages`, `metadata` and `headers`;
- the buckets `scripts`, `styles`, `iframes`, `comments`, `forms`, `meta`, `json_ld`, `links` and `images`, each a list of its records.

Each is encoded as the snapshot encodes it. `final_url`, `status_code` and `anti_bot` come with every selection, so a challenge page is never read as content without its `anti_bot` flag. `"select": []` answers with those 3 alone. Only the views named are computed. The keys come in that fixed order however they were named, so the same names over the same HTML give the same bytes.

`ONYXWEB_SERVER_MAX_PAGE_BYTES` measures the selection rather than the page, so a page too large to send whole can still answer with its text. A name that is no view is refused with the list of those that are. A selection is not a snapshot, and `RenderResult.load` does not read one. A view the library gains is 1 row in `onyxweb_server.core.VIEWS`.

Send `Accept-Encoding: zstd` to get JSON compressed (about 9x on a 7 MB page). A batch is compressed as it is written, and an image never is. `scripts`, `post_load_scripts` and `actions` are refused with a 400, because the server never runs caller-supplied JavaScript, and so is a private, loopback or link-local address. The server holds nothing between requests.

A failure is `{"error": {"kind": ..., "message": ..., "url": ...}}` with a status from the kind:

| Status | Kinds |
|---|---|
| 400 | `invalid_url`, `invalid_config`, `post_load_script`, `action_failed`, `refused_url` (a URL the server refuses to fetch), `refused_option` (an option out of bounds), `refused_field` |
| 401 | `unauthorized` |
| 413 | `too_large` |
| 422 | `invalid_request` (a body that is not a JSON object, or a missing or unknown field) |
| 502 | `http_status` (the origin's own code in `error.status`), `dns_failure`, `connection_refused`, `tls_failure`, `redirect_loop`, `cdp`, `io` |
| 503 | `chrome_exited`, `queue_timeout`, `launch_failed`, `chrome_not_found`, `egress_full` (the egress proxy had no place for the fetch; see [Limits and egress](#limits-and-egress)) |
| 504 | `navigation_timeout`, `timeout` |
| 500 | `internal`, and any kind not listed |

One bad URL never fails a batch. Its line carries the same `error` object, with the same `kind`, and the status stays 200. A batch that is itself refused, with 0 URLs or more than `MAX_BATCH`, is a 400.

Set `ONYXWEB_SERVER_TOKEN` to require `Authorization: Bearer <token>` on every route but `/health`. Without a token, `onyxweb-server http` listens on loopback only and exits 1 for any other `--host`. The server has no other authentication, so put a reverse proxy in front before exposing it.

## Limits and egress

Both front-ends share one core, so they refuse the same things. `ONYXWEB_SERVER_*` variables set the limits:

| Variable | Default | Sets |
|---|---:|---|
| `MAX_PAGES` | 50 | pages held per session |
| `MAX_STORE_BYTES` | 268435456 | bytes of html held; the least recently used page goes first |
| `MAX_PAGE_BYTES` | 20971520 | largest page, image or selection one call may return |
| `MAX_BATCH` | 50 | URLs in one batch |
| `MAX_WAIT_MS` | 30000 | longest settle after the page loads |
| `MAX_TIMEOUT_MS` | 60000 | longest navigation budget, and how long the egress proxy keeps a silent tunnel (30 s at least) |
| `QUEUE_MS` | 10000 | longest a request waits for a free tab, then `queue_timeout` |
| `CONCURRENCY` | 4 | tabs per engine; the egress proxy gets 64 places for each, and 256 at least |
| `MAX_SESSIONS` | 16 | sessions held at once; each one leases a tab |
| `SESSION_TTL_MS` | 120000 | longest a session may idle before its tab goes back |
| `EGRESS` | 1 | `0` turns the egress proxy off |

A caller may set only `engine`, `wait_ms`, `timeout_ms`, `wait_until`, extra headers, `block_urls` and `bypass_anti_bot`, each within a ceiling, and choose what comes back with `select`. A Chrome that dies mid-call is replaced and the call retried once.

The browser reaches the network through a proxy the server runs on 127.0.0.1. It resolves every host itself, refuses the request unless every answer is a public address, and connects to the address it checked. So a redirect, a rebinding host, or a page's own script cannot reach a private, loopback or link-local address. The proxy adds no authentication of its own: it listens on loopback only, and it can reach only public addresses.

A proxy carries only TCP, so the browser is also told to send no UDP it cannot proxy. A page's WebRTC cannot go around the proxy either.

A full Chrome opens one connection to `www.google.com` per tab when it starts. The proxy allows it, since the address is public.

A fetch the proxy refuses fails as `refused_url`, like a private URL: a 400 over HTTP, a tool error over MCP. The server gives that name only on the proxy's own record of refusing the fetch's address. That address is the host and port of its URL, or where a plain-http redirect led. A redirect over https to a private address fails as `cdp`, a 502. The browser reports a failed tunnel there, and not which host it was for. The address is not reached either way.

A screenshot of a refused plain-HTTP page shows the proxy's refusal text, because an image carries no status.

The proxy sends its verdict on a request it stops in an `X-Onyxweb-Egress` header. An origin can send that header on a page of its own, so the server never goes by the header alone. It asks the proxy whether it gave that verdict for that host. A page that only carries the header comes back as the page it is.

Each fetch reads the proxy's 1 record of its verdicts, from its start to its result. The record keeps every verdict for the fetch's own URLs. It keeps the last 1024 verdicts for other targets: a redirect's target, or another page's request. So no page can push out the verdict for another fetch's own URL. A page that has the proxy refuse more than 1024 targets can push out a redirect's verdict: the table below lists that fetch. The proxy keeps each verdict once for all fetches in flight, so a fetch waiting in a queue costs it no work per verdict.

The proxy has 64 places for each tab of `CONCURRENCY`, and never fewer than 256 places. That is 256 places from 1 tab to 4 tabs, and 640 places at 10 tabs.

A place serves 1 connection, and can hold 2 sockets. A connection that waits for a place holds 1 socket. The count of waiting connections has no cap, and the server leaves room for 32 of them for each tab. So it needs 2 open files for each place, 32 open files for each tab and 256 open files more. That is 800 open files at 1 tab, 896 open files at 4 tabs and 1856 open files at 10 tabs.

At start the server raises its soft open-file limit (`RLIMIT_NOFILE`) to that, when the limit is lower. Under a hard limit below that it does not start: it exits 1 and names the limit.

When the system refuses the raise, it exits 1 too. It then names the system's cap as the limit to raise, and prints the error the raise returned.

Either way, it offers to lower `ONYXWEB_SERVER_CONCURRENCY` only from 2 tabs up. It does so only when 1 tab, which needs 800 open files, fits under the hard limit. Windows has no such limit, so nothing is checked there.

A browser keeps the connections of pages it has left, so on a busy server the places fill with tunnels that carry nothing. The proxy then does this:

- **Eviction.** A connection that finds no place free closes the tunnel that has been silent longest. The freed place goes to the connection that has waited longest.
- **Floor.** The proxy keeps every tunnel until it has been silent for `MAX_TIMEOUT_MS`: 60 s by default, and never less than 30 s. A tunnel waiting on a slow answer looks idle, and the floor protects it. A lower `MAX_TIMEOUT_MS` frees places sooner, and a higher one protects slower pages.
- **Bounded wait.** A connection waits up to 10 s for a place. The proxy then turns it away. When that connection was the fetch's own, the fetch fails as `egress_full`: a 503 over HTTP, a tool error over MCP. A connection is the fetch's own when it goes to the host and port of its URL, or to where a plain-http redirect led. Case, a trailing dot, how an IP address is written, and most international names do not matter.
- **Counters.** `/health` shows `egress_places`, the places held (`egress_held`), connections waiting (`egress_waiting`), tunnels closed to make room (`egress_evictions`) and connections turned away (`egress_turned_away`).

A full proxy stops these fetches without naming them `egress_full`. The counters and the log still show each:

| Fetch | Fails as | Why |
|---|---|---|
| `timeout_ms` under 10 s | `navigation_timeout` | Its own time runs out while its connection still waits. |
| An https redirect to a host or port that is turned away | `cdp`, a 502 | The browser reports a failed tunnel, and not which host it was for. |
| An https host whose name the browser spells differently (a name with `ß`) | `cdp`, a 502 | The comparison follows older rules for international names. |
| A redirect whose verdict more than 1024 later verdicts pushed out | `cdp` over https; over http, the proxy's own 503 page, as the page | A fetch keeps the last 1024 verdicts for targets other than its own URLs. |

Know these limits too:

- **Subresources.** A page's own request can be turned away. The page then loads without that image, script or data, and the fetch succeeds. Only `egress_turned_away` and the log (`egress full: turned away host:port`) show it.
- **Page pressure.** A page that keeps opening connections makes other fetches' connections wait, and has their idle tunnels closed. It cannot get around the address check: every connection passes it. The number of waiting connections has no cap, though each waits 10 s at most. A name lookup that hangs holds its place until the resolver gives up.
- **Sizing.** A full-engine tab held up to 64 connections at once, and a shell tab 32 (measured on Chrome 148). So the places cover every tab of 1 engine. Each engine has its own tabs: with both engines busy at once, the tabs can hold up to 96 connections for each 64 places. Watch for `egress_waiting` above 0 and a rising `egress_turned_away`. Then fetch fewer pages at once, or lower `MAX_TIMEOUT_MS`.

## Sessions

A request that names a `session` runs on a tab held for that id, so the pages it fetches share what the first of them left in that tab — a cookie, a `localStorage` entry, the tab's own state. A link whose next step depends on the page above it needs exactly that: a search engine's redirect token resolves only in the tab that rendered the results, and from any other tab it stays a token page.

```jsonc
POST /fetch          {"url": "<results page>",   "select": ["html"], "session": "<uuid4().hex>"}
POST /fetch          {"url": "<redirect token>", "wait_ms": 2000,    "session": "<the same id>"}
POST /session/close  {"session": "<the same id>"}
```

```bash
curl -s localhost:8766/fetch -H 'content-type: application/json' \
  -d '{"url":"<redirect token>","wait_ms":2000,"session":"a4f2"}'
curl -s localhost:8766/session/close -H 'content-type: application/json' \
  -d '{"session":"a4f2"}'
```

A session leases one of the engine's `CONCURRENCY` tabs for as long as it lives, so four open sessions leave that engine's remaining tabs for sessionless work, and a request that finds none queues as usual. `MAX_SESSIONS` bounds how many ids may hold a tab at once; past it the answer is `refused_session`, a 503 whose message names the way out. A session idle longer than `SESSION_TTL_MS` is closed by the server itself, no later than a quarter of the TTL (5 s at most) after it runs out, whether or not another request arrives. Closing is explicit and idempotent: `{"closed": false}` means there was nothing to close, not that anything failed.

A session adds no state to a tab; it chooses the tab. Every tab keeps its own browser context for as long as it lives, isolated from the other tabs', so a site's cookies and storage outlast the request that set them, and a later request that happens to land on that tab meets them. Which tab a request lands on is the pool's choice; a session is how a caller makes it the same one. When a session closes, its tab goes back as any request returns it.

A session ends with the browser its tab lived in. If that browser exits, the session's next call is answered once with `chrome_exited` and is not retried on a fresh tab, which would hold none of what the session's pages stored; the id then opens a new session.

Within a session, fetches take turns on its tab, so `/batch` with a session runs its URLs one after another rather than across the pool. A request that names no session is untouched by all of this: it takes a tab, uses it, and gives it back, as before.

## MCP

`onyxweb-server mcp` lets an agent such as Claude Code fetch a page once, then look, find and read it in pieces, so a large page never floods its context. Pages stay in memory for the session.

```bash
uv tool install "onyxweb-server[mcp]"   # or: pip install "onyxweb-server[mcp]"
claude mcp add onyxweb -- onyxweb-server mcp    # register it, then restart the session
```

| Tool | Returns |
|---|---|
| `fetch` | an id, the final URL, status, title and an overview of the page; with `screenshot=true`, also an image of it from the same visit |
| `batch` | many URLs at once: an id per page in the order given, and a `FAILED` line for each URL that failed |
| `screenshot` | an image of the page, taking `full_page`, `format`, `quality` and `viewport` |
| `pages` | every page fetched this session, newest first |
| `overview` | the count and size of every bucket |
| `query` | several questions at once: each gets the best-matching passages of the page text; omit `id` to search all pages |
| `find` | where an exact string or a regex matches, in the page text and every bucket; omit `id` to search all pages |
| `read` | one record's whole content, in pieces of at most 6,000 characters |
| `page_text` | what the page displays, in pieces of at most 6,000 characters |

Fetch a page, then ask everything you need in one `query` call. Ranking counts word overlap, so it finds passages that use your words and misses ones that only mean the same thing, and it puts navigation, link lists and bare headings below prose ([Boilerpipe](https://dl.acm.org/doi/10.1145/1718487.1718542)'s link-density and word-count features). Use `find` for an exact string, a regex or a bucket. Every tool caps its output and names the `offset` to continue from. Each marks page text as untrusted, and puts that label above the page's title and URL, which the page chose. A page that comes back nearly empty gets a note suggesting `engine="full"` or a longer `wait_ms`.

`fetch` and `batch` take `engine`, `wait_ms`, `timeout_ms`, `wait_until`, `headers`, `block_urls` and `bypass_anti_bot`. `screenshot` takes the same except the last 2. The server checks each against its `ONYXWEB_SERVER_*` limits, and a value outside one fails with the limit named. Headers show in the conversation, so an agent sends only what the user gave it. An image cannot be cut, so `screenshot` refuses one over 5 MB and `fetch` leaves it out with a note. Ask for `jpeg` or a smaller `viewport`.

Two things are refused outright, with no setting to turn them on. The tools accept no `scripts`, `post_load_scripts` or `actions`. `fetch`, `batch` and `screenshot` refuse any URL whose host resolves to a private, loopback, link-local or otherwise non-public address, and the egress proxy above stops a redirect or a page's own request from reaching one. It speaks stdio only. `ONYXWEB_SERVER_MAX_PAGES` (default 50) sets how many pages it keeps.

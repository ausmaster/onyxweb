# Decisions

Dated decisions and the measurements behind them. `AGENTS.md` states each rule as it stands;
this file records why, with the numbers of the day. An entry is added when a decision is
made. An older entry is not rewritten: a later entry replaces it and says so.

A number here was true on its date, on that machine and that Chrome build. Measure again
before a decision rests on it.

## Engine

### CDP through chromiumoxide (date not recorded)

Chosen over Servo, CEF and an in-process V8 with a hand-written DOM. It won on throughput, on
page compatibility, on distribution size and on the amount of Rust. A wheel with Chrome was
about 200 MB against 1.5 GB for CEF. The CDP core was about 500 lines against about 10,000
for the V8 route. `BENCHMARKS.md` has the full comparison. The earlier V8 engine is in the
`blazeweb` repository.

### Chrome is fetched after install (date not recorded)

The wheel stays small. `onyxweb --install` stages both pinned builds.

### Full Chrome's back/forward cache is off (2026-09-20)

Real memory grew about 14 MB per fetch on the full engine. Every page a tab left stayed alive
in the cache, in a renderer process of its own. 1 tab reached 11 to 15 renderers and 2.0 GB
after 60 fetches. Memory here is PSS, not RSS, which counts shared pages about 2.4 times.

`build_full_launch` passes `disable-features=BackForwardCache`. 4 tabs after 40 fetches went
from 1.9 GB to 1.0 GB, about 140 MB above the shell. The shell was always flat, since it has
no such cache. Idle full Chrome is still about 470 MB with 4 tabs.

Resetting a tab to a blank page between fetches did not help, so tab recycling was not built.

### A challenge marker counts only on a page without content (2026-12-30)

The rule before this one counted some markers at any size, and the rest under 30,720 bytes. Of
286 real pages read on full Chrome, 13 came back as challenges. Most carried
`cdn-cgi/challenge-platform`, which Cloudflare adds to ordinary pages. The others quoted a marker.
A captcha wall of 62,189 bytes was missed, since its bytes were script.

The page's own text and links now decide. The longest check read had 1,507 characters, and none
had more than 3 links into its own site, but for ALTCHA's. Every real Cloudflare check read also
carried `cf_chl_`, so `challenge-platform` is no marker any more.

### A check no rule names is known by its reload (2026-12-30)

321 pages on full Chrome set the rule, and 252 from other hosts then tested it. 19 of those 252
replaced their own document at the same address, and all 19 were checks. About 3% of ordinary
pages were bare enough to be watched.

2 other signs were tried and dropped. "Bare, and nothing changed" was right on 6 pages and wrong
on 5, so a page that never moves gets no verdict. Asking the same host for a made-up address
missed 5 of 9 checks, and costs a second request.

### A pooled tab keeps its browser context (date not recorded)

Recycling the context on every fetch was built and measured, then rejected. It cost 24 ms a
fetch on the shell and 62 ms on full Chrome, on a local page. Repeat visits to
challenge-gated sites also lost their clearance: 24 of 69 repeat fetches passed, against 33
with the context kept. 4 of 23 sites passed only with it kept.

### Launch switches go through `client::Switches` (date not recorded)

A switch written with its own `--` reached Chrome as `----x` and was ignored. A switch given
twice took whichever value landed last, because chromiumoxide renders arguments in no fixed
order. The shell's own dashed list had therefore never taken effect. It was removed, not
switched on: every measurement of the shell had been made with chromiumoxide's defaults.

### A freed client asks Chrome to exit (date not recorded)

A killed Chrome's helper processes outlive it for a moment. 1 of them recreated
`Default/Shared Dictionary/db` in the removed profile. That happened 3 to 12 times per run of
20 to 25 shell clients freed right after a fetch. After the change it happened 0 times in 40.

## Server

### The core owns all policy (2026-09-20)

`ServerCore` holds the guard, the ceilings, the store and the clients. A front-end only
presents.

### The default engine is `full` (2026-09-20)

Full Chrome read 18 of 22 popular sites, against 10 for the shell. The pool's clients pass
`bypass_anti_bot=True`, which a call can turn off.

### The egress proxy gives 64 places a tab (date not recorded)

Chrome keeps the connections of pages it left: up to 64 per full-engine tab and 32 per shell
tab, on Chrome 148. A busy server therefore fills its proxy with idle tunnels. A core sizes
its proxy from its tabs and fits the open-file limit at start.

A full Chrome also opens 1 connection to `www.google.com` per tab at launch. No switch stopped
it. The proxy allows it as a public address.

## Tooling

### An `as` import sits on its own line (2026-12-14)

Both projects follow the maintainer's lint template, which has no `combine-as-imports`. The
library dropped the setting to match the server, so 1 configuration passes both linters.

### A tests folder is no package (2026-12-14)

Each test file imports helpers with `from conftest import ...`, which a package layout breaks.
The lint template's test ignores therefore include `INP001`.

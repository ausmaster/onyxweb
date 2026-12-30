//! Core navigate-and-capture step, running on a page drawn from the pool.
//!
//! Driven by `Client` on the shared tokio runtime; the sync API releases the GIL around it.
//! One pooled page per fetch: configure (per-call overrides only), navigate,
//! capture, replace the tab on error. Pool pages keep their base config + console
//! listeners across fetches.

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use chromiumoxide::Page;
use chromiumoxide::cdp::browser_protocol::fetch::{
    DisableParams as FetchDisableParams, EnableParams as FetchEnableParams, EventRequestPaused,
    FailRequestParams, RequestPattern,
};
use chromiumoxide::cdp::browser_protocol::network::{
    ErrorReason, ResourceType, SetBlockedUrLsParams, SetExtraHttpHeadersParams,
};
use chromiumoxide::cdp::browser_protocol::page::{
    AddScriptToEvaluateOnNewDocumentParams, CaptureScreenshotFormat, CaptureScreenshotParams,
    EventDomContentEventFired, EventFrameNavigated, EventLoadEventFired, NavigateParams,
    ReferrerPolicy, RemoveScriptToEvaluateOnNewDocumentParams, ScriptIdentifier, StopLoadingParams,
};
use chromiumoxide::error::CdpError;
use futures::StreamExt;

use crate::config::{
    ActionErrorPolicy, ActionRs, ClientConfigRs, FetchConfigRs, HashNavigation, ImageFormat,
    ScreenshotConfigRs, WaitUntil,
};
use crate::dom::{form_asks_only_for, has_content, is_bare};
use crate::error::{OnyxError, Result, navigation_failure};
use crate::pool::{CertInfoRs, PageGuard, block_patterns, metrics};
use crate::result::ConsoleMessageRs;

/// True when ``target`` differs from ``prev`` only by URL fragment (the part
/// after `#`) AND the fragment actually differs. chromium treats such
/// transitions as same-document navigations: no new HTTP request, no `load`
/// event, no `domContentLoaded` event — only `Page.navigatedWithinDocument`
/// fires.
///
/// Identical URLs (same path/query, same fragment or both fragmentless) are
/// NOT same-doc — chromium does a full reload, the init scripts re-fire, and
/// the load event fires; we want the normal goto path.
///
/// Used by `capture_page`: a fetch reloads such a URL from a blank page, or with
/// `hash_navigation = Continue` moves within the document via `Runtime.evaluate`.
/// `Page.navigate` can't be used directly — chromiumoxide's future for it never
/// resolves for a hash-only change on a pooled tab.
fn is_same_document_change(prev: &str, target: &str) -> bool {
    fn split(s: &str) -> (&str, Option<&str>) {
        match s.split_once('#') {
            Some((p, h)) => (p, Some(h)),
            None => (s, None),
        }
    }
    let (prev_prefix, prev_hash) = split(prev);
    let (target_prefix, target_hash) = split(target);
    prev_prefix == target_prefix && prev_hash != target_hash
}

/// Apply an action's failure policy. Returns ``Ok(true)`` if the action
/// succeeded (caller should run any post-action wait), ``Ok(false)`` if it
/// failed but the policy said to continue/ignore, or ``Err`` to propagate
/// (policy=Abort).
fn handle_action_result(
    res: std::result::Result<(), CdpError>,
    policy: ActionErrorPolicy,
    guard: &PageGuard,
    action_name: &'static str,
    selector: &str,
) -> Result<bool> {
    match res {
        Ok(()) => Ok(true),
        Err(e) => match policy {
            // Chrome's own answer refusing the action is the page's and the caller's. Any other
            // fault keeps its cause and gains the action's name, which CDP's text lacks.
            ActionErrorPolicy::Abort => Err(match e {
                CdpError::Chrome(refusal) => OnyxError::Action {
                    action: action_name,
                    selector: selector.to_string(),
                    detail: refusal.to_string(),
                },
                other => match OnyxError::from(other) {
                    OnyxError::Cdp(msg) => {
                        OnyxError::Cdp(format!("action {action_name}({selector}) failed: {msg}"))
                    }
                    other => other,
                },
            }),
            ActionErrorPolicy::Continue => {
                let e = OnyxError::from(e);
                let timestamp = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_secs_f64())
                    .unwrap_or(0.0);
                guard.console_messages().lock().push(ConsoleMessageRs {
                    kind: "error".to_string(),
                    text: format!("Action {action_name}({selector}) failed: {e}"),
                    timestamp,
                });
                Ok(false)
            }
            ActionErrorPolicy::Ignore => {
                let e = OnyxError::from(e);
                log::debug!(
                    target: "onyxweb::engine",
                    "action {action_name}({selector}) ignored error: {e}"
                );
                Ok(false)
            }
        },
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CaptureMode {
    Html,
    Png,
    Both,
}

/// A WAF / anti-bot measure encountered during a fetch. Detected always (even
/// with `bypass_anti_bot` off) so callers get the signal regardless.
pub struct AntiBotRs {
    /// Vendor: `"akamai"` / `"cloudflare"` / `"datadome"` / `"perimeterx"` /
    /// `"imperva"`, or `None` for a generic challenge with no identifiable vendor.
    pub vendor: Option<String>,
    /// `"challenge"` (a JS interstitial) or `"block"` (a hard 403/429).
    pub kind: &'static str,
    /// True if onyxweb got past it to the real page (challenge cleared or the
    /// self-heal recovered); False if the captured page is the stub / block.
    pub resolved: bool,
}

#[derive(Default)]
pub struct CaptureOutput {
    pub html: Option<String>,
    pub png: Option<Vec<u8>>,
    pub console_messages: Vec<ConsoleMessageRs>,
    pub final_url: String,
    /// The URL originally requested (before any redirects).
    pub request_url: String,
    /// Redirect hops to the final response — (url, status, remote_ip) in order.
    pub redirect_chain: Vec<(String, u16, Option<String>)>,
    pub status_code: u16,
    pub status_text: String,
    pub mime_type: String,
    /// Negotiated protocol (`"http/1.1"`, `"h2"`, `"h3"`, ...). Empty when the
    /// browser reported none (data: URLs, some cached responses).
    pub protocol: String,
    pub remote_ip: Option<String>,
    pub remote_port: Option<u16>,
    /// Main-doc response headers as (name, value) pairs, duplicates preserved
    /// (Set-Cookie split into one pair each). The canonical `raw_headers`
    /// string + its hash are derived from this list.
    pub headers: Vec<(String, String)>,
    /// TLS certificate info (`None` for plain HTTP).
    pub cert_info: Option<CertInfoRs>,
    /// Byte length of the captured (post-JS) HTML body. 0 when no HTML was
    /// captured (screenshot-only mode).
    pub content_length: usize,
    pub elapsed_s: f64,
    /// JSON-string per ``FetchConfig.post_load_scripts`` entry, ``None`` for
    /// ``undefined`` / non-serializable JS returns. Empty when no
    /// ``post_load_scripts`` were configured.
    pub post_load_results: Vec<Option<String>>,
    /// WAF / anti-bot measure encountered, if any (`None` = clean).
    pub anti_bot: Option<AntiBotRs>,
}

/// Navigate an already-configured pooled page to `url` and capture.
pub async fn capture_page(
    guard: &PageGuard,
    url: &str,
    base: &ClientConfigRs,
    per_call: &FetchConfigRs,
    per_shot: &ScreenshotConfigRs,
    mode: CaptureMode,
) -> Result<CaptureOutput> {
    let t0 = Instant::now();
    log::debug!(target: "onyxweb::engine", "[{url}] capture_page mode={mode:?}");

    // Reject an unusable URL before touching the tab. Chrome answers its
    // `Page.navigate` with an error at once, but chromiumoxide holds that error
    // for a navigation that never starts, so the fetch would sit out its timeout.
    if let Err(e) = url::Url::parse(url) {
        return Err(OnyxError::InvalidUrl(format!(
            "{url:?} ({e}); pass an absolute URL with a scheme, e.g. \"https://example.com/\""
        )));
    }

    // A pure screenshot (no HTML) defaults to its own budget; fetch/fetch_all
    // default to the navigation one, since both dominate their own op.
    let default_timeout_ms = match mode {
        CaptureMode::Png => base.timeout.screenshot_ms,
        CaptureMode::Html | CaptureMode::Both => base.timeout.navigation_ms,
    };
    let timeout_ms = per_call
        .timeout_ms
        .or(per_shot.timeout_ms)
        .unwrap_or(default_timeout_ms);

    // Hoist wait_until computation before the fut block so the timeout
    // error path (outside the fut) can name which lifecycle event was
    // being awaited.
    let wait_until = per_call
        .wait_until
        .or(per_shot.wait_until)
        .unwrap_or(base.wait_until);
    let wait_until_label: &'static str = match wait_until {
        WaitUntil::Load => "load",
        WaitUntil::DomContentLoaded => "domcontentloaded",
    };
    let bypass_anti_bot = per_call.bypass_anti_bot.unwrap_or(base.bypass_anti_bot);
    let hash_navigation = per_call.hash_navigation.unwrap_or(base.hash_navigation);

    let page = guard.page();
    let unsettled = guard.unsettled();

    // Per-call init scripts — register BEFORE the timeout-wrapped main work
    // so we hold their identifiers in outer scope for cleanup. ``page.execute``
    // for ``Page.addScriptToEvaluateOnNewDocument`` is fast (one CDP RTT) and
    // shouldn't itself block long enough to need the lifecycle timeout.
    // Cleanup runs unconditionally below — success or failure path.
    let mut script_ids: Vec<ScriptIdentifier> = Vec::with_capacity(per_call.scripts.len());
    for src in &per_call.scripts {
        log::trace!(
            target: "onyxweb::engine",
            "[{url}] registering per-call init script ({} chars)",
            src.len()
        );
        let resp = page
            .execute(AddScriptToEvaluateOnNewDocumentParams::new(src.clone()))
            .await?;
        script_ids.push(resp.identifier.clone());
    }

    // On an anti-bot block, `bypass_anti_bot` retries once after dropping the
    // tab's anti-bot cookies (loop body re-runs a fresh navigate+capture).
    let mut healed = false;
    let mut block_hit: Option<&'static str> = None;
    // Set once the page reaches `wait_until`, so a timeout after it — settle,
    // anti-bot wait, post_load_scripts, actions — isn't reported as navigation.
    let reached_lifecycle = std::sync::atomic::AtomicBool::new(false);
    // Set when the fetch returns at `domcontentloaded` before its page reached `load`. The
    // navigation is then still open in the tab, and the next one would queue behind it.
    let left_open = std::sync::atomic::AtomicBool::new(false);
    let fut_result = loop {
        let started = Instant::now();
        let fut = async {
            reached_lifecycle.store(false, std::sync::atomic::Ordering::Relaxed);
            left_open.store(false, Ordering::Relaxed);
            // Per-call viewport override (e.g. different size just for this screenshot).
            if let Some((w, h)) = per_shot.viewport {
                log::trace!(target: "onyxweb::engine", "[{url}] override viewport {w}x{h}");
                page.execute(metrics(base, w, h)).await?;
            }

            // Per-call URL blocking — apply the merged `base + per-call` list;
            // the baseline is restored after capture (cleanup below).
            if !per_call.block_urls.is_empty() {
                let mut merged = base.network.block_urls.clone();
                merged.extend(per_call.block_urls.iter().cloned());
                log::trace!(
                    target: "onyxweb::engine",
                    "[{url}] applying {} blocked URLs (base={}, per_call={})",
                    merged.len(),
                    base.network.block_urls.len(),
                    per_call.block_urls.len()
                );
                page.execute(SetBlockedUrLsParams {
                    url_patterns: Some(block_patterns(&merged)),
                })
                .await?;
            }

            // Per-call header merge — only if there ARE per-call / per-shot extras
            // OR a base Referer that needs lifting out.
            let mut headers_map = base.network.extra_headers.clone();
            for (k, v) in &per_call.extra_headers {
                headers_map.insert(k.clone(), v.clone());
            }
            for (k, v) in &per_shot.extra_headers {
                headers_map.insert(k.clone(), v.clone());
            }
            // Lift `Referer` (case-insensitive) out of the merged headers map. Left there, it
            // would go out on every request the page makes, its images included, in place of
            // the page's own URL. `Page.navigate`'s `referrer` parameter, applied below, sends
            // it on the document request alone.
            let mut referrer: Option<String> = None;
            let referer_keys: Vec<String> = headers_map
                .keys()
                .filter(|k| k.eq_ignore_ascii_case("referer"))
                .cloned()
                .collect();
            for k in referer_keys {
                referrer = headers_map.remove(&k);
            }
            let has_per_fetch_extras =
                !per_call.extra_headers.is_empty() || !per_shot.extra_headers.is_empty();
            if has_per_fetch_extras || referrer.is_some() {
                log::trace!(
                    target: "onyxweb::engine",
                    "[{url}] merging headers (per_call={}, per_shot={}, referrer={})",
                    per_call.extra_headers.len(),
                    per_shot.extra_headers.len(),
                    referrer.is_some()
                );
                let headers = chromiumoxide::cdp::browser_protocol::network::Headers::new(
                    serde_json::to_value(&headers_map)
                        .map_err(|e| OnyxError::Internal(e.to_string()))?,
                );
                page.execute(SetExtraHttpHeadersParams::new(headers))
                    .await?;
            }

            // A URL that differs from the tab's page only by fragment would continue that
            // document: no request, the earlier fetch's DOM kept. Continue only when
            // asked and no per-call init script needs a new document.
            let current_url = guard.current_url();
            let same_document =
                matches!(&current_url, Some(prev) if is_same_document_change(prev, url));
            let continue_document = same_document
                && hash_navigation == HashNavigation::Continue
                && per_call.scripts.is_empty();
            // Every other fetch leaves for a blank page first, so it never depends on
            // whatever the tab was last showing: not the prior document's DOM, and not
            // its still-in-flight network activity, whose late DCL/load event would
            // otherwise land on this fetch's freshly subscribed listeners (no loaderId
            // on those events to tell it apart from this fetch's own). Skipped only for
            // a fresh tab's first fetch, which is already at about:blank.
            if current_url.is_some() && !continue_document {
                // Name the stage, never the URL: `current_url` is whatever the tab last showed,
                // which on a shared pool is another caller's page, query string and all.
                log::trace!(target: "onyxweb::engine", "[{url}] stage=reset-from");
                leave_for_blank(page).await?;
            }
            // What the tab logged before this fetch is not this page's. That covers a kept
            // document's lines between fetches, and the init scripts' lines on the blank page.
            guard.clear_console().await;
            // Outside the block above, so a tab's first fetch and a continued hash navigation
            // both name the stage they reached.
            log::trace!(target: "onyxweb::engine", "[{url}] stage=navigate");

            // Subscribe before the nav so the race below can't miss an early event.
            let t_goto = Instant::now();
            let mut dcl_stream = page
                .event_listener::<EventDomContentEventFired>()
                .await
                .map_err(OnyxError::from)?;
            let mut load_stream = page
                .event_listener::<EventLoadEventFired>()
                .await
                .map_err(OnyxError::from)?;
            let mut frame_nav_stream = page
                .event_listener::<EventFrameNavigated>()
                .await
                .map_err(OnyxError::from)?;

            // Continuing moves within the document through Runtime.evaluate, since
            // chromiumoxide's navigate future never resolves for a hash-only change.
            let nav_params: Option<NavigateParams> = if continue_document {
                let escaped = serde_json::to_string(url).unwrap_or_else(|_| "''".to_string());
                page.evaluate(format!("location.href = {escaped};").as_str())
                    .await?;
                None
            } else {
                let target = url.to_string();
                // ReferrerPolicy::UnsafeUrl passes the full referrer through; the
                // default strips path/query cross-origin.
                Some(match referrer.as_ref() {
                    Some(r) => NavigateParams::builder()
                        .url(target)
                        .referrer(r.clone())
                        .referrer_policy(ReferrerPolicy::UnsafeUrl)
                        .build()
                        .map_err(|e| OnyxError::Cdp(format!("navigate params: {e}")))?,
                    None => NavigateParams::new(target),
                })
            };
            let same_doc_nav = nav_params.is_none();

            // Race goto (blocks until every frame loads) against the lifecycle
            // event, gated behind the new doc's main-frame commit so the outgoing
            // page's lingering pushState / late load can't resolve early and
            // capture stale content. A main-frame commit of Chrome's own error page names the URL
            // it could not reach: then goto's answer, which names the cause, is awaited.
            if let Some(nav_params) = nav_params {
                let nav_fut = async {
                    let answer = page.goto(nav_params).await.map(drop);
                    #[cfg(feature = "test-seams")]
                    crate::seams::record_late(crate::seams::OUTCOME).await;
                    answer
                };
                tokio::pin!(nav_fut);
                let lifecycle = async {
                    let mut unreachable = false;
                    while let Some(evt) = frame_nav_stream.next().await {
                        if evt.frame.parent_id.is_none() {
                            unreachable = evt.frame.unreachable_url.is_some();
                            break;
                        }
                    }
                    // Whether the page reached `load`.
                    let loaded = match wait_until {
                        // load: DCL-miss fallback.
                        WaitUntil::DomContentLoaded => tokio::select! {
                            _ = dcl_stream.next() => false,
                            _ = load_stream.next() => true,
                        },
                        WaitUntil::Load => {
                            let _ = load_stream.next().await;
                            true
                        }
                    };
                    (loaded, unreachable)
                };
                let answer = tokio::select! {
                    r = &mut nav_fut => r,
                    (loaded, unreachable) = lifecycle => {
                        left_open.store(!loaded, Ordering::Relaxed);
                        if unreachable { (&mut nav_fut).await } else { Ok(()) }
                    }
                };
                if let Err(e) = answer {
                    // A CDP timeout stays a timeout; every other cause is classified
                    // where the browser names it.
                    if matches!(e, CdpError::Timeout) {
                        return Err(OnyxError::Timeout(e.to_string()));
                    }
                    return Err(navigation_failure(
                        &e.to_string(),
                        guard.main_doc_status().await,
                        url,
                    ));
                }
            }
            log::trace!(
                target: "onyxweb::engine",
                "[{url}] nav done in {:?}",
                t_goto.elapsed()
            );
            reached_lifecycle.store(true, std::sync::atomic::Ordering::Relaxed);

            // Optional post-event settle — lets late async JS mutate the DOM on
            // SPAs that render AFTER the chosen lifecycle event fires.
            let wait_after_ms = per_call
                .wait_after_ms
                .or(per_shot.wait_after_ms)
                .unwrap_or(base.wait_after_ms);
            if wait_after_ms > 0 {
                log::trace!(target: "onyxweb::engine", "[{url}] settle {wait_after_ms}ms");
                tokio::time::sleep(Duration::from_millis(wait_after_ms)).await;
            }

            // Anti-bot challenge interstitial (Akamai/Cloudflare/DataDome/...):
            // a small "checking your browser / verify you're human" stub that
            // runs a JS check then self-reloads/redirects to the real page. When
            // bypass_anti_bot is on, poll for that resolution instead of
            // capturing the stub. The metadata + content captured below then
            // reflect the real page (the reload fires a fresh responseReceived).
            // A challenge that never auto-solves (e.g. an interactive captcha)
            // just times out and we capture whatever's on screen.
            //
            // A check no rule names is known by what it does. It shows nothing, then gives way
            // to the page at its own address. So a bare page is watched too, and named a
            // challenge only when it did that.
            let mut challenge_hit: Option<&'static str> = None;
            let mut unnamed = false;
            if bypass_anti_bot {
                let mut probe = page.content().await.unwrap_or_default();
                let at = page.url().await.ok().flatten();
                let at = at.as_deref().unwrap_or(url);
                let named = challenge_vendor(&probe, at);
                // A challenge served with an error status is a refusal wearing a page. The
                // host answered once, and waiting on it again only costs the caller time.
                // One served on 200 is a gate, and gates are worth waiting for.
                let refused = guard
                    .main_doc_status()
                    .await
                    .is_some_and(|status| status >= 400);
                if named.is_some() || is_bare(&probe, at) {
                    challenge_hit = named;
                    let vendor = named.unwrap_or("unnamed");
                    // The detector names a page for its captcha only when that captcha is drawn for
                    // a person to solve, so its verdict decides. A captcha on another vendor's page
                    // is read from the page itself.
                    let captcha = matches!(vendor, "recaptcha" | "hcaptcha")
                        || is_interactive_captcha(&probe);
                    let waitable = !captcha && !refused;
                    // A bare page is most often an ordinary one, so its watch takes at most half
                    // of the time the fetch has left.
                    let left = Duration::from_millis(timeout_ms).saturating_sub(started.elapsed());
                    let longest = match named {
                        Some(_) => Duration::from_millis(CHALLENGE_MAX_WAIT_MS),
                        None => BARE_MAX_WATCH.min(left / 2),
                    };
                    log::debug!(
                        target: "onyxweb::engine",
                        "[{url}] {} — {}",
                        match named {
                            Some(vendor) => format!("anti-bot challenge ({vendor}) detected"),
                            None => "a page with no content, which may be a check".to_string(),
                        },
                        if !waitable {
                            "reported as it stands: waiting cannot pass it".to_string()
                        } else {
                            format!("waiting up to {}ms to resolve", longest.as_millis())
                        }
                    );
                    let deadline = Instant::now() + longest;
                    let mut born = document_born(page).await;
                    let mut replaced = false;
                    let wait_start = Instant::now();
                    let mut last_len = probe.len();
                    let mut moved = false;
                    let mut changed = Instant::now();
                    let mut pressed = false;
                    // The controls this challenge is holding closed, by position among the
                    // page's controls. Looked at before the wait, so a gate that opens its
                    // control early is still seen closed first.
                    let mut held: Vec<u32> = Vec::new();
                    if waitable {
                        press_opened_control(page, &mut held).await;
                    }
                    while waitable && Instant::now() < deadline {
                        tokio::time::sleep(Duration::from_millis(CHALLENGE_POLL_MS)).await;
                        let now_born = document_born(page).await.or(born);
                        let reloaded = born.is_some() && now_born != born;
                        born = now_born;
                        replaced |= reloaded;
                        probe = page.content().await.unwrap_or_default();
                        let stable = probe.len() == last_len;
                        if reloaded || !stable {
                            moved = true;
                            changed = Instant::now();
                        }
                        last_len = probe.len();
                        // A gate ignores a click until its own check has finished and it opens
                        // its control, so the control is watched on every poll and pressed
                        // once, when the page opens it. Nothing else on the page is touched, and
                        // nothing at all on a page no rule names.
                        if named.is_some()
                            && !pressed
                            && press_opened_control(page, &mut held).await
                        {
                            pressed = true;
                            log::debug!(
                                target: "onyxweb::engine",
                                "[{url}] {vendor} challenge opened its control: pressed it"
                            );
                        }
                        // Done once the challenge is gone and the page behind it is whole:
                        // loaded, and the same on 2 polls. A challenge's reload can land a
                        // thin early page (title only). So a page that shows no content must
                        // also stay quiet as long as a wall is given to move.
                        if challenge_vendor(&probe, at).is_none()
                            && stable
                            && is_loaded(page).await
                            && (has_content(&probe, at) || changed.elapsed() >= WALL_PROBE_TIMEOUT)
                        {
                            break;
                        }
                        // Nothing held closed and nothing moving: a wall, not a gate. A rate-limit
                        // page or an interactive captcha cannot pass by waiting — its own page
                        // says as much — so report it now instead of spending the whole budget.
                        // A page that is holding a control closed is still working, and is
                        // given the wait.
                        if !moved && held.is_empty() && wait_start.elapsed() >= WALL_PROBE_TIMEOUT {
                            log::debug!(
                                target: "onyxweb::engine",
                                "[{url}] {vendor} challenge never moved and offers no control — \
                                 reporting it as it stands"
                            );
                            break;
                        }
                    }
                    log::debug!(
                        target: "onyxweb::engine",
                        "[{url}] challenge wait done (resolved={}, bytes={})",
                        challenge_vendor(&probe, at).is_none(),
                        probe.len()
                    );
                    let now_at = page.url().await.ok().flatten();
                    if named.is_none() && replaced && now_at.as_deref() == Some(at) {
                        challenge_hit = Some("unknown");
                        unnamed = true;
                    }
                }
            }

            // Per-call navigation blocking — arm AFTER the initial load + settle
            // so the original page is reachable, but BEFORE actions so any
            // JS-driven navigation they trigger is intercepted. Filter at the
            // Fetch.enable layer (resource_type=Document) so subresources never
            // fire ``Fetch.requestPaused`` — they go through chromium's normal
            // path with zero CDP overhead. Cleanup (``Fetch.disable``) runs
            // unconditionally below.
            if per_call.block_navigation {
                if guard.auth_fetch_active() {
                    // chromiumoxide owns this tab's Fetch domain for proxy auth;
                    // adding our own Fetch interception would clobber it, so
                    // navigation blocking is unavailable here.
                    log::warn!(
                        target: "onyxweb::engine",
                        "[{url}] block_navigation is unsupported with an authenticated proxy; navigation not blocked"
                    );
                } else {
                    log::trace!(
                        target: "onyxweb::engine",
                        "[{url}] block_navigation: enabling Fetch interception (Document only)"
                    );
                    let document_only = RequestPattern::builder()
                        .resource_type(ResourceType::Document)
                        .build();
                    page.execute(FetchEnableParams::builder().pattern(document_only).build())
                        .await?;
                    let mut paused_stream = page
                        .event_listener::<EventRequestPaused>()
                        .await
                        .map_err(OnyxError::from)?;
                    let page_for_task = page.clone();
                    tokio::spawn(async move {
                        while let Some(evt) = paused_stream.next().await {
                            // Pattern guarantees only Document-type requests reach
                            // us; abort each.
                            let _ = page_for_task
                                .execute(FailRequestParams::new(
                                    evt.request_id.clone(),
                                    ErrorReason::Aborted,
                                ))
                                .await;
                        }
                    });
                }
            }

            // Per-call post-load scripts — run arbitrary JS on the loaded page
            // via Runtime.evaluate (one CDP roundtrip each). The primary
            // primitive for "do JS work on the loaded page".
            //
            // chromiumoxide forces return_by_value, so primitives / plain objects
            // / arrays come back JSON-decoded in `RemoteObject.value`. Function
            // returns keep type=Function — surfaced as `None` (not chromium's
            // empty dict). DOM nodes / Window serialize to `{}` (chromium can't
            // enumerate them); callers that must distinguish should filter in
            // their own script. Sources aren't wrapped in a DOM-detecting
            // trampoline — that would break multi-statement / throw / try-catch
            // bodies.
            let mut post_load_results: Vec<Option<String>> =
                Vec::with_capacity(per_call.post_load_scripts.len());
            for (i, src) in per_call.post_load_scripts.iter().enumerate() {
                log::trace!(
                    target: "onyxweb::engine",
                    "[{url}] post_load_script[{i}] ({} chars)",
                    src.len()
                );
                let eval_result = page.evaluate(src.as_str()).await.map_err(|e| {
                    let detail = match e {
                        // Chrome's record of a throw holds an object id that differs each run.
                        // The message carries what the page threw, as its console does.
                        CdpError::JavascriptException(det) => {
                            let thrown = det.exception.as_ref().and_then(|o| o.description.clone());
                            format!("the script threw {}", thrown.unwrap_or(det.text))
                        }
                        other => OnyxError::from(other).to_string(),
                    };
                    OnyxError::PostLoadScript { index: i, detail }
                })?;
                let is_function = matches!(
                    eval_result.object().r#type,
                    chromiumoxide::cdp::js_protocol::runtime::RemoteObjectType::Function
                );
                let serialized = if is_function {
                    None
                } else {
                    eval_result.value().map(|v| v.to_string())
                };
                if serialized.is_none() {
                    log::debug!(
                        target: "onyxweb::engine",
                        "[{url}] post_load_script[{i}] returned non-serializable / undefined / function"
                    );
                }
                post_load_results.push(serialized);
            }

            // Optional settle window AFTER post_load_scripts and BEFORE actions /
            // capture. Distinct from `wait_after_ms` (which fires before
            // post_load_scripts). Lets scripts that schedule async work
            // (setTimeout, fetch, deferred DOM mutations) finish before capture.
            let wait_after_post_load_ms = per_call
                .wait_after_post_load_ms
                .or(per_shot.wait_after_post_load_ms)
                .unwrap_or(base.wait_after_post_load_ms);
            if wait_after_post_load_ms > 0 {
                log::trace!(
                    target: "onyxweb::engine",
                    "[{url}] post-load settle {wait_after_post_load_ms}ms"
                );
                tokio::time::sleep(Duration::from_millis(wait_after_post_load_ms)).await;
            }

            // Run post-load actions BEFORE HTML capture so the captured DOM
            // reflects post-action state (and a Click that triggers nav still
            // gets a final_url update from the response listener).
            for action in &per_call.actions {
                match action {
                    ActionRs::Click {
                        selector,
                        wait_after_ms: w,
                        on_error,
                    } => {
                        log::trace!(target: "onyxweb::engine", "[{url}] click action: {selector}");
                        let res = async {
                            let element = page.find_element(selector).await?;
                            element.click().await?;
                            Ok::<_, CdpError>(())
                        }
                        .await;
                        let ok = handle_action_result(res, *on_error, guard, "click", selector)?;
                        if ok && *w > 0 {
                            tokio::time::sleep(Duration::from_millis(*w)).await;
                        }
                    }
                    ActionRs::Fill {
                        selector,
                        value,
                        wait_after_ms: w,
                        on_error,
                    } => {
                        log::trace!(target: "onyxweb::engine", "[{url}] fill action: {selector}");
                        let value_js = serde_json::to_string(value)
                            .map_err(|e| OnyxError::Internal(format!("fill value: {e}")))?;
                        let res = async {
                            let element = page.find_element(selector).await?;
                            let fn_src = format!(
                                "function() {{ \
                                this.focus(); \
                                this.value = {value_js}; \
                                this.dispatchEvent(new Event('input', {{bubbles: true}})); \
                                this.dispatchEvent(new Event('change', {{bubbles: true}})); \
                            }}"
                            );
                            element.call_js_fn(fn_src, false).await?;
                            Ok::<_, CdpError>(())
                        }
                        .await;
                        let ok = handle_action_result(res, *on_error, guard, "fill", selector)?;
                        if ok && *w > 0 {
                            tokio::time::sleep(Duration::from_millis(*w)).await;
                        }
                    }
                    ActionRs::Hover {
                        selector,
                        wait_after_ms: w,
                        on_error,
                    } => {
                        log::trace!(target: "onyxweb::engine", "[{url}] hover action: {selector}");
                        let res = async {
                            let element = page.find_element(selector).await?;
                            element.hover().await?;
                            Ok::<_, CdpError>(())
                        }
                        .await;
                        let ok = handle_action_result(res, *on_error, guard, "hover", selector)?;
                        if ok && *w > 0 {
                            tokio::time::sleep(Duration::from_millis(*w)).await;
                        }
                    }
                    ActionRs::Wait { duration_ms } => {
                        log::trace!(target: "onyxweb::engine", "[{url}] wait action: {duration_ms}ms");
                        tokio::time::sleep(Duration::from_millis(*duration_ms)).await;
                    }
                }
            }

            // URL, response and HTML are read as one snapshot of one document. A page can replace
            // itself just as it is read — a script that navigates on a timer, as a redirect page
            // does — and then a read of the old document fails or comes back from the blank one in
            // between. The document that replaced it is what the caller gets, read once it has
            // loaded, so every field describes the same page.
            let mut replaced = 0;
            let (final_url, main_resp, html) = loop {
                let final_url = page
                    .url()
                    .await
                    .ok()
                    .flatten()
                    .unwrap_or_else(|| url.to_string());
                // Main-doc response from the pool's Network.responseReceived listener —
                // captured on response headers, independent of wait_until choice.
                // Same-document navs don't trigger a new HTTP response, so fall back to
                // the prior fetch's response (the document hasn't actually changed).
                let main_resp = guard
                    .main_response()
                    .await
                    .or_else(|| {
                        if same_doc_nav {
                            guard.prev_main_response()
                        } else {
                            None
                        }
                    })
                    .unwrap_or_default();
                if !matches!(mode, CaptureMode::Html | CaptureMode::Both) {
                    break (final_url, main_resp, None);
                }
                let t_html = Instant::now();
                let read = if base.include.shadow_dom || base.include.iframes {
                    capture_html(page, base.include.shadow_dom, base.include.iframes).await
                } else {
                    page.content().await.map_err(OnyxError::from)
                };
                let moved = page
                    .url()
                    .await
                    .ok()
                    .flatten()
                    .is_some_and(|now| now != final_url);
                // Gone: the read targeted a document that no longer exists. Empty: it landed on
                // the new one before that had any content, which no loaded page serializes to.
                let gone = matches!(&read, Err(e) if document_replaced(e));
                let empty = matches!(&read, Ok(html) if html.is_empty());
                if (moved || gone || empty) && replaced < MAX_DOCUMENT_REPLACEMENTS {
                    replaced += 1;
                    log::debug!(
                        target: "onyxweb::engine",
                        "[{url}] the page replaced itself while it was read; reading the new one"
                    );
                    settle_replacement(page).await;
                    continue;
                }
                let html = read?;
                log::trace!(
                    target: "onyxweb::engine",
                    "[{url}] content: {} bytes in {:?}",
                    html.len(),
                    t_html.elapsed()
                );
                break (final_url, main_resp, Some(html));
            };

            let redirect_chain: Vec<(String, u16, Option<String>)> = guard
                .redirects()
                .await
                .into_iter()
                .map(|h| (h.url, h.status, h.remote_ip))
                .collect();

            let mut out = CaptureOutput {
                content_length: html.as_ref().map_or(0, String::len),
                html,
                png: None,
                console_messages: Vec::new(),
                final_url,
                request_url: url.to_string(),
                redirect_chain,
                status_code: main_resp.status,
                status_text: main_resp.status_text,
                mime_type: main_resp.mime_type,
                protocol: main_resp.protocol,
                remote_ip: main_resp.remote_ip,
                remote_port: main_resp.remote_port,
                headers: main_resp.headers,
                cert_info: main_resp.cert_info,
                elapsed_s: 0.0,
                post_load_results,
                anti_bot: None,
            };

            // Anti-bot indicator for a challenge we waited out (challenge_hit set
            // above). `resolved` reflects whether the captured page is still a
            // challenge stub. The block case is handled after the retry loop.
            if let Some(vendor) = challenge_hit {
                let html = out.html.as_deref().unwrap_or_default();
                let resolved = challenge_vendor(html, &out.final_url).is_none()
                    && (!unnamed || has_content(html, &out.final_url));
                out.anti_bot = Some(AntiBotRs {
                    vendor: vendor_opt(vendor),
                    kind: "challenge",
                    resolved,
                });
            }

            if matches!(mode, CaptureMode::Png | CaptureMode::Both) {
                let cdp_format = match per_shot.format {
                    ImageFormat::Png => CaptureScreenshotFormat::Png,
                    ImageFormat::Jpeg => CaptureScreenshotFormat::Jpeg,
                    ImageFormat::Webp => CaptureScreenshotFormat::Webp,
                };
                let mut builder = CaptureScreenshotParams::builder()
                    .format(cdp_format)
                    .capture_beyond_viewport(per_shot.full_page);
                if let Some(q) = per_shot.quality {
                    builder = builder.quality(q as i64);
                }
                let t_shot = Instant::now();
                let bytes = page.screenshot(builder.build()).await?;
                log::trace!(
                    target: "onyxweb::engine",
                    "[{url}] screenshot: {} bytes ({:?}, format={:?})",
                    bytes.len(),
                    t_shot.elapsed(),
                    per_shot.format
                );
                out.png = Some(bytes);
            }

            // Drain accumulated console messages for this fetch.
            out.console_messages = guard.take_console().await;
            if !out.console_messages.is_empty() {
                log::trace!(
                    target: "onyxweb::engine",
                    "[{url}] drained {} console messages",
                    out.console_messages.len()
                );
            }

            Ok::<_, OnyxError>(out)
        };

        let attempt = tokio::time::timeout(Duration::from_millis(timeout_ms), fut).await;
        if bypass_anti_bot
            && !healed
            && let Ok(Ok(out)) = &attempt
            && let Some(vendor) = block_vendor(out)
        {
            block_hit = Some(vendor);
            healed = true;
            log::info!(target: "onyxweb::engine", "[{url}] anti-bot block ({vendor}) — dropping anti-bot cookies + retrying once");
            guard.clear_antibot_cookies().await;
            continue;
        }
        break attempt;
    };

    // A fetch that did not end cleanly has its tab replaced, and undoes nothing. It timed out,
    // failed, or left its navigation open, and each undo would wait on that navigation. A
    // replaced tab keeps its browser context, so a session keeps what its pages stored.
    //
    // Per-call init script cleanup, so no script leaks to the next fetch on this pooled tab.
    // An error here is not raised, since it would mask the original cause. Any undo that
    // fails has the tab replaced, so it ends the undo: each later call would wait on a tab
    // already due for replacement.
    let mut undone = matches!(&fut_result, Ok(Ok(_))) && !left_open.load(Ordering::Relaxed);
    for id in &script_ids {
        undone = undone
            && page
                .execute(RemoveScriptToEvaluateOnNewDocumentParams::new(id.clone()))
                .await
                .is_ok();
    }

    // Per-call URL-block cleanup — restore the Client-level baseline so the
    // per-call additions don't leak to the next fetch. Sending an empty
    // pattern list clears all blocks if the base list is itself empty.
    if !per_call.block_urls.is_empty() {
        undone = undone
            && page
                .execute(SetBlockedUrLsParams {
                    url_patterns: Some(block_patterns(&base.network.block_urls)),
                })
                .await
                .is_ok();
    }

    // Per-call extra-headers cleanup — restore the Client-level baseline so
    // per-call overrides don't leak to subsequent fetches on this pooled tab.
    // Mirrors the block_urls cleanup pattern; same error semantics
    // (cleanup failure must not mask the original cause). Triggers on either
    // per_call/per_shot extras OR a base Referer that we lifted out — both
    // paths called `setExtraHTTPHeaders` with a modified header set.
    if (!per_call.extra_headers.is_empty() || !per_shot.extra_headers.is_empty())
        && let Ok(json) = serde_json::to_value(&base.network.extra_headers)
    {
        let headers = chromiumoxide::cdp::browser_protocol::network::Headers::new(json);
        // A test build can make this undo fail on purpose.
        #[cfg(feature = "test-seams")]
        let skipped = crate::seams::undo_fails();
        #[cfg(not(feature = "test-seams"))]
        let skipped = false;
        undone = undone
            && !skipped
            && page
                .execute(SetExtraHttpHeadersParams::new(headers))
                .await
                .is_ok();
    }

    // Per-call navigation-block cleanup — disable the Fetch domain this call
    // enabled (CDP auto-continues paused requests on disable). Skipped under an
    // authenticated proxy, where we never enabled our own Fetch (chromiumoxide
    // owns it) — disabling would break auth on the next fetch.
    if per_call.block_navigation && !guard.auth_fetch_active() {
        undone = undone && page.execute(FetchDisableParams::default()).await.is_ok();
    }

    // A screenshot's viewport sized the tab and the screen it emulates: give back the client's.
    if per_shot.viewport.is_some() {
        let size = metrics(base, base.viewport.width, base.viewport.height);
        undone = undone && page.execute(size).await.is_ok();
    }

    // A tab whose fetch did not end cleanly, or whose undo failed, stays unsettled, so its
    // guard has it replaced.
    if undone {
        unsettled.settled();
    }

    let mut result = fut_result.map_err(|_| {
        if reached_lifecycle.load(std::sync::atomic::Ordering::Relaxed) {
            log::warn!(target: "onyxweb::engine", "[{url}] post-{wait_until_label} timeout after {timeout_ms}ms");
            return OnyxError::Timeout(format!(
                "{url} reached {wait_until_label}, but the settle, anti-bot wait, \
                 post_load_scripts or actions after it did not finish within {timeout_ms}ms"
            ));
        }
        log::warn!(target: "onyxweb::engine", "[{url}] nav timeout after {timeout_ms}ms");
        OnyxError::NavigationTimeout {
            timeout_ms,
            url: url.to_string(),
            wait_until: wait_until_label,
        }
    })??;

    // Anti-bot indicator. A challenge waited out in the fut already set
    // `result.anti_bot`. Otherwise (bypass off, or a block): a WAF hard block or
    // challenge stub still on the final page → unresolved; a block we healed
    // (now clean) → resolved. Detection runs regardless of `bypass_anti_bot`.
    if result.anti_bot.is_none() {
        let html = result.html.as_deref().unwrap_or_default();
        result.anti_bot = if let Some((vendor, kind)) = header_signal(&result) {
            Some(AntiBotRs {
                vendor: Some(vendor.to_string()),
                kind,
                resolved: false,
            })
        } else if let Some(v) = block_vendor(&result) {
            Some(AntiBotRs {
                vendor: vendor_opt(v),
                kind: "block",
                resolved: false,
            })
        } else if let Some(v) = challenge_vendor(html, &result.final_url) {
            Some(AntiBotRs {
                vendor: vendor_opt(v),
                kind: "challenge",
                resolved: v == "cloudflare" && turnstile_token_present(html),
            })
        } else if result.status_code == 429 {
            // Last of the detectors, so it never shadows one that says more. 429 is the origin
            // refusing this client for now, and a page naming no vendor does not make that less
            // true: without this, a rate-limit page reads as an ordinary page whose text happens
            // to be empty. No vendor is claimed, because its wording is not evidence of one.
            Some(AntiBotRs {
                vendor: None,
                kind: "block",
                resolved: false,
            })
        } else {
            block_hit.map(|v| AntiBotRs {
                vendor: vendor_opt(v),
                kind: "block",
                resolved: true,
            })
        };
    }

    result.elapsed_s = (t0.elapsed().as_secs_f64() * 10000.0).round() / 10000.0;
    log::debug!(
        target: "onyxweb::engine",
        "[{url}] complete in {:.3}s (status={}, console_messages={})",
        result.elapsed_s,
        result.status_code,
        result.console_messages.len()
    );
    Ok(result)
}

/// How long a blank-page hop waits before concluding the tab is holding a navigation the previous
/// fetch abandoned. A healthy hop takes milliseconds, and concluding wrongly costs one extra blank
/// navigation rather than a failure, so this stays short: an abandoned navigation would otherwise
/// cost a whole second of the caller's budget before recovery starts. A page slow to leave, one
/// whose `pagehide` holds its thread, also passes it, so the clearing has no limit of its own.
const BLANK_GRACE: Duration = Duration::from_millis(250);

/// How many blank hops found the tab holding a navigation an earlier fetch left open, since the
/// process started. Each one is a fault, because a tab is to go back to the pool settled. A test
/// reads it before and after a fetch.
pub static CLEARED_NAVIGATIONS: AtomicU64 = AtomicU64::new(0);

/// Take the tab off whatever document it is on, and wait for the blank page to commit.
///
/// `about:blank` is normally reached with `Page.navigate`, and chromiumoxide runs one navigation
/// per tab at a time: a navigation an earlier fetch abandoned — its page came back at a lifecycle
/// event, a request never answered, or the fetch ran out of budget — holds that slot until its own
/// 30 s command timeout. A hop queued behind it makes a page that answers at once fail as
/// `timeout`, and a reset queued behind it fails too, which marks a healthy tab for recreation.
///
/// When the hop does not settle at once the tab is holding such a navigation, and clearing it
/// takes both steps: stopping the load settles one that never answered, and a blank page committed
/// from inside the document releases the slot where a `Page.navigate` cannot, because the queue is
/// what is blocked. The hop then runs. A tab with nothing outstanding never reaches this branch.
/// The clearing waits within the fetch's own budget. A page still leaving answers once it has
/// left. A tab that never clears runs that budget out, and is replaced.
async fn leave_for_blank(page: &Page) -> Result<()> {
    let hop = page.goto("about:blank");
    #[cfg(feature = "test-seams")]
    let hop = crate::seams::stall_who_ends(hop);
    match tokio::time::timeout(BLANK_GRACE, hop).await {
        Ok(Ok(_)) => Ok(()),
        Ok(Err(e)) => Err(OnyxError::from(e)),
        Err(_) => {
            CLEARED_NAVIGATIONS.fetch_add(1, Ordering::Relaxed);
            log::debug!(
                target: "onyxweb::engine",
                "blank hop queued behind an abandoned navigation; clearing it"
            );
            let _ = page.execute(StopLoadingParams::default()).await;
            let _ = page.evaluate("location.replace('about:blank')").await;
            page.goto("about:blank")
                .await
                .map(drop)
                .map_err(OnyxError::from)
        }
    }
}

/// Max time to wait for an anti-bot challenge interstitial to self-resolve.
///
/// Most resolve in a few hundred milliseconds. The headroom is for a gate that holds its own
/// control closed for a while before it can be pressed — ten seconds is a figure seen in the
/// wild — plus the navigation and load that follow, so this must exceed that delay by enough
/// to let the page arrive.
const CHALLENGE_MAX_WAIT_MS: u64 = 20_000;
/// Longest a bare page is watched for giving way to the page behind it.
const BARE_MAX_WATCH: Duration = Duration::from_secs(8);
/// Poll interval while waiting for a challenge to resolve.
const CHALLENGE_POLL_MS: u64 = 500;
/// How long a challenge gets to show something before it is taken as a wall.
///
/// A gate either offers a control to press or moves on its own; one that does neither is a
/// refusal dressed as a page (a rate limit, an interactive captcha), and waiting cannot pass it.
const WALL_PROBE_TIMEOUT: Duration = Duration::from_millis(2_000);

/// Whether `html` carries an interactive captcha: a widget a person must solve.
///
/// Waiting cannot pass one and neither can a press, so the bypass never waits on it — it reports
/// the challenge as it stands, which is the honest answer. Nothing here is vendor policy: it is
/// the same class of gate `AntiBot` reports as a challenge that is never auto-solvable.
fn is_interactive_captcha(html: &str) -> bool {
    let lower = html.to_ascii_lowercase();
    let widget = lower.contains("data-sitekey")
        || lower.contains("api2/anchor")
        || lower.contains("api2/bframe")
        || lower.contains("hcaptcha.com/captcha")
        // The rendered checkbox is cross-origin, so the top document only shows the loader and
        // its prompt; that pair is what the detector already reads as an interactive captcha.
        || lower.contains("g-recaptcha")
        || lower.contains("grecaptcha");
    let ask = lower.contains("i'm not a robot")
        || lower.contains("i\u{2019}m not a robot")
        || lower.contains("select all images")
        || lower.contains("recaptcha challenge");
    widget && ask
}

/// Anti-bot challenge/interstitial detector — a small "checking your browser /
/// verify you're human" page a WAF serves before the real one, which typically
/// self-reloads once its JS check passes.
///
/// A marker counts only on a page with no content of its own. Every marker also reaches real
/// pages: a widget guards a form, Imperva rewrites the pages it protects, and a page about WAFs
/// quotes them all. A check holds nothing else, so what the page shows decides, not its size.
///
/// ALTCHA's gate keeps the site's menu around it, so it is known by its form instead: one that
/// asks for the check and nothing more.
fn challenge_vendor(html: &str, url: &str) -> Option<&'static str> {
    if html.contains("<altcha-widget") && form_asks_only_for(html, "altcha-widget") {
        return Some("altcha");
    }
    marker_vendor(html).filter(|_| !has_content(html, url))
}

/// The vendor whose challenge marker `html` carries, `"unknown"` for a phrase that names none.
///
/// Extend the lists as vendors appear.
fn marker_vendor(html: &str) -> Option<&'static str> {
    let lower = html.to_ascii_lowercase();
    let has = |m: &str| lower.contains(m);
    let any = |ms: &[&str]| ms.iter().any(|m| lower.contains(m));

    // AWS WAF: the envelope vars persist on a SOLVED page, so only the live
    // proof-of-work loader proves the gate is still up.
    if any(&["gokuprops", "awswafcookiedomainlist"])
        && any(&["token.awswaf.com", "awswafintegration", "checkforcerefresh"])
    {
        return Some("aws");
    }

    // Google's waiting room ("Verifying your request"): a 200 with no WAF vendor and no captcha,
    // holding its own Continue control closed while it checks. Its wording is translated and
    // its element ids differ on every response, so it is known by its script: these three names
    // appear together in every capture of the gate and in no capture of a results page. None
    // of them means anything alone — a `continueBtn` is on checkout pages everywhere.
    if has("continuebtn") && has("delaymillis") && has("targeturl") {
        return Some("google");
    }

    // Interstitial-exclusive: absent from the pages a WAF protects.
    const STRONG_MARKERS: &[(&str, &str)] = &[
        ("akamai", "sec-if-cpt-container"),
        ("akamai", "sec-cpt-if"),
        ("akamai", "/_sec/cp_challenge"),
        ("akamai", "scf-akamai"),
        ("cloudflare", "cf-browser-verification"),
        ("cloudflare", "cf_chl_"), // window._cf_chl_opt, cf_chl_opt, ...
        ("datadome", "captcha-delivery.com"),
        ("datadome", "ddcaptchaencoded"),
        ("imperva", "incapsula incident"),
        ("anubis", "<script id=\"anubis_challenge\""),
    ];
    if let Some((vendor, _)) = STRONG_MARKERS.iter().find(|(_, m)| lower.contains(m)) {
        return Some(vendor);
    }

    // Akamai's sensor bundle loads on every Akamai-fronted page, so `akam/13`
    // counts only alongside a challenge-specific co-signal.
    if has("akam/13")
        && any(&[
            "sensor_data",
            "bm-verify",
            "sec-if-cpt-container",
            "sec-cpt-if",
        ])
    {
        return Some("akamai");
    }
    if has("_abck") {
        return Some("akamai");
    }
    // PerimeterX before the generic captcha rules so attribution wins.
    if any(&[
        "press &amp; hold",
        "press & hold",
        "press and hold",
        "px-captcha",
    ]) {
        return Some("perimeterx");
    }
    if has("pardon our interruption") {
        return Some("imperva");
    }
    if any(&["_kpsdk", "ips.js"]) {
        return Some("kasada");
    }

    const WEAK_MARKERS: &[(&str, &str)] = &[
        ("cloudflare", "turnstile"),
        ("imperva", "_incapsula_resource"),
        ("imperva", "/_incapsula"),
    ];
    if let Some((vendor, _)) = WEAK_MARKERS.iter().find(|(_, m)| lower.contains(m)) {
        return Some(vendor);
    }

    // Invisible reCAPTCHA v3 ships on ordinary pages — its badge, response
    // textarea and gstatic script are not a gate. A rendered widget carries
    // `data-sitekey`, and an interactive one loads an anchor/bframe iframe.
    let interactive = has("data-sitekey")
        || any(&[
            "api2/anchor",
            "api2/bframe",
            "hcaptcha.com/captcha",
            "i'm not a robot",
            "i\u{2019}m not a robot",
            "select all images",
            "recaptcha challenge",
        ]);
    if interactive && any(&["g-recaptcha", "grecaptcha"]) {
        return Some("recaptcha");
    }
    if interactive && any(&["h-captcha", "hcaptcha"]) {
        return Some("hcaptcha");
    }

    const CHALLENGE_PHRASES: &[&str] = &[
        "checking your browser",
        "checking if the site connection is secure",
        "just a moment",
        "please wait while we",
        "verify you are human",
        "verifying you are human",
        "are you human",
        "enable javascript and cookies to continue",
        "attention required",
        "ddos protection by",
        "one moment please",
    ];
    if CHALLENGE_PHRASES.iter().any(|p| lower.contains(p)) {
        return Some("unknown");
    }
    None
}

/// Press a control the challenge held closed and has now opened, if there is one.
///
/// A waiting room that gates the real page on a click keeps that control closed until its own
/// check finishes, and never navigates by itself: waiting alone cannot pass it, and a click that
/// comes early does nothing. Being held closed and then opened by the page is also what tells
/// the gate's control from everything else on it, whatever the vendor and whatever language it
/// is labelled in. `held` remembers the controls seen closed, by position among the page's
/// controls, and only one of those is ever pressed — a control the page never held is not the
/// gate's, and is left alone.
///
/// The control is marked only for the moment of the click, which goes through the same trusted
/// path the actions use, so nothing of this is left in the page that gets captured.
///
/// Best effort by design: a challenge with no such control is left to the wait.
async fn press_opened_control(page: &chromiumoxide::Page, held: &mut Vec<u32>) -> bool {
    // Returns `[opened, ...closed]`: whether a held control is now open and has been marked,
    // then the positions of the controls closed at this moment.
    const FIND: &str = r#"(held) => {
        const controls = [...document.querySelectorAll(
            'button, [role=button], input[type=submit], input[type=button]')];
        const shut = (el) => el.disabled === true || el.hasAttribute('disabled')
            || el.getAttribute('aria-disabled') === 'true';
        let opened = 0;
        for (const i of held) {
            const el = controls[i];
            if (!el || shut(el)) continue;
            const box = el.getBoundingClientRect();
            if (box.width < 4 || box.height < 4) continue;  // nothing a mouse could land on
            const style = getComputedStyle(el);
            if (style.visibility === 'hidden' || style.display === 'none') continue;
            if (style.pointerEvents === 'none') continue;
            el.setAttribute('data-onyxweb-heal', '');
            opened = 1;
            break;
        }
        const closed = [];
        controls.forEach((el, i) => { if (shut(el)) closed.push(i); });
        return [opened, ...closed];
    }"#;
    const CLEAR: &str = "(() => { const el = document.querySelector('[data-onyxweb-heal]'); \
                         if (el) el.removeAttribute('data-onyxweb-heal'); })()";

    let seen = page
        .evaluate(format!("({FIND})({held:?})"))
        .await
        .ok()
        .and_then(|value| value.into_value::<Vec<u32>>().ok())
        .unwrap_or_default();
    let Some((&opened, closed)) = seen.split_first() else {
        return false;
    };
    for position in closed {
        if !held.contains(position) {
            held.push(*position);
        }
    }
    if opened == 0 {
        return false;
    }
    let clicked = click_if_present(page, "[data-onyxweb-heal]").await;
    let _ = page.evaluate(CLEAR).await;
    clicked
}

/// Click `selector` through the same trusted path the actions use; `false` when the page has no
/// such element. A challenge's control is a hint, never a requirement.
async fn click_if_present(page: &chromiumoxide::Page, selector: &str) -> bool {
    match page.find_element(selector).await {
        Ok(element) => element.click().await.is_ok(),
        Err(_) => false,
    }
}

/// Serialize the document, optionally reaching past `outerHTML`'s blind spots.
///
/// - shadow roots: `outerHTML` never emits them; `getHTML` does, but only for
///   roots created `serializable` (the pool's init script guarantees that).
/// - same-origin iframes: a separate document, so never in the parent's HTML.
///   Stashed as `<iframe>` fallback children for the serialize, then restored.
///
/// Falls back to `page.content()` if the evaluate yields no string.
async fn capture_html(
    page: &chromiumoxide::Page,
    deep_shadow: bool,
    frames: bool,
) -> Result<String> {
    let js = format!(
        r#"
    (() => {{
      const restore = [];
      if ({frames}) {{
        for (const f of document.querySelectorAll('iframe')) {{
          try {{
            const doc = f.contentDocument;
            if (!doc) continue;
            restore.push([f, f.innerHTML]);
            f.innerHTML = doc.documentElement.outerHTML;
          }} catch (e) {{ /* cross-origin: unreadable, leave as-is */ }}
        }}
      }}
      const de = document.documentElement;
      const dt = document.doctype ? '<!DOCTYPE ' + document.doctype.name + '>\n' : '';
      const html = dt + (({deep_shadow}) && typeof de.getHTML === 'function'
        ? de.getHTML({{ serializableShadowRoots: true }})
        : de.outerHTML);
      for (const [f, prev] of restore) f.innerHTML = prev;
      return html;
    }})()
    "#
    );
    let res = page.evaluate(js.as_str()).await?;
    match res.value().and_then(|v| v.as_str().map(str::to_string)) {
        Some(html) => Ok(html),
        None => page.content().await.map_err(OnyxError::from),
    }
}

/// How many times one capture follows a page that replaces itself while it is read. A page that
/// keeps replacing itself is read as it stands after this many, rather than chased.
const MAX_DOCUMENT_REPLACEMENTS: u32 = 3;

/// Longest a capture waits for a document that replaced the page to finish loading. The fetch's
/// own timeout still bounds the whole capture.
const REPLACEMENT_SETTLE_MAX: Duration = Duration::from_secs(10);

/// Waits for the document that replaced the page to finish loading, by asking it. A navigation
/// the page started itself is not one the driver tracks, so its own wait returns at once; until
/// the new document's context exists, the question fails and is asked again.
async fn settle_replacement(page: &chromiumoxide::Page) {
    let deadline = Instant::now() + REPLACEMENT_SETTLE_MAX;
    while Instant::now() < deadline {
        tokio::time::sleep(Duration::from_millis(CHALLENGE_POLL_MS / 10)).await;
        if is_loaded(page).await {
            return;
        }
    }
}

/// When the tab's document was made, by the page's own clock; `None` while 1 gives way to the
/// next. 2 documents in a tab never share it.
async fn document_born(page: &chromiumoxide::Page) -> Option<f64> {
    let born = page.evaluate("performance.timeOrigin").await.ok()?;
    born.into_value().ok()
}

/// Whether the tab's document has finished loading; `false` while 1 gives way to the next.
async fn is_loaded(page: &chromiumoxide::Page) -> bool {
    page.evaluate("document.readyState")
        .await
        .ok()
        .and_then(|v| v.into_value::<String>().ok())
        .is_some_and(|state| state == "complete")
}

/// Whether a read failed because the document it targeted was replaced under it: the page
/// navigated, so its JavaScript context is gone. Chrome words it 3 ways, by the moment the
/// navigation lands: before the call, during it, or as it answers.
fn document_replaced(e: &OnyxError) -> bool {
    let msg = e.to_string();
    msg.contains("Cannot find context with specified id")
        || msg.contains("Execution context was destroyed")
        || msg.contains("Inspected target navigated or closed")
}

/// True when Turnstile has issued a token — the challenge passed. The token lands
/// in a light-DOM `input[name=cf-turnstile-response]` (empty until then), so this
/// needs no shadow-root access.
fn turnstile_token_present(html: &str) -> bool {
    const FIELD: &str = "cf-turnstile-response";
    let lower = html.to_ascii_lowercase();
    let mut from = 0;
    while let Some(hit) = lower[from..].find(FIELD) {
        let at = from + hit;
        let tag_start = lower[..at].rfind('<').unwrap_or(0);
        let tag_end = lower[at..].find('>').map_or(lower.len(), |e| at + e);
        if let Some(v) = lower[tag_start..tag_end].find("value=") {
            let rest = &lower[tag_start + v + "value=".len()..tag_end];
            let value = match rest.chars().next() {
                Some(q @ ('"' | '\'')) => rest[1..].split(q).next().unwrap_or(""),
                _ => rest.split_whitespace().next().unwrap_or(""),
            };
            if !value.is_empty() {
                return true;
            }
        }
        from = tag_end.max(at + 1);
    }
    false
}

/// Response-header / status WAF signals — preferred over body matching for
/// header-emitting vendors (precise, no false positives on real pages). Returns
/// `(vendor, kind)`. Checked before `block_vendor` so a challenge served with a
/// 403/429 isn't mislabeled a hard block.
fn header_signal(out: &CaptureOutput) -> Option<(&'static str, &'static str)> {
    let header = |name: &str| -> Option<String> {
        out.headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.to_ascii_lowercase())
    };
    // Cloudflare: `cf-mitigated` is present only on a challenge response (CF docs).
    if header("cf-mitigated").is_some_and(|v| v.contains("challenge")) {
        return Some(("cloudflare", "challenge"));
    }
    // AWS WAF: `x-amzn-waf-action` = challenge (202, silent auto-solve) or captcha
    // (405, interactive). Both are challenges; `resolved` reflects whether we
    // cleared it. The `aws-waf-token` cookie leaks onto passed pages — not used.
    if let Some(action) = header("x-amzn-waf-action")
        && (action.contains("challenge") || action.contains("captcha"))
    {
        return Some(("aws", "challenge"));
    }
    // Kasada: `x-kpsdk-ct` on a hard block (silent PoW, no interstitial). A recon
    // signal only — not defeatable CDP-only.
    // Kasada also serves 200 shells; match the whole x-kpsdk-* family.
    if out
        .headers
        .iter()
        .any(|(k, _)| k.to_ascii_lowercase().starts_with("x-kpsdk"))
    {
        let kind = if matches!(out.status_code, 403 | 429 | 498) {
            "block"
        } else {
            "challenge"
        };
        return Some(("kasada", kind));
    }
    // Vendor-attributing headers: precise, and they fire where a generic
    // `Server` header would leave the vendor unknown.
    for (name, vendor) in [
        ("x-datadome", "datadome"),
        ("x-perimeterx-id", "perimeterx"),
        ("x-iinfo", "imperva"),
        ("x-akamai-transformed", "akamai"),
    ] {
        if header(name).is_some() && matches!(out.status_code, 403 | 429 | 498 | 503) {
            return Some((vendor, "block"));
        }
    }
    None
}

/// Anti-bot HARD block — a 403/429 with a WAF signature (server header or body),
/// vendor-agnostic; returns the vendor (`"unknown"` if only the body matched).
/// Distinct from a challenge interstitial (a 200 that self-resolves): a hard
/// block won't clear on its own, so bypass_anti_bot sheds the flagged cookies
/// and retries once. A plain 403 with no WAF signature is left alone.
fn block_vendor(out: &CaptureOutput) -> Option<&'static str> {
    // 403/429 are the usual WAF block codes; Fastly / Signal Sciences defaults
    // to 406. A signature is still required, so a plain 406 isn't flagged.
    if !matches!(out.status_code, 403 | 429 | 406 | 498) {
        return None;
    }
    // Join ALL `Server` header values — a CDN/proxy in front of the origin can
    // add its own, so the WAF's may not be the first.
    let server = out
        .headers
        .iter()
        .filter(|(k, _)| k.eq_ignore_ascii_case("server"))
        .map(|(_, v)| v.to_ascii_lowercase())
        .collect::<Vec<_>>()
        .join(" ");
    for vendor in ["akamai", "cloudflare", "imperva", "incapsula", "datadome"] {
        if server.contains(vendor) {
            return Some(if vendor == "incapsula" {
                "imperva"
            } else {
                vendor
            });
        }
    }
    let body = out.html.as_deref().unwrap_or_default().to_ascii_lowercase();
    let body_waf = [
        "access denied",
        "attention required",
        "you have been blocked",
        "incapsula incident",
        "reference #",
    ]
    .iter()
    .any(|p| body.contains(p));
    body_waf.then_some("unknown")
}

/// `"unknown"` (generic match, no identifiable vendor) → `None`; else the vendor.
fn vendor_opt(vendor: &str) -> Option<String> {
    (vendor != "unknown").then(|| vendor.to_string())
}

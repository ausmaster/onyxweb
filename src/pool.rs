//! Pre-warmed pool of chromium pages — pre-created at Client launch with base
//! config + listeners applied once. Each fetch navigates an existing page and
//! returns it to the pool, avoiding the ~50-150ms per-URL new_page tax.

use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Duration;

use chromiumoxide::auth::Credentials;
use chromiumoxide::cdp::browser_protocol::browser::BrowserContextId;
use chromiumoxide::cdp::browser_protocol::emulation::{
    MediaFeature, SetDeviceMetricsOverrideParams, SetEmulatedMediaParams,
    SetGeolocationOverrideParams, SetLocaleOverrideParams, SetScriptExecutionDisabledParams,
    SetTimezoneOverrideParams, UserAgentBrandVersion, UserAgentMetadata,
};
// EmulateNetworkConditionsParams is deprecated upstream in chromiumoxide
// 0.9 (CDP renamed it). The replacement isn't yet exported; allow the
// deprecation until the upstream type lands.
#[allow(deprecated)]
use chromiumoxide::cdp::browser_protocol::network::EmulateNetworkConditionsParams;
use chromiumoxide::cdp::browser_protocol::network::{
    BlockPattern, DeleteCookiesParams, Headers, SetBlockedUrLsParams, SetCacheDisabledParams,
    SetExtraHttpHeadersParams, SetUserAgentOverrideParams,
};
use chromiumoxide::cdp::browser_protocol::page::{
    AddScriptToEvaluateOnNewDocumentParams, EventFrameNavigated, EventNavigatedWithinDocument,
};
use chromiumoxide::cdp::browser_protocol::target::{
    CreateBrowserContextParams, CreateTargetParams,
};
use chromiumoxide::{Browser, Page};
use futures::StreamExt;
use parking_lot::{Mutex, RwLock};
use tokio::sync::{OwnedSemaphorePermit, RwLock as BrowserLock, Semaphore, mpsc, oneshot};

use crate::config::{CaptureConsoleLevel, ClientConfigRs, UserAgentMetadataRs};
use crate::error::{OnyxError, Result};
use crate::result::ConsoleMessageRs;

/// Name of the isolated JS world used for ``scripts.isolated_world``
/// registrations. Page JS cannot read or tamper with globals defined here.
const DEFAULT_ISOLATED_WORLD_NAME: &str = "util";

/// Added to the viewport height for `screen.height`, approximating a real
/// desktop's title bar + tabs + toolbar (Linux Chrome, roughly).
const SCREEN_CHROME_PADDING_PX: i64 = 74;

/// Forces `attachShadow` open + serializable so shadow content is walkable and
/// `getHTML()` will serialize it. `serializable` is the load-bearing half —
/// without it `getHTML({serializableShadowRoots:true})` still omits the subtree.
const OPEN_SHADOW_ROOTS_JS: &str = r#"
(() => {
  const orig = Element.prototype.attachShadow;
  Element.prototype.attachShadow = function (init) {
    return orig.call(this, Object.assign({}, init, { mode: 'open', serializable: true }));
  };
})();
"#;

/// Build a `Vec<BlockPattern>` for `Network.setBlockedURLs` from a slice of
/// URL pattern strings. URLPattern syntax (`*://*.doubleclick.net/*`),
/// case-sensitive matching enabled.
pub(crate) fn block_patterns(urls: &[String]) -> Vec<BlockPattern> {
    urls.iter()
        .map(|p| BlockPattern::new(p.clone(), true))
        .collect()
}

/// Split a proxy URL into a credential-free `scheme://host[:port]` (Chrome
/// ignores creds in the proxy string) and optional percent-decoded
/// `(user, pass)` for `page.authenticate`. No `@` → returned verbatim, no creds.
pub(crate) fn split_proxy(proxy: &str) -> (String, Option<(String, String)>) {
    if !proxy.contains('@') {
        return (proxy.to_string(), None);
    }
    let Ok(u) = url::Url::parse(proxy) else {
        return (proxy.to_string(), None);
    };
    if u.username().is_empty() {
        return (proxy.to_string(), None);
    }
    let decode = |s: &str| {
        percent_encoding::percent_decode_str(s)
            .decode_utf8_lossy()
            .into_owned()
    };
    let host = u.host_str().unwrap_or_default();
    let clean = match u.port() {
        Some(p) => format!("{}://{host}:{p}", u.scheme()),
        None => format!("{}://{host}", u.scheme()),
    };
    (
        clean,
        Some((decode(u.username()), decode(u.password().unwrap_or("")))),
    )
}

/// Anti-bot cookie names (the "bot verdict" carriers) that self-heal drops
/// before a retry, keeping all other cookies. Covers Akamai (`_abck`, `bm_*`,
/// `ak_bmsc`), PerimeterX (`_px*`), DataDome, Cloudflare.
fn is_antibot_cookie(name: &str) -> bool {
    let n = name.to_ascii_lowercase();
    n.starts_with("bm_")
        || n.starts_with("_px")
        || matches!(
            n.as_str(),
            "_abck" | "ak_bmsc" | "datadome" | "cf_clearance" | "__cf_bm"
        )
}

/// Snapshot of the main-document HTTP response. Status + metadata + cert come
/// from `Network.responseReceived`; the full headers (incl. Set-Cookie) come
/// from `Network.responseReceivedExtraInfo`, merged in by matching
/// `(request_id, status)`. Everything onyxweb surfaces as
/// `RenderResult.metadata` / `.headers` derives from here.
#[derive(Clone, Debug, Default)]
pub struct MainResponseRs {
    pub status: u16,
    pub status_text: String,
    pub mime_type: String,
    /// Negotiated protocol, e.g. `"http/1.1"`, `"h2"`, `"h3"`. Empty when the
    /// browser didn't report one (data: URLs, some cached responses).
    pub protocol: String,
    pub remote_ip: Option<String>,
    pub remote_port: Option<u16>,
    /// CDP request id — correlates `responseReceived` with its `extraInfo`.
    pub request_id: String,
    /// Response headers as (name, value) pairs (duplicates preserved). From
    /// `responseReceivedExtraInfo` when available (includes Set-Cookie);
    /// otherwise the parsed `responseReceived.response.headers` (no Set-Cookie).
    pub headers: Vec<(String, String)>,
    /// TLS certificate info (from `securityDetails`). `None` for plain HTTP.
    pub cert_info: Option<CertInfoRs>,
}

/// One redirect hop on the way to the final main-document response, captured
/// from `Network.requestWillBeSent`'s `redirectResponse`. Mirrors blasthttp's
/// `RedirectHop`.
#[derive(Clone, Debug)]
pub struct RedirectHopRs {
    pub url: String,
    pub status: u16,
    pub remote_ip: Option<String>,
}

/// TLS certificate info from the final response's `securityDetails`. `valid_*`
/// are epoch seconds (Python formats them to ISO 8601). Mirrors blasthttp's
/// `CertInfo`. `None` for plain HTTP.
#[derive(Clone, Debug)]
pub struct CertInfoRs {
    pub common_name: String,
    pub sans: Vec<String>,
    pub issuer: String,
    pub valid_from: f64,
    pub valid_to: f64,
}

/// Staged `responseReceivedExtraInfo` payload, held until the matching
/// `responseReceived` arrives (the two events fire in either order).
#[derive(Clone, Debug, Default)]
struct ExtraInfoRs {
    headers: Vec<(String, String)>,
}

/// Per-tab response tracking, guarded by one mutex so the document recorder and `acquire`
/// can never race on lock ordering.
#[derive(Default)]
pub struct ResponseState {
    /// Current fetch's main-doc response (None until headers arrive).
    main: Option<MainResponseRs>,
    /// Prior completed fetch's response — same-doc navs (no new HTTP response)
    /// fall back to this.
    prev: Option<MainResponseRs>,
    /// extraInfo received before its `responseReceived`, keyed by
    /// `(request_id, status)`. Redirect hops reuse the request id, so status is
    /// part of the key — otherwise a 301 hop's headers could wrongly bind to
    /// the final response.
    pending_extra: HashMap<(String, u16), ExtraInfoRs>,
    /// Main-document redirect hops for the current fetch, in order.
    redirects: Vec<RedirectHopRs>,
    /// The status of the last main-document response this fetch saw, from
    /// `responseReceivedExtraInfo` — which arrives even when Chrome then aborts the load over
    /// an empty-bodied error, where `responseReceived` never fires. Read only when a failure
    /// is that abort, so an ordinary fetch's status here is never mistaken for a cause.
    main_doc_status: Option<u16>,
    /// Frame id per in-flight Document request. `responseReceivedExtraInfo` carries no frame, so
    /// this is how the main document's status is told from a subframe's.
    doc_frames: HashMap<String, String>,
}

/// Convert a CDP `Headers` (JSON object) into (name, value) pairs. CDP joins
/// duplicate headers (e.g. multiple Set-Cookie) into one key with values
/// concatenated by `\n`; we split them back into one pair per occurrence so
/// `raw_headers` renders one line each — matching blasthttp's shape.
/// Non-string values (rare) are stringified.
fn headers_to_vec(h: &Headers) -> Vec<(String, String)> {
    let Ok(serde_json::Value::Object(map)) = serde_json::to_value(h) else {
        return Vec::new();
    };
    let mut out = Vec::with_capacity(map.len());
    for (k, v) in map {
        let val = match v {
            serde_json::Value::String(s) => s,
            other => other.to_string(),
        };
        for part in val.split('\n') {
            out.push((k.clone(), part.to_string()));
        }
    }
    out
}

/// One pooled page + its persistent console-message and main-doc-status
/// collectors. Console messages flow in from ``Runtime.consoleAPICalled`` and
/// ``Runtime.exceptionThrown`` listeners spawned at page creation; drained
/// per-fetch by `engine::capture_page`.
pub struct PooledPage {
    pub page: Page,
    /// This tab's isolated browser context (own cookie jar + storage). Target of
    /// context-scoped cookie/storage clears.
    pub browser_context_id: BrowserContextId,
    pub console_messages: Arc<Mutex<Vec<ConsoleMessageRs>>>,
    /// One per task that records Chrome's events for this tab. A request sent here is answered
    /// once that task has taken in every event already sent to it.
    pub recorders: Vec<mpsc::UnboundedSender<oneshot::Sender<()>>>,
    /// Main-doc response tracking (current + previous response, staged
    /// extraInfo). Populated by the `responseReceived` /
    /// `responseReceivedExtraInfo` listeners; see `ResponseState`.
    pub response: Arc<Mutex<ResponseState>>,
    /// Latest URL the tab is at — updated by long-lived listeners on
    /// `Page.frameNavigated` (full nav) and `Page.navigatedWithinDocument`
    /// (same-doc nav). Used by `engine::capture_page` to detect when a
    /// requested fetch is a same-document navigation, which needs a different
    /// code path than `Page.navigate` (chromiumoxide's command future hangs
    /// for hash-only URLs after a previous nav on the same tab).
    pub current_url: Arc<Mutex<Option<String>>>,
    /// Set when a fetch wedged or killed this tab; `acquire()` recreates it.
    pub poisoned: AtomicBool,
    /// Config generation this tab was created at; a stale value triggers
    /// recreation on `acquire()` so a runtime config change takes effect.
    pub generation: u64,
    /// True when the proxy has credentials, so chromiumoxide owns the tab's Fetch
    /// domain for auth — engine must not enable/disable its own Fetch here.
    pub auth_fetch_active: bool,
}

impl PooledPage {
    /// Start a fetch on this tab: drop what the previous fetch staged and roll the response record
    /// over.
    ///
    /// Called whenever a tab begins serving a fetch, whether the pool just handed it out or a
    /// session is holding it. Snapshot the previous response before clearing — same-doc navs (no
    /// new HTTP response) propagate the prior document's metadata. Only shift into `prev` if `main`
    /// was actually populated by the prior fetch; otherwise keep the existing prev so chains of
    /// same-doc navs (each leaving `main` unset) all see the document's original response.
    /// `pending_extra` is always cleared — it's per-fetch staging.
    pub fn start_fetch(&self) {
        let mut rs = self.response.lock();
        if rs.main.is_some() {
            rs.prev = rs.main.take();
        }
        rs.pending_extra.clear();
        rs.doc_frames.clear();
        rs.redirects.clear();
        rs.main_doc_status = None;
    }
}

/// Pool sized to the Client's `concurrency`. `acquire()` returns page + permit
/// together; excess callers queue on the semaphore.
pub struct PagePool {
    /// For per-tab context create/dispose + context-scoped cookie clears.
    browser: Arc<BrowserLock<Browser>>,
    /// One slot per permit; `None` is a tab that failed to recreate and is retried on acquire.
    pages: Mutex<Vec<Option<PooledPage>>>,
    sem: Arc<Semaphore>,
    /// Live config, shared with the Client, read when a tab is (re)created so
    /// runtime changes apply to fresh tabs.
    config: Arc<RwLock<ClientConfigRs>>,
    /// Bumped on every config change; tabs created at an older generation are
    /// recreated on acquire.
    generation: AtomicU64,
    /// To the task that drives Chrome's connection. A request sent here is answered once every
    /// event that task has read is handed to its listeners.
    driver: mpsc::UnboundedSender<oneshot::Sender<()>>,
    #[allow(dead_code)]
    size: usize,
}

impl PagePool {
    /// Create `size` pages in parallel, each with base config applied and
    /// console/exception listeners wired up.
    pub async fn new(
        browser: Arc<BrowserLock<Browser>>,
        size: usize,
        config: Arc<RwLock<ClientConfigRs>>,
        driver: mpsc::UnboundedSender<oneshot::Sender<()>>,
    ) -> Result<Arc<Self>> {
        let t0 = std::time::Instant::now();
        log::info!(target: "onyxweb::pool", "creating pool of {size} pages");
        let base = config.read().clone();
        let futs = (0..size).map(|_| create_pooled_page(&browser, &base, 0, None));
        let created: Vec<PooledPage> = futures::future::try_join_all(futs).await?;
        log::info!(
            target: "onyxweb::pool",
            "pool of {size} pages ready in {:?}",
            t0.elapsed()
        );
        Ok(Arc::new(Self {
            browser,
            pages: Mutex::new(created.into_iter().map(Some).collect()),
            sem: Arc::new(Semaphore::new(size)),
            config,
            generation: AtomicU64::new(0),
            driver,
            size,
        }))
    }

    /// Signal that the client config changed; tabs recreate with the live
    /// config on their next acquire.
    pub fn bump_generation(&self) {
        self.generation.fetch_add(1, Ordering::Release);
        log::debug!(target: "onyxweb::pool", "config generation bumped; tabs recreate on next acquire");
    }

    #[allow(dead_code)]
    pub fn size(&self) -> usize {
        self.size
    }

    /// Acquire a page, waiting on the semaphore while the pool is saturated: as long as it
    /// takes for `None`, else at most `wait`.
    pub async fn acquire(self: &Arc<Self>, wait: Option<Duration>) -> Result<PageGuard> {
        let t0 = std::time::Instant::now();
        let queued = self.sem.clone().acquire_owned();
        let permit =
            match wait {
                None => queued.await,
                Some(limit) => tokio::time::timeout(limit, queued).await.map_err(|_| {
                    OnyxError::QueueTimeout {
                        timeout_ms: limit.as_millis() as u64,
                    }
                })?,
            }
            .map_err(|e| OnyxError::Internal(format!("pool sem: {e}")))?;
        let slot = self
            .pages
            .lock()
            .pop()
            .expect("semaphore permitted but pool is empty");
        let generation = self.generation.load(Ordering::Acquire);
        let guard = match slot {
            Some(p) if !p.poisoned.load(Ordering::Acquire) && p.generation == generation => {
                PageGuard {
                    page: Some(p),
                    pool: self.clone(),
                    _permit: permit,
                }
            }
            stale => self.recreate(stale, generation, permit).await?,
        };
        guard.start_fetch();
        log::trace!(
            target: "onyxweb::pool",
            "acquired page (waited {:?}, pool available={})",
            t0.elapsed(),
            self.sem.available_permits()
        );
        Ok(guard)
    }

    /// Makes a slot's tab again in a task of its own, which keeps the slot and its permit in a
    /// guard. The task sends that guard to the caller. A caller cut before it reads the guard
    /// drops it, and the guard gives the tab back to the pool.
    async fn recreate(
        self: &Arc<Self>,
        stale: Option<PooledPage>,
        generation: u64,
        permit: OwnedSemaphorePermit,
    ) -> Result<PageGuard> {
        let (made, taken) = oneshot::channel();
        let pool = self.clone();
        tokio::spawn(async move {
            // Empty, the guard gives its slot back empty, so a failed remake leaves no permit
            // without a slot.
            let mut guard = PageGuard {
                page: None,
                pool: pool.clone(),
                _permit: permit,
            };
            match pool.remake(stale, generation).await {
                Ok(p) => {
                    guard.page = Some(p);
                    if made.send(Ok(guard)).is_ok() {
                        #[cfg(feature = "test-seams")]
                        crate::seams::handover_sent();
                    }
                }
                Err(e) => {
                    drop(guard);
                    let _ = made.send(Err(e));
                }
            }
        });
        #[cfg(feature = "test-seams")]
        crate::seams::hold_if_asked().await;
        taken
            .await
            .map_err(|e| OnyxError::Internal(format!("tab recreate: {e}")))?
    }

    /// Close a slot's old tab, if it has one, and make the one that replaces it.
    async fn remake(&self, stale: Option<PooledPage>, generation: u64) -> Result<PooledPage> {
        log::debug!(target: "onyxweb::pool", "recreating pooled tab (missing, poisoned or stale config)");
        // Two reasons to replace a tab, and they differ. A poisoned page is a wedged
        // renderer: the tab's browser context is still good, and its storage is what a
        // session's state lives in, so the new page goes into the same one. A stale config
        // may have changed what the context is made of — the proxy is per-context — so that
        // context is disposed with it.
        let mut keep = None;
        if let Some(p) = stale {
            let _ = tokio::time::timeout(CLOSE_WAIT, p.page.close()).await;
            if p.generation == generation {
                keep = Some(p.browser_context_id);
            } else {
                let _ = self
                    .browser
                    .read()
                    .await
                    .dispose_browser_context(p.browser_context_id)
                    .await;
            }
        }
        let base = self.config.read().clone();
        create_pooled_page(&self.browser, &base, generation, keep).await
    }

    fn return_slot(&self, slot: Option<PooledPage>) {
        self.pages.lock().push(slot);
        log::trace!(target: "onyxweb::pool", "slot returned to pool");
    }

    /// Close every page in the pool. Call before dropping the Browser so we
    /// don't leak CDP targets.
    pub async fn close_all(&self) {
        let pages = std::mem::take(&mut *self.pages.lock());
        log::debug!(target: "onyxweb::pool", "closing {} pooled pages", pages.len());
        for p in pages.into_iter().flatten() {
            let _ = p.page.close().await;
            // Disposing the context frees its cookie jar + storage partition.
            let _ = self
                .browser
                .read()
                .await
                .dispose_browser_context(p.browser_context_id)
                .await;
        }
    }
}

/// Longest a tab's close is waited for. A healthy close takes milliseconds; a tab that does
/// not answer is left to the browser's own shutdown.
const CLOSE_WAIT: Duration = Duration::from_secs(5);

/// Held by a fetch while it changes its tab. A fetch cut by its caller drops it before
/// `settled`, as does an error before the fetch's undo, or an undo that failed. It then marks
/// the tab for replacement, so no later fetch is handed it, and asks the browser to close it.
pub struct Unsettled<'a>(Option<&'a PageGuard>);

impl Unsettled<'_> {
    /// The fetch undid what it set, so the tab goes back as it is.
    pub fn settled(mut self) {
        self.0 = None;
    }
}

impl Drop for Unsettled<'_> {
    fn drop(&mut self) {
        if let Some(guard) = self.0 {
            guard.mark_poisoned();
            let page = guard.page().clone();
            crate::runtime::shared().spawn(async move {
                let _ = tokio::time::timeout(CLOSE_WAIT, page.close()).await;
            });
        }
    }
}

/// RAII handle to a pooled page. Drops → page goes back to pool.
pub struct PageGuard {
    page: Option<PooledPage>,
    pool: Arc<PagePool>,
    _permit: OwnedSemaphorePermit,
}

impl PageGuard {
    pub fn page(&self) -> &Page {
        &self.page.as_ref().expect("guard drained").page
    }

    /// Start a fetch on this tab: drop what the previous fetch staged, exactly as handing the tab
    /// out from the pool does. A session holds its tab across fetches, so it must do this itself or
    /// a fetch's status and redirects would be read again as the next fetch's own.
    pub fn start_fetch(&self) {
        self.page.as_ref().expect("guard drained").start_fetch();
    }

    /// Start changing this tab: until `settled` is called, the tab is replaced, not reused.
    pub fn unsettled(&self) -> Unsettled<'_> {
        Unsettled(Some(self))
    }

    /// Flag this tab as unusable so `acquire()` recreates it before reuse.
    pub fn mark_poisoned(&self) {
        self.page
            .as_ref()
            .expect("guard drained")
            .poisoned
            .store(true, Ordering::Release);
    }

    /// Whether this tab has been flagged unusable, so what it holds is about to be thrown away.
    /// A guard whose remake panicked holds no tab, and counts as one to make again.
    pub fn is_poisoned(&self) -> bool {
        self.page
            .as_ref()
            .is_none_or(|p| p.poisoned.load(Ordering::Acquire))
    }

    /// Make this guard's tab again, in its browser context, keeping the guard's slot and permit.
    pub async fn remake(&mut self) -> Result<()> {
        let generation = self.pool.generation.load(Ordering::Acquire);
        let stale = self.page.take();
        self.page = Some(self.pool.remake(stale, generation).await?);
        Ok(())
    }

    /// True when chromiumoxide owns this tab's Fetch domain for proxy auth;
    /// engine must not enable/disable its own Fetch (would break auth).
    pub fn auth_fetch_active(&self) -> bool {
        self.page.as_ref().expect("guard drained").auth_fetch_active
    }

    pub fn console_messages(&self) -> Arc<Mutex<Vec<ConsoleMessageRs>>> {
        self.page
            .as_ref()
            .expect("guard drained")
            .console_messages
            .clone()
    }

    /// Wait until this tab's recorders have taken in every event Chrome sent before this call.
    ///
    /// An event passes 2 tasks: the driver hands it to a recorder's queue, and the recorder takes
    /// it in. A page that has loaded may still have records on the way: its last console lines, or
    /// the failure or status of its document. A read made before they are taken in would miss
    /// them, and a clear would let them land after it. So the driver is asked first.
    async fn take_in(&self) {
        #[cfg(feature = "test-seams")]
        crate::seams::taken_in();
        let recorders = &self.page.as_ref().expect("guard drained").recorders;
        for task in std::iter::once(&self.pool.driver).chain(recorders) {
            let (done, taken) = oneshot::channel();
            if task.send(done).is_ok() {
                let _ = taken.await;
            }
        }
    }

    /// Take this fetch's console lines, once every queued line is taken in.
    pub async fn take_console(&self) -> Vec<ConsoleMessageRs> {
        self.take_in().await;
        std::mem::take(&mut *self.console_messages().lock())
    }

    /// Drop every console line, once every queued line is taken in, so none lands after.
    pub async fn clear_console(&self) {
        self.take_in().await;
        self.console_messages().lock().clear();
    }

    /// Latest main-doc response snapshot, once every queued record is taken in. None if no
    /// response has arrived.
    pub async fn main_response(&self) -> Option<MainResponseRs> {
        self.take_in().await;
        self.page
            .as_ref()
            .expect("guard drained")
            .response
            .lock()
            .main
            .clone()
    }

    /// Response from the most recently completed prior fetch on this tab. Used
    /// as a fallback for same-document navs which don't trigger a new
    /// `Network.responseReceived` event.
    pub fn prev_main_response(&self) -> Option<MainResponseRs> {
        self.page
            .as_ref()
            .expect("guard drained")
            .response
            .lock()
            .prev
            .clone()
    }

    /// Main-document redirect hops observed during the current fetch, in order, once every
    /// queued record is taken in.
    pub async fn redirects(&self) -> Vec<RedirectHopRs> {
        self.take_in().await;
        self.page
            .as_ref()
            .expect("guard drained")
            .response
            .lock()
            .redirects
            .clone()
    }

    /// The origin's own status for the main document this fetch requested, when Chrome
    /// reported one — the cause behind a navigation it aborted. `None` for a failure no
    /// response preceded (DNS, connection refused), so an origin refusal is told from a
    /// browser fault rather than assumed. Read once every queued record is taken in.
    pub async fn main_doc_status(&self) -> Option<u16> {
        self.take_in().await;
        self.page
            .as_ref()
            .expect("guard drained")
            .response
            .lock()
            .main_doc_status
    }

    /// Tab's currently-loaded URL, tracked via long-lived listeners on
    /// `Page.frameNavigated` and `Page.navigatedWithinDocument`. None until
    /// the first navigation completes.
    pub fn current_url(&self) -> Option<String> {
        self.page
            .as_ref()
            .expect("guard drained")
            .current_url
            .lock()
            .clone()
    }

    /// Delete this tab's anti-bot cookies, keeping every other cookie. Used by
    /// the self-heal path to shed the bot verdict before a retry. Errors are
    /// swallowed — a failed clear must not mask the original block.
    pub async fn clear_antibot_cookies(&self) {
        let page = &self.page.as_ref().expect("guard drained").page;
        let Ok(cookies) = page.get_cookies().await else {
            return;
        };
        let doomed: Vec<DeleteCookiesParams> = cookies
            .into_iter()
            .filter(|c| is_antibot_cookie(&c.name))
            .filter_map(|c| {
                DeleteCookiesParams::builder()
                    .name(c.name)
                    .domain(c.domain)
                    .path(c.path)
                    .build()
                    .ok()
            })
            .collect();
        if !doomed.is_empty() {
            let _ = page.delete_cookies(doomed).await;
        }
    }
}

impl Drop for PageGuard {
    /// Gives the slot back before the permit drops, so no caller meets an empty pool. An empty
    /// guard gives its slot back empty, and `acquire` makes its tab again.
    fn drop(&mut self) {
        self.pool.return_slot(self.page.take());
    }
}

/// Accept-Language form of a locale — `"fr-FR"` -> `"fr-FR,fr"`; Chrome adds its own q-values.
fn accept_language_for(locale: &str) -> String {
    match locale.split_once('-') {
        Some((lang, _)) => format!("{locale},{lang}"),
        None => locale.to_string(),
    }
}

/// The device metrics a tab of `base` emulates at `width` × `height`.
///
/// The screen is sized too: Chrome's defaults to 800×600, so a taller viewport alone leaves
/// `screen.height` below `innerHeight`, which no real desktop shows.
pub(crate) fn metrics(
    base: &ClientConfigRs,
    width: u32,
    height: u32,
) -> SetDeviceMetricsOverrideParams {
    SetDeviceMetricsOverrideParams::builder()
        .width(i64::from(width))
        .height(i64::from(height))
        .device_scale_factor(base.viewport.device_scale_factor)
        .mobile(base.viewport.mobile)
        .screen_width(i64::from(width))
        .screen_height(i64::from(height) + SCREEN_CHROME_PADDING_PX)
        .build()
        .expect("SetDeviceMetricsOverrideParams: every required field is set")
}

/// Create one tab: its browser context, unless `keep` names one, and its page.
async fn create_pooled_page(
    browser: &BrowserLock<Browser>,
    base: &ClientConfigRs,
    generation: u64,
    keep: Option<BrowserContextId>,
) -> Result<PooledPage> {
    // Each tab gets its own browser context so cookies/storage are isolated
    // per-tab (no cross-fetch poisoning, no concurrent clobbering) and so the
    // proxy is per-context (creds stripped — Chrome ignores them here; supplied
    // via Fetch.authRequired below).
    let mut ctx_params = CreateBrowserContextParams::default();
    let proxy_creds = if let Some(p) = base.network.proxy.as_deref() {
        let (clean, creds) = split_proxy(p);
        ctx_params.proxy_server = Some(clean);
        ctx_params.proxy_bypass_list = base.network.proxy_bypass_list.clone();
        creds
    } else {
        None
    };
    // A replacement page for a wedged one goes into the tab's existing context, so what that tab
    // stored is still there; a tab built from scratch gets its own.
    let browser_context_id = match keep {
        Some(id) => id,
        None => browser
            .read()
            .await
            .create_browser_context(ctx_params)
            .await
            .map_err(OnyxError::from)?,
    };
    let made = open_page(browser, base, generation, &browser_context_id, proxy_creds).await;
    // A tab that fails half-made is closed with its context, whose id no caller then holds.
    if made.is_err() {
        let browser = browser.read().await;
        let _ = browser.dispose_browser_context(browser_context_id).await;
    }
    made
}

/// Open a tab's page in its context, apply base config, wire up persistent listeners.
async fn open_page(
    browser: &BrowserLock<Browser>,
    base: &ClientConfigRs,
    generation: u64,
    browser_context_id: &BrowserContextId,
    proxy_creds: Option<(String, String)>,
) -> Result<PooledPage> {
    let t0 = std::time::Instant::now();
    let mut target = CreateTargetParams::new("about:blank");
    target.browser_context_id = Some(browser_context_id.clone());
    let page = browser
        .read()
        .await
        .new_page(target)
        .await
        .map_err(OnyxError::from)?;
    log::trace!(target: "onyxweb::pool", "new_page in {:?}", t0.elapsed());

    page.execute(metrics(base, base.viewport.width, base.viewport.height))
        .await?;

    // A bare `locale` or `user_agent_metadata` still needs a `user_agent` for
    // this CDP call; read Chrome's own rather than leaving it blank.
    if base.network.user_agent.is_some()
        || base.emulation.locale.is_some()
        || base.network.user_agent_metadata.is_some()
    {
        let ua = match &base.network.user_agent {
            Some(ua) => ua.clone(),
            None => page
                .evaluate("navigator.userAgent")
                .await?
                .into_value()
                .map_err(|e| OnyxError::Cdp(format!("UA: {e}")))?,
        };
        let mut builder = SetUserAgentOverrideParams::builder().user_agent(ua);
        if let Some(meta) = &base.network.user_agent_metadata {
            builder = builder.user_agent_metadata(build_ua_metadata(meta)?);
        }
        if let Some(locale) = &base.emulation.locale {
            builder = builder.accept_language(accept_language_for(locale));
        }
        page.execute(
            builder
                .build()
                .map_err(|e| OnyxError::Cdp(format!("UA: {e}")))?,
        )
        .await?;
    }

    if !base.network.extra_headers.is_empty() {
        let headers = chromiumoxide::cdp::browser_protocol::network::Headers::new(
            serde_json::to_value(&base.network.extra_headers)
                .map_err(|e| OnyxError::Internal(e.to_string()))?,
        );
        page.execute(SetExtraHttpHeadersParams::new(headers))
            .await?;
    }

    if !base.network.block_urls.is_empty() {
        log::trace!(
            target: "onyxweb::pool",
            "Network.setBlockedURLs ({} patterns)",
            base.network.block_urls.len()
        );
        page.execute(SetBlockedUrLsParams {
            url_patterns: Some(block_patterns(&base.network.block_urls)),
        })
        .await?;
    }

    if base.network.disable_cache {
        page.execute(SetCacheDisabledParams::new(true)).await?;
    }

    if base.network.offline
        || base.network.latency_ms.is_some()
        || base.network.download_bps.is_some()
        || base.network.upload_bps.is_some()
    {
        #[allow(deprecated)]
        page.execute(
            EmulateNetworkConditionsParams::builder()
                .offline(base.network.offline)
                .latency(base.network.latency_ms.unwrap_or(0.0))
                .download_throughput(base.network.download_bps.map(|x| x as f64).unwrap_or(-1.0))
                .upload_throughput(base.network.upload_bps.map(|x| x as f64).unwrap_or(-1.0))
                .build()
                .map_err(|e| OnyxError::Cdp(format!("net emu: {e}")))?,
        )
        .await?;
    }

    if let Some(locale) = &base.emulation.locale {
        page.execute(
            SetLocaleOverrideParams::builder()
                .locale(locale.clone())
                .build(),
        )
        .await?;
    }

    if let Some(tz) = &base.emulation.timezone {
        page.execute(
            SetTimezoneOverrideParams::builder()
                .timezone_id(tz.clone())
                .build()
                .map_err(|e| OnyxError::Cdp(format!("tz: {e}")))?,
        )
        .await?;
    }

    if let Some((lat, lon)) = base.emulation.geolocation {
        page.execute(
            SetGeolocationOverrideParams::builder()
                .latitude(lat)
                .longitude(lon)
                .accuracy(0.0)
                .build(),
        )
        .await?;
    }

    if let Some(scheme) = &base.emulation.prefers_color_scheme {
        page.execute(
            SetEmulatedMediaParams::builder()
                .feature(MediaFeature::new("prefers-color-scheme", scheme.clone()))
                .build(),
        )
        .await?;
    }

    if !base.emulation.javascript_enabled {
        page.execute(SetScriptExecutionDisabledParams::new(true))
            .await?;
    }

    register_init_scripts(&page, base).await?;

    // Runtime domain must be enabled for ``consoleAPICalled`` events to fire.
    page.execute(chromiumoxide::cdp::js_protocol::runtime::EnableParams::default())
        .await?;

    // Persistent per-page listeners: structured console messages + main-doc
    // HTTP status. The level filter is captured at page creation; a runtime
    // config change recreates the tab, so an update reaches the next fetch.
    let console_messages: Arc<Mutex<Vec<ConsoleMessageRs>>> = Arc::new(Mutex::new(Vec::new()));
    let mut recorders = Vec::with_capacity(3);
    // Seed from the live frame tree: the tab's first `about:blank` navigation
    // happens before these listeners attach, so frameNavigated alone would leave
    // this unset for the first fetch.
    let main_frame_id: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(
        page.mainframe()
            .await
            .ok()
            .flatten()
            .map(|f| f.inner().clone()),
    ));
    let response: Arc<Mutex<ResponseState>> = Arc::new(Mutex::new(ResponseState::default()));
    let current_url: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
    let auth_fetch_active = proxy_creds.is_some();
    let level = base.capture_console_level;
    {
        use chromiumoxide::cdp::browser_protocol::network::{
            EventRequestWillBeSent, EventResponseReceived, EventResponseReceivedExtraInfo,
            ResourceType,
        };
        use chromiumoxide::cdp::browser_protocol::page::{
            DialogType, EventJavascriptDialogOpening, HandleJavaScriptDialogParams,
        };
        use chromiumoxide::cdp::js_protocol::runtime::{
            ConsoleApiCalledType, EventConsoleApiCalled, EventExceptionThrown,
        };

        // Runtime.consoleAPICalled — every page-side ``console.*`` call.
        // Filtered by ``capture_console_level``: All keeps everything,
        // Warn drops log/info/debug/trace, Error drops everything except
        // error-level events.
        let cm_cl = console_messages.clone();
        let mut console_stream = page
            .event_listener::<EventConsoleApiCalled>()
            .await
            .map_err(OnyxError::from)?;
        let (asks, mut asked) = mpsc::unbounded_channel::<oneshot::Sender<()>>();
        recorders.push(asks);
        tokio::spawn(async move {
            loop {
                let evt = tokio::select! {
                    biased;
                    evt = console_stream.next() => match evt {
                        Some(evt) => evt,
                        None => break,
                    },
                    Some(done) = asked.recv() => {
                        let _ = done.send(());
                        continue;
                    }
                };
                // We only surface six standard methods; ``dir``, ``table``,
                // ``startGroup`` etc. are dropped.
                let kind = match evt.r#type {
                    ConsoleApiCalledType::Log => "log",
                    ConsoleApiCalledType::Info => "info",
                    ConsoleApiCalledType::Warning => "warning",
                    ConsoleApiCalledType::Error => "error",
                    ConsoleApiCalledType::Debug => "debug",
                    ConsoleApiCalledType::Trace => "trace",
                    _ => continue,
                };
                let accept = match level {
                    CaptureConsoleLevel::All => true,
                    CaptureConsoleLevel::Warn => matches!(kind, "warning" | "error"),
                    CaptureConsoleLevel::Error => kind == "error",
                };
                if !accept {
                    continue;
                }
                // Stringify args: JSON strings come through unquoted, other
                // primitives via JSON repr, objects via `.description`.
                let text = evt
                    .args
                    .iter()
                    .map(|arg| {
                        arg.value
                            .as_ref()
                            .map(|v| match v {
                                serde_json::Value::String(s) => s.clone(),
                                other => other.to_string(),
                            })
                            .or_else(|| arg.description.clone())
                            .unwrap_or_default()
                    })
                    .collect::<Vec<_>>()
                    .join(" ");
                // The time is Chrome's own, from the event. The console and the error listener
                // run as separate tasks, so messages arrive out of the page's order. Each
                // message goes in at the place its time gives it.
                let timestamp = *evt.timestamp.inner() / 1000.0;
                #[cfg(feature = "test-seams")]
                crate::seams::hold_console_event().await;
                let mut held = cm_cl.lock();
                let at = held.partition_point(|m| m.timestamp <= timestamp);
                held.insert(
                    at,
                    ConsoleMessageRs {
                        kind: kind.to_string(),
                        text,
                        timestamp,
                    },
                );
            }
        });

        // Runtime.exceptionThrown — uncaught JS errors. Captured as
        // ConsoleMessage(type="error", ...) so they show up alongside
        // console.error calls.
        let cm_cl = console_messages.clone();
        let mut exc_stream = page
            .event_listener::<EventExceptionThrown>()
            .await
            .map_err(OnyxError::from)?;
        let (asks, mut asked) = mpsc::unbounded_channel::<oneshot::Sender<()>>();
        recorders.push(asks);
        tokio::spawn(async move {
            loop {
                let evt = tokio::select! {
                    biased;
                    evt = exc_stream.next() => match evt {
                        Some(evt) => evt,
                        None => break,
                    },
                    Some(done) = asked.recv() => {
                        let _ = done.send(());
                        continue;
                    }
                };
                let det = &evt.exception_details;
                let text = det
                    .exception
                    .as_ref()
                    .and_then(|o| o.description.clone())
                    .unwrap_or_else(|| det.text.clone());
                // Chrome's own time, and the place it gives: see the console listener above.
                let timestamp = *evt.timestamp.inner() / 1000.0;
                let mut held = cm_cl.lock();
                let at = held.partition_point(|m| m.timestamp <= timestamp);
                held.insert(
                    at,
                    ConsoleMessageRs {
                        kind: "error".to_string(),
                        text,
                        timestamp,
                    },
                );
            }
        });

        // The main document's records, taken in by 1 task in the order Chrome sent them. Its
        // status is found by the request `requestWillBeSent` records, so that stream is polled
        // first: no status is taken in before the request it names.
        let doc_cl = response.clone();
        let main_frame_for_doc = main_frame_id.clone();
        let mut req_stream = page
            .event_listener::<EventRequestWillBeSent>()
            .await
            .map_err(OnyxError::from)?;
        let mut resp_stream = page
            .event_listener::<EventResponseReceived>()
            .await
            .map_err(OnyxError::from)?;
        let mut extra_stream = page
            .event_listener::<EventResponseReceivedExtraInfo>()
            .await
            .map_err(OnyxError::from)?;
        let (asks, mut asked) = mpsc::unbounded_channel::<oneshot::Sender<()>>();
        recorders.push(asks);
        tokio::spawn(async move {
            loop {
                tokio::select! {
                    biased;
                    // Network.requestWillBeSent — a present `redirectResponse` means the
                    // previous request in this chain was redirected. For the main document
                    // (type Document) we record each hop (url, status, remote ip) in order,
                    // giving callers the full redirect chain (matches blasthttp).
                    Some(evt) = req_stream.next() => {
                        if !matches!(evt.r#type, Some(ResourceType::Document)) {
                            continue;
                        }
                        #[cfg(feature = "test-seams")]
                        crate::seams::record_late(crate::seams::REQUEST).await;
                        if let Some(fid) = &evt.frame_id {
                            doc_cl
                                .lock()
                                .doc_frames
                                .insert(evt.request_id.inner().clone(), fid.inner().clone());
                        }
                        let is_main_frame = evt
                            .frame_id
                            .as_ref()
                            .zip(main_frame_for_doc.lock().as_ref())
                            .is_some_and(|(f, m)| f.inner() == m);
                        if let Some(resp) = &evt.redirect_response
                            && is_main_frame
                        {
                            doc_cl.lock().redirects.push(RedirectHopRs {
                                url: resp.url.clone(),
                                status: resp.status as u16,
                                remote_ip: resp.remote_ip_address.clone(),
                            });
                        }
                    }
                    // Overwrite on every Document response so redirects end with the
                    // final response. Fires before DCL/load, much earlier than
                    // wait_for_navigation_response would. Headers from responseReceived are
                    // the parsed set (no Set-Cookie); if the matching extraInfo already
                    // arrived we upgrade to its raw headers + verbatim wire text.
                    Some(evt) = resp_stream.next() => {
                        let is_main_frame = evt
                            .frame_id
                            .as_ref()
                            .zip(main_frame_for_doc.lock().as_ref())
                            .is_some_and(|(f, m)| f.inner() == m);
                        if matches!(evt.r#type, ResourceType::Document) && is_main_frame {
                            let resp = &evt.response;
                            let rid = evt.request_id.inner().clone();
                            let status = resp.status as u16;
                            let cert_info = resp.security_details.as_ref().map(|sd| CertInfoRs {
                                common_name: sd.subject_name.clone(),
                                sans: sd.san_list.clone(),
                                issuer: sd.issuer.clone(),
                                valid_from: *sd.valid_from.inner(),
                                valid_to: *sd.valid_to.inner(),
                            });
                            let mut mr = MainResponseRs {
                                status,
                                status_text: resp.status_text.clone(),
                                mime_type: resp.mime_type.clone(),
                                protocol: resp.protocol.clone().unwrap_or_default(),
                                remote_ip: resp.remote_ip_address.clone(),
                                remote_port: resp.remote_port.map(|p| p as u16),
                                request_id: rid.clone(),
                                headers: headers_to_vec(&resp.headers),
                                cert_info,
                            };
                            let mut rs = doc_cl.lock();
                            // Only take the extraInfo for THIS response (same id AND
                            // status) — never an intermediate redirect hop's.
                            if let Some(ei) = rs.pending_extra.remove(&(rid, status)) {
                                mr.headers = ei.headers;
                            }
                            rs.main = Some(mr);
                        }
                    }
                    // responseReceivedExtraInfo — the raw headers (incl. Set-Cookie) and,
                    // for HTTP/1.x, the verbatim wire header block. It fires for every request,
                    // before or after responseReceived. The current main-doc request's is merged
                    // in, one whose main doc is not known yet is staged by request id, and a
                    // subresource's is dropped.
                    Some(evt) = extra_stream.next() => {
                        #[cfg(feature = "test-seams")]
                        crate::seams::record_late(crate::seams::OUTCOME).await;
                        let rid = evt.request_id.inner().clone();
                        let status = evt.status_code as u16;
                        let ei = ExtraInfoRs {
                            headers: headers_to_vec(&evt.headers),
                        };
                        // Read the main frame before taking the response lock. This event
                        // arrives even when Chrome then aborts the load over an empty-bodied
                        // error. That is the one case where `responseReceived` never fires, and
                        // the status would otherwise be lost.
                        let main = main_frame_for_doc.lock().clone();
                        let mut rs = doc_cl.lock();
                        if rs.doc_frames.get(&rid) == main.as_ref() {
                            rs.main_doc_status = Some(status);
                        }
                        match rs.main.as_mut() {
                            // Same request AND same status → this is the final
                            // response's extraInfo; merge it in.
                            Some(mr) if mr.request_id == rid && mr.status == status => {
                                mr.headers = ei.headers;
                            }
                            // Same request, different status → an intermediate redirect
                            // hop for a response we already have; ignore it.
                            Some(mr) if mr.request_id == rid => {}
                            // A subresource we don't track; ignore.
                            Some(_) => {}
                            // Main-doc response not seen yet; stage by (id, status).
                            None => {
                                rs.pending_extra.insert((rid, status), ei);
                            }
                        }
                    }
                    Some(done) = asked.recv() => {
                        let _ = done.send(());
                    }
                    else => break,
                }
            }
        });

        // Page.frameNavigated — fires on every cross-document navigation
        // (full nav). Updates current_url so we can detect when an upcoming
        // fetch is a same-document navigation.
        let url_cl_full = current_url.clone();
        let main_frame_for_nav = main_frame_id.clone();
        let mut frame_nav_stream = page
            .event_listener::<EventFrameNavigated>()
            .await
            .map_err(OnyxError::from)?;
        tokio::spawn(async move {
            while let Some(evt) = frame_nav_stream.next().await {
                if evt.frame.parent_id.is_none() {
                    *url_cl_full.lock() = Some(evt.frame.url.clone());
                    *main_frame_for_nav.lock() = Some(evt.frame.id.inner().clone());
                }
            }
        });

        // Page.navigatedWithinDocument — fires on same-document navigation
        // (hash change, history API). Keeps current_url in sync.
        let url_cl_same = current_url.clone();
        let mut within_doc_stream = page
            .event_listener::<EventNavigatedWithinDocument>()
            .await
            .map_err(OnyxError::from)?;
        tokio::spawn(async move {
            while let Some(evt) = within_doc_stream.next().await {
                *url_cl_same.lock() = Some(evt.url.clone());
            }
        });

        // Page.javascriptDialogOpening — answer every native dialog, or a page that opens one
        // blocks the lifecycle event, waiting for a person who never comes. An alert, confirm
        // or prompt is dismissed, as Playwright and Selenium do. A page that asks to stay is
        // left anyway. The navigation or close it asks about is the pool's own; refused, it
        // keeps the tab on that page, or open.
        let page_for_dialogs = page.clone();
        let mut dialog_stream = page
            .event_listener::<EventJavascriptDialogOpening>()
            .await
            .map_err(OnyxError::from)?;
        tokio::spawn(async move {
            while let Some(evt) = dialog_stream.next().await {
                let _ = page_for_dialogs
                    .execute(
                        HandleJavaScriptDialogParams::builder()
                            .accept(evt.r#type == DialogType::Beforeunload)
                            .build()
                            .expect("HandleJavaScriptDialogParams: accept is set"),
                    )
                    .await;
            }
        });
    }

    // Authenticated proxy: chromiumoxide's NetworkManager owns the Fetch domain
    // and answers Fetch.authRequired with these credentials on every challenge.
    if let Some((user, pass)) = proxy_creds {
        page.authenticate(Credentials {
            username: user,
            password: pass,
        })
        .await
        .map_err(OnyxError::from)?;
    }

    Ok(PooledPage {
        page,
        browser_context_id: browser_context_id.clone(),
        console_messages,
        recorders,
        response,
        current_url,
        poisoned: AtomicBool::new(false),
        generation,
        auth_fetch_active,
    })
}

/// Build a chromiumoxide ``UserAgentMetadata`` from our parsed config mirror.
fn build_ua_metadata(m: &UserAgentMetadataRs) -> Result<UserAgentMetadata> {
    let mut b = UserAgentMetadata::builder()
        .platform(m.platform.clone())
        .platform_version(m.platform_version.clone())
        .architecture(m.architecture.clone())
        .model(m.model.clone())
        .mobile(m.mobile);
    if let Some(brands) = &m.brands {
        for br in brands {
            b = b.brand(UserAgentBrandVersion::new(
                br.brand.clone(),
                br.version.clone(),
            ));
        }
    }
    if let Some(fvl) = &m.full_version_list {
        for br in fvl {
            b = b.full_version_list(UserAgentBrandVersion::new(
                br.brand.clone(),
                br.version.clone(),
            ));
        }
    }
    if let Some(bitness) = &m.bitness {
        b = b.bitness(bitness.clone());
    }
    if m.wow64 {
        b = b.wow64(true);
    }
    if let Some(ff) = &m.form_factors {
        b = b.form_factors(ff.clone());
    }
    b.build()
        .map_err(|e| OnyxError::Cdp(format!("UA metadata: {e}")))
}

/// Register all declarative init scripts via ``Page.addScriptToEvaluateOnNewDocument``.
/// Timing variants and URL scoping are implemented as source-wrapping; only
/// ``on_new_document`` and ``isolated_world`` map 1:1 to the CDP primitive.
async fn register_init_scripts(page: &Page, base: &ClientConfigRs) -> Result<()> {
    // include.shadow_dom: force every root open + serializable so the capture
    // step can serialize it. Must precede page scripts to catch every call.
    if base.include.shadow_dom {
        page.execute(AddScriptToEvaluateOnNewDocumentParams::new(
            OPEN_SHADOW_ROOTS_JS.to_string(),
        ))
        .await?;
    }

    let s = &base.scripts;
    let total = s.on_new_document.len()
        + s.on_dom_content_loaded.len()
        + s.on_load.len()
        + s.isolated_world.len()
        + s.url_scoped.values().map(|v| v.len()).sum::<usize>();
    if total == 0 {
        return Ok(());
    }
    log::trace!(target: "onyxweb::pool", "registering {total} init scripts");

    for src in &s.on_new_document {
        page.execute(AddScriptToEvaluateOnNewDocumentParams::new(src.clone()))
            .await?;
    }

    for src in &s.on_dom_content_loaded {
        let wrapped =
            format!("document.addEventListener('DOMContentLoaded', function() {{ {src} }});");
        page.execute(AddScriptToEvaluateOnNewDocumentParams::new(wrapped))
            .await?;
    }

    for src in &s.on_load {
        let wrapped = format!("window.addEventListener('load', function() {{ {src} }});");
        page.execute(AddScriptToEvaluateOnNewDocumentParams::new(wrapped))
            .await?;
    }

    for src in &s.isolated_world {
        let world_name = if s.isolated_world_name.is_empty() {
            DEFAULT_ISOLATED_WORLD_NAME
        } else {
            s.isolated_world_name.as_str()
        };
        page.execute(
            AddScriptToEvaluateOnNewDocumentParams::builder()
                .source(src.clone())
                .world_name(world_name)
                .build()
                .map_err(|e| OnyxError::Cdp(format!("isolated script: {e}")))?,
        )
        .await?;
    }

    for (pattern, scripts) in &s.url_scoped {
        let pat_esc = js_escape_single_quoted(pattern);
        for src in scripts {
            let wrapped = format!("if (location.href.indexOf('{pat_esc}') !== -1) {{ {src} }}");
            page.execute(AddScriptToEvaluateOnNewDocumentParams::new(wrapped))
                .await?;
        }
    }

    Ok(())
}

/// Escape a string for safe embedding inside a JS single-quoted string literal.
fn js_escape_single_quoted(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\'' => out.push_str("\\'"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            _ => out.push(c),
        }
    }
    out
}

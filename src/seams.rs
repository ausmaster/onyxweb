//! Fault injectors the test suite drives, built only with the cargo feature `test-seams`. CI's
//! tested wheels and the local gate build with it; a release wheel holds none of this.
//!
//! Each seam is process-global: it acts on every client in the process, so the suite that
//! drives it runs its tests one at a time.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicU64, Ordering};
use std::task::{Context, Wake, Waker};
use std::time::Duration;

use pyo3::prelude::*;
use tokio::sync::Notify;

/// Where the handover seam stands: off, holding callers, or holding with a remade tab sent.
static HANDOVER: AtomicU8 = AtomicU8::new(OFF);
const OFF: u8 = 0;
const HOLD: u8 = 1;
const HELD: u8 = 2;

/// Set to make 1 undo fail: the next fetch that puts the client's headers back skips that call,
/// and counts it as failed.
static FAIL_NEXT_UNDO: AtomicBool = AtomicBool::new(false);

/// Set to hold the next console event a listener takes until the engine next takes it in.
static HOLD_CONSOLE: AtomicBool = AtomicBool::new(false);
/// How many times the engine has taken in what its recorders hold.
static TAKE_INS: AtomicU64 = AtomicU64::new(0);
/// Signalled on each take-in.
static TAKEN_IN: Notify = Notify::const_new();
/// The longest a held event waits, so a take-in that never comes stalls no listener for good.
const HOLD_CAP: Duration = Duration::from_secs(5);

/// Which of Chrome's records of a document every tab takes in late. It is none, its request
/// (`requestWillBeSent`), or its outcome: the answer to its navigation and
/// `responseReceivedExtraInfo`.
static LATE_RECORDS: AtomicU8 = AtomicU8::new(OFF);
pub const REQUEST: u8 = 1;
pub const OUTCOME: u8 = 2;
/// How late a late record is taken in: past a failed page's own `load`.
const LATE: Duration = Duration::from_millis(300);

/// Set to stall the task that drives Chrome's connection each time it ends a blank hop.
static STALL_DRIVER: AtomicBool = AtomicBool::new(false);
/// How long the driver stalls. It reads each batch this late too, so a blank page's console lines
/// and its load come in 1 batch.
const STALL: Duration = Duration::from_millis(20);

/// Stall the driver before it reads a batch, while the seam asks.
pub fn stall_driver() {
    if STALL_DRIVER.load(Ordering::Relaxed) {
        std::thread::sleep(STALL);
    }
}

/// Wakes a task, then stalls the thread that woke it.
struct StallingWaker(Waker);

impl Wake for StallingWaker {
    fn wake(self: Arc<Self>) {
        self.0.wake_by_ref();
        stall_driver();
    }
}

/// Run a hop whose end stalls the driver while the seam asks. The driver ends a hop before it
/// hands on the events it read with that end, so the hop's caller runs with those still held.
pub async fn stall_who_ends<F: Future>(hop: F) -> F::Output {
    let mut hop = std::pin::pin!(hop);
    std::future::poll_fn(|cx| {
        let waker = Waker::from(Arc::new(StallingWaker(cx.waker().clone())));
        hop.as_mut().poll(&mut Context::from_waker(&waker))
    })
    .await
}

/// Park a caller of a remade tab while the seam holds, so its tab is sent and never read. A
/// parked caller waits until it is cancelled.
pub async fn hold_if_asked() {
    if HANDOVER.load(Ordering::Acquire) != OFF {
        std::future::pending::<()>().await;
    }
}

/// Record that a remade tab was sent while the seam holds.
pub fn handover_sent() {
    let _ = HANDOVER.compare_exchange(HOLD, HELD, Ordering::AcqRel, Ordering::Acquire);
}

/// Whether this undo is to fail; true once per `_fail_next_undo`.
pub fn undo_fails() -> bool {
    FAIL_NEXT_UNDO.swap(false, Ordering::Relaxed)
}

/// Hold this console event while the seam asks, until the engine's first take-in after it.
pub async fn hold_console_event() {
    if HOLD_CONSOLE.load(Ordering::Acquire) {
        let seen = TAKE_INS.load(Ordering::Acquire);
        let _ = tokio::time::timeout(HOLD_CAP, async {
            loop {
                let taken = TAKEN_IN.notified();
                tokio::pin!(taken);
                taken.as_mut().enable();
                if TAKE_INS.load(Ordering::Acquire) != seen {
                    break;
                }
                taken.await;
            }
        })
        .await;
        HOLD_CONSOLE.store(false, Ordering::Release);
    }
}

/// Count a take-in, and release a console event held before it.
pub fn taken_in() {
    TAKE_INS.fetch_add(1, Ordering::AcqRel);
    TAKEN_IN.notify_waiters();
}

/// Wait before taking in a record of this kind, while the seam asks for it late.
pub async fn record_late(record: u8) {
    if LATE_RECORDS.load(Ordering::Relaxed) == record {
        tokio::time::sleep(LATE).await;
    }
}

/// Park every caller of a remade tab, in every client of this process, once its tab is made.
/// `hold=False` parks no caller after it; one already parked waits until it is cancelled.
#[pyfunction]
#[pyo3(signature = (*, hold))]
fn _hold_handover(hold: bool) {
    HANDOVER.store(if hold { HOLD } else { OFF }, Ordering::Release);
}

/// Whether a remade tab was sent to a parked caller.
#[pyfunction]
fn _handover_held() -> bool {
    HANDOVER.load(Ordering::Acquire) == HELD
}

/// Make the next fetch's undo of its headers fail, so a test sees what a failed undo leaves.
#[pyfunction]
fn _fail_next_undo() {
    FAIL_NEXT_UNDO.store(true, Ordering::Relaxed);
}

/// Hold the next console event any listener takes until the engine's first take-in after it. A
/// test sees what a line that reaches its listener late does.
#[pyfunction]
fn _hold_next_console() {
    HOLD_CONSOLE.store(true, Ordering::Release);
}

/// Have every tab take in 1 kind of record of a document late: `"request"` or `"outcome"`.
/// `""` takes every record in at once again.
#[pyfunction]
#[pyo3(signature = (*, record))]
fn _late_records(record: &str) -> PyResult<()> {
    let late = match record {
        "" => OFF,
        "request" => REQUEST,
        "outcome" => OUTCOME,
        other => {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "unknown record {other:?}; expected \"\", \"request\" or \"outcome\""
            )));
        }
    };
    LATE_RECORDS.store(late, Ordering::Relaxed);
    Ok(())
}

/// Stall every client's driver as it ends a blank hop, or let it run freely again.
#[pyfunction]
#[pyo3(signature = (*, on))]
fn _stall_driver(on: bool) {
    STALL_DRIVER.store(on, Ordering::Relaxed);
}

/// Add the seams to the extension module.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_hold_handover, m)?)?;
    m.add_function(wrap_pyfunction!(_handover_held, m)?)?;
    m.add_function(wrap_pyfunction!(_fail_next_undo, m)?)?;
    m.add_function(wrap_pyfunction!(_hold_next_console, m)?)?;
    m.add_function(wrap_pyfunction!(_late_records, m)?)?;
    m.add_function(wrap_pyfunction!(_stall_driver, m)?)?;
    Ok(())
}

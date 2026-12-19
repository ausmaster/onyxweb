//! Fault injectors the test suite drives, built only with the cargo feature `test-seams`. CI's
//! tested wheels and the local gate build with it; a release wheel holds none of this.
//!
//! Each seam is process-global: it acts on every client in the process, so the suite that
//! drives it runs its tests one at a time.

use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};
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

/// Set to hold the next console event a listener takes until the engine next reads the console.
static HOLD_CONSOLE: AtomicBool = AtomicBool::new(false);
/// Signalled when the engine reads the console while the hold is set.
static CONSOLE_READ: Notify = Notify::const_new();
/// The longest a held event waits, so a read that never comes stalls no listener for good.
const HOLD_CAP: Duration = Duration::from_secs(5);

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

/// Hold this console event while the seam asks, until the engine reads the console.
pub async fn hold_console_event() {
    if HOLD_CONSOLE.load(Ordering::Acquire) {
        let _ = tokio::time::timeout(HOLD_CAP, CONSOLE_READ.notified()).await;
        HOLD_CONSOLE.store(false, Ordering::Release);
    }
}

/// Release a held console event: the engine is reading the console.
pub fn console_read() {
    if HOLD_CONSOLE.load(Ordering::Acquire) {
        CONSOLE_READ.notify_one();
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

/// Hold the next console event any listener takes until the engine next reads the console. A
/// test sees what a line that reaches its listener late does.
#[pyfunction]
fn _hold_next_console() {
    HOLD_CONSOLE.store(true, Ordering::Release);
}

/// Add the seams to the extension module.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_hold_handover, m)?)?;
    m.add_function(wrap_pyfunction!(_handover_held, m)?)?;
    m.add_function(wrap_pyfunction!(_fail_next_undo, m)?)?;
    m.add_function(wrap_pyfunction!(_hold_next_console, m)?)?;
    Ok(())
}

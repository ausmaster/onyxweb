//! Fault injectors the test suite drives, built only with the cargo feature `test-seams`. CI's
//! tested wheels and the local gate build with it; a release wheel holds none of this.
//!
//! Each seam is process-global: it acts on every client in the process, so the suite that
//! drives it runs its tests one at a time.

use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};

use pyo3::prelude::*;

/// Where the handover seam stands: off, holding callers, or holding with a remade tab sent.
static HANDOVER: AtomicU8 = AtomicU8::new(OFF);
const OFF: u8 = 0;
const HOLD: u8 = 1;
const HELD: u8 = 2;

/// Set to make 1 undo fail: the next fetch that puts the client's headers back skips that call,
/// and counts it as failed.
static FAIL_NEXT_UNDO: AtomicBool = AtomicBool::new(false);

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

/// Add the seams to the extension module.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_hold_handover, m)?)?;
    m.add_function(wrap_pyfunction!(_handover_held, m)?)?;
    m.add_function(wrap_pyfunction!(_fail_next_undo, m)?)?;
    Ok(())
}

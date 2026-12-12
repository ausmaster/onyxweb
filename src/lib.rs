//! onyxweb — URL in, fully-rendered HTML (and/or screenshot) out.
//!
//! This crate is the Rust side of the `onyxweb` Python package. The Python
//! side (`python/onyxweb/onyxweb/__init__.py`) is the user-facing API; this module
//! is the compiled extension `onyxweb._onyxweb`.

use pyo3::prelude::*;

mod chrome;
mod client;
mod config;
mod dom;
mod engine;
mod error;
mod hash;
mod pool;
mod result;
mod runtime;

use client::Client;
use dom::{Buckets, Dom, Element};
use result::{ConsoleMessageRs, RawFetchOutput, RawRenderOutput};

/// Initialize env_logger. `ONYXWEB_LOG` takes precedence over `RUST_LOG`;
/// default is "warn" (only warnings + errors). Output has millisecond timestamps
/// + level + module target so trace output reads chronologically.
///
/// Bare levels ("debug", "trace") auto-narrow to the onyxweb crate — otherwise
/// "debug" would dump chromiumoxide + tungstenite + hyper chatter by default.
/// For cross-crate filters use the full env_logger syntax: "onyxweb=trace,hyper=info".
fn init_logger() {
    let raw = std::env::var("ONYXWEB_LOG")
        .or_else(|_| std::env::var("RUST_LOG"))
        .unwrap_or_else(|_| "warn".to_string());
    let filters = if raw.contains('=') || raw.contains(',') {
        raw
    } else {
        format!("onyxweb={raw}")
    };
    let _ = env_logger::Builder::new()
        .parse_filters(&filters)
        .format_timestamp_millis()
        .format_target(true)
        .try_init();
}

/// Every failure kind the library can raise, for a front-end that must map each one.
#[pyfunction]
fn _error_kinds() -> Vec<&'static str> {
    error::ALL_KINDS.to_vec()
}

/// How many blank hops found a navigation an earlier fetch left open, since the process started.
#[pyfunction]
fn _cleared_navigations() -> u64 {
    engine::CLEARED_NAVIGATIONS.load(std::sync::atomic::Ordering::Relaxed)
}

/// Hold the next caller of a remade tab once the tab is sent to it, so a test can cut it there;
/// `hold=False` stops holding.
#[pyfunction]
#[pyo3(signature = (*, hold))]
fn _hold_handover(hold: bool) {
    let state = if hold {
        pool::HANDOVER_HOLD
    } else {
        pool::HANDOVER_OFF
    };
    pool::HANDOVER.store(state, std::sync::atomic::Ordering::Release);
}

/// Whether a remade tab was sent to a held caller.
#[pyfunction]
fn _handover_held() -> bool {
    pool::HANDOVER.load(std::sync::atomic::Ordering::Acquire) == pool::HANDOVER_HELD
}

/// Make the next fetch's undo of its headers fail, so a test sees what a failed undo leaves.
#[pyfunction]
fn _fail_next_undo() {
    engine::FAIL_NEXT_UNDO.store(true, std::sync::atomic::Ordering::Relaxed);
}

/// Change Rust-side log level at runtime. Called from Python's
/// `onyxweb.set_log_level()`. Accepts: trace | debug | info | warn | error | off.
#[pyfunction]
fn _set_rust_log_level(level: &str) -> PyResult<()> {
    let filter = match level.to_lowercase().as_str() {
        "trace" => log::LevelFilter::Trace,
        "debug" => log::LevelFilter::Debug,
        "info" => log::LevelFilter::Info,
        "warn" | "warning" => log::LevelFilter::Warn,
        "error" => log::LevelFilter::Error,
        "off" => log::LevelFilter::Off,
        other => {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "invalid log level {other:?}; expected trace|debug|info|warn|error|off"
            )));
        }
    };
    log::set_max_level(filter);
    log::info!(target: "onyxweb", "rust log level set to {filter}");
    Ok(())
}

// PyO3 0.28 made modules declare they run without the GIL by default. onyxweb is untested on a
// free-threaded interpreter, so the module still asks one to turn the GIL on, as it did before.
#[pymodule(gil_used = true)]
#[pyo3(name = "_onyxweb")]
fn onyxweb_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    init_logger();

    // Eager-init the tokio runtime so first Client()/fetch() call doesn't pay it.
    let _ = runtime::shared();

    m.add_class::<Client>()?;
    m.add_class::<RawRenderOutput>()?;
    m.add_class::<RawFetchOutput>()?;
    m.add_class::<ConsoleMessageRs>()?;
    m.add_class::<Dom>()?;
    m.add_class::<Buckets>()?;
    m.add_class::<Element>()?;
    m.add("OnyxwebError", m.py().get_type::<error::OnyxwebError>())?;
    m.add(
        "ChromeExitedError",
        m.py().get_type::<error::ChromeExitedError>(),
    )?;
    m.add(
        "QueueTimeoutError",
        m.py().get_type::<error::QueueTimeoutError>(),
    )?;
    m.add_function(wrap_pyfunction!(_set_rust_log_level, m)?)?;
    m.add_function(wrap_pyfunction!(_error_kinds, m)?)?;
    m.add_function(wrap_pyfunction!(_cleared_navigations, m)?)?;
    m.add_function(wrap_pyfunction!(_hold_handover, m)?)?;
    m.add_function(wrap_pyfunction!(_handover_held, m)?)?;
    m.add_function(wrap_pyfunction!(_fail_next_undo, m)?)?;
    Ok(())
}

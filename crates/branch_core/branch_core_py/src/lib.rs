//! PyO3 bindings: marshalling only. All logic lives in `branch_core_lib`.
//!
//! * `bytes` <-> `[u8]`
//! * aware `datetime` <-> `i64` Unix seconds (naive datetimes raise)
//! * `dict` <-> structs
//! * errors -> `BranchCoreError` (a `ValueError` subclass)
use branch_core_lib as core;
use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};
use serde_json::Value;

mod phase02;
mod phase03;

create_exception!(
    branch_core,
    BranchCoreError,
    PyValueError,
    "Raised for invalid input to branch_core."
);

pub(crate) fn err(e: impl std::fmt::Display) -> PyErr {
    BranchCoreError::new_err(e.to_string())
}

// ---------------------------------------------------------------- datetime --

/// Aware datetime -> floor Unix seconds, computed exactly via timedelta math.
fn dt_to_ts(dt: &Bound<'_, PyAny>) -> PyResult<i64> {
    let py = dt.py();
    let m = py.import("datetime")?;
    if !dt.is_instance(&m.getattr("datetime")?)? {
        return Err(err("expected a datetime"));
    }
    if dt.call_method0("utcoffset")?.is_none() {
        return Err(err("naive datetime: an aware (UTC) datetime is required"));
    }
    let utc = m.getattr("timezone")?.getattr("utc")?;
    let epoch = m
        .getattr("datetime")?
        .call1((1970, 1, 1, 0, 0, 0, 0, utc))?;
    let one_sec = m.getattr("timedelta")?.call1((0, 1))?;
    dt.call_method1("__sub__", (epoch,))?
        .call_method1("__floordiv__", (one_sec,))?
        .extract()
}

fn ts_to_dt(py: Python<'_>, ts: i64) -> PyResult<PyObject> {
    let m = py.import("datetime")?;
    let utc = m.getattr("timezone")?.getattr("utc")?;
    Ok(m.getattr("datetime")?
        .call_method1("fromtimestamp", (ts, utc))?
        .unbind())
}

// ------------------------------------------------------------------- keys ---

/// An Ed25519 Creator Stamp keypair. `repr()` never shows the private key.
#[pyclass(frozen, module = "branch_core")]
struct CreatorKeypair {
    #[pyo3(get)]
    creator_stamp_id: String,
    public_key: [u8; 32],
    private_key: zeroize::Zeroizing<[u8; 32]>,
}

#[pymethods]
impl CreatorKeypair {
    #[getter]
    fn public_key<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.public_key)
    }
    #[getter]
    fn private_key<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.private_key.as_ref())
    }
    fn __repr__(&self) -> String {
        format!(
            "CreatorKeypair(creator_stamp_id={:?}, private_key=<redacted>)",
            self.creator_stamp_id
        )
    }
}

fn wrap_keypair(kp: core::CreatorKeypair) -> CreatorKeypair {
    CreatorKeypair {
        creator_stamp_id: kp.creator_stamp_id.clone(),
        public_key: kp.public_key,
        private_key: zeroize::Zeroizing::new(*kp.private_key),
    }
}

pub(crate) fn seed32(what: &'static str, b: &[u8]) -> PyResult<[u8; 32]> {
    <[u8; 32]>::try_from(b).map_err(|_| err(format!("{what} must be 32 bytes, got {}", b.len())))
}

/// Generate a Creator Stamp keypair from the OS CSPRNG.
#[pyfunction]
fn generate_creator_keypair() -> CreatorKeypair {
    wrap_keypair(core::generate_creator_keypair())
}

/// Deterministic keypair from a 32-byte seed (tests, and re-hydrating a
/// decrypted stored seed).
#[pyfunction]
fn keypair_from_seed(seed: &[u8]) -> PyResult<CreatorKeypair> {
    Ok(wrap_keypair(core::keypair_from_seed(&seed32(
        "seed", seed,
    )?)))
}

/// Ed25519 public key for a 32-byte seed (e.g. to publish the lease key).
#[pyfunction]
fn public_key_from_seed<'py>(py: Python<'py>, seed: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
    Ok(PyBytes::new(
        py,
        &core::public_key_from_seed(&seed32("seed", seed)?),
    ))
}

/// Re-derive `CBG-XXXX-XXXX-XXXX-XXXX` from a public key.
#[pyfunction]
fn derive_creator_stamp_id(public_key: &[u8]) -> PyResult<String> {
    Ok(core::derive_creator_stamp_id(&seed32(
        "public_key",
        public_key,
    )?))
}

/// True if `value` matches `^CBG(-[0-9A-HJKMNP-TV-Z]{4}){4}$`.
#[pyfunction]
fn is_valid_creator_stamp_id(value: &str) -> bool {
    core::is_valid_creator_stamp_id(value)
}

/// `hex(SHA-256("CBG-DEVICE-v1\0" ‖ app_id ‖ 0x00 ‖ machine_id))` (tests only).
#[pyfunction]
fn derive_device_id_hash(app_id: &str, machine_id: &str) -> PyResult<String> {
    core::derive_device_id_hash(app_id, machine_id).map_err(err)
}

// ----------------------------------------------------------------- leases ---

fn get_item<'py>(d: &Bound<'py, PyDict>, key: &str) -> PyResult<Bound<'py, PyAny>> {
    d.get_item(key)?
        .ok_or_else(|| err(format!("payload missing field `{key}`")))
}

fn payload_from_dict(d: &Bound<'_, PyDict>, need_expiry: bool) -> PyResult<core::LeasePayload> {
    let allowed: &[&str] = &[
        "kid",
        "jti",
        "user_id",
        "app_id",
        "device_id_hash",
        "account_status",
        "subscription_status",
        "issued_at",
        "lease_expires_at",
    ];
    for k in d.keys() {
        let k: String = k.extract()?;
        if !allowed.contains(&k.as_str()) {
            return Err(err(format!("unknown payload field `{k}`")));
        }
    }
    let s = |k: &str| -> PyResult<String> {
        get_item(d, k)?
            .extract()
            .map_err(|_| err(format!("`{k}` must be a str")))
    };
    let account = s("account_status")?;
    let sub = s("subscription_status")?;
    let issued_at = dt_to_ts(&get_item(d, "issued_at")?)?;
    let lease_expires_at = if need_expiry {
        dt_to_ts(&get_item(d, "lease_expires_at")?)?
    } else {
        issued_at
    };
    Ok(core::LeasePayload {
        kid: s("kid")?,
        jti: s("jti")?,
        user_id: s("user_id")?,
        app_id: s("app_id")?,
        device_id_hash: s("device_id_hash")?,
        account_status: core::AccountStatus::parse(&account)
            .ok_or_else(|| err("invalid account_status"))?,
        subscription_status: core::SubscriptionStatus::parse(&sub)
            .ok_or_else(|| err("invalid subscription_status"))?,
        issued_at,
        lease_expires_at,
    })
}

fn claims_to_dict<'py>(py: Python<'py>, c: &core::LeasePayload) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("kid", &c.kid)?;
    d.set_item("jti", &c.jti)?;
    d.set_item("user_id", &c.user_id)?;
    d.set_item("app_id", &c.app_id)?;
    d.set_item("device_id_hash", &c.device_id_hash)?;
    d.set_item("account_status", c.account_status.as_str())?;
    d.set_item("subscription_status", c.subscription_status.as_str())?;
    d.set_item("issued_at", ts_to_dt(py, c.issued_at)?)?;
    d.set_item("lease_expires_at", ts_to_dt(py, c.lease_expires_at)?)?;
    Ok(d)
}

/// Issue `CBGL1.<payload>.<sig>` signed with the 32-byte server seed.
#[pyfunction]
fn issue_device_license_lease(
    payload: &Bound<'_, PyDict>,
    server_signing_key: &[u8],
) -> PyResult<String> {
    let p = payload_from_dict(payload, true)?;
    core::issue_device_license_lease(&p, server_signing_key).map_err(err)
}

/// Issue a signed denial notice (`lease_expires_at = issued_at`). Any
/// `lease_expires_at` key is rejected; it is always set to `issued_at`.
#[pyfunction]
fn issue_denial_notice(payload: &Bound<'_, PyDict>, server_signing_key: &[u8]) -> PyResult<String> {
    if payload.contains("lease_expires_at")? {
        return Err(err("denial notices take no lease_expires_at"));
    }
    let p = payload_from_dict(payload, false)?;
    core::issue_denial_notice(&p, server_signing_key).map_err(err)
}

/// Result of `verify_device_license_lease`.
#[pyclass(frozen, module = "branch_core")]
struct LeaseVerdict {
    #[pyo3(get)]
    status: &'static str,
    #[pyo3(get)]
    claims: Option<Py<PyDict>>,
}

#[pymethods]
impl LeaseVerdict {
    fn __repr__(&self) -> String {
        format!("LeaseVerdict(status={:?})", self.status)
    }
}

/// Verify a lease (order: signature → device → app → paused → expired).
#[pyfunction]
#[pyo3(signature = (token, device_id_hash, server_public_key, now_utc, *, expected_app_id=None))]
fn verify_device_license_lease(
    py: Python<'_>,
    token: &Bound<'_, PyAny>,
    device_id_hash: &str,
    server_public_key: &[u8],
    now_utc: &Bound<'_, PyAny>,
    expected_app_id: Option<&str>,
) -> PyResult<LeaseVerdict> {
    let now = dt_to_ts(now_utc)?;
    // Non-str tokens are treated as malformed, not as a TypeError.
    let token: String = token.extract().unwrap_or_default();
    let v = core::verify_device_license_lease(
        &token,
        device_id_hash,
        server_public_key,
        now,
        expected_app_id,
    );
    let claims = match &v.claims {
        Some(c) => Some(claims_to_dict(py, c)?.unbind()),
        None => None,
    };
    Ok(LeaseVerdict {
        status: v.status.as_str(),
        claims,
    })
}

/// Read `kid` without verifying (to select a public key). Never trust it.
#[pyfunction]
fn lease_key_id(token: &str) -> Option<String> {
    core::lease_key_id(token)
}

// -------------------------------------------------------------- manifests ---

fn py_to_json(v: &Bound<'_, PyAny>, depth: usize) -> PyResult<Value> {
    if depth > 64 {
        return Err(err("manifest nesting too deep"));
    }
    if v.is_none() {
        return Ok(Value::Null);
    }
    // bool before int: bool is an int subclass in Python.
    if let Ok(b) = v.downcast::<PyBool>() {
        return Ok(Value::Bool(b.is_true()));
    }
    if v.is_instance_of::<PyInt>() {
        if let Ok(i) = v.extract::<i64>() {
            return Ok(Value::from(i));
        }
        if let Ok(u) = v.extract::<u64>() {
            return Ok(Value::from(u));
        }
        return Err(err("integer out of 64-bit range"));
    }
    if v.is_instance_of::<PyFloat>() {
        return Err(err(core::CoreError::FloatNotAllowed));
    }
    if let Ok(s) = v.downcast::<PyString>() {
        return Ok(Value::String(s.to_str()?.to_owned()));
    }
    if let Ok(l) = v.downcast::<PyList>() {
        return l.iter().map(|i| py_to_json(&i, depth + 1)).collect();
    }
    if let Ok(t) = v.downcast::<PyTuple>() {
        return t.iter().map(|i| py_to_json(&i, depth + 1)).collect();
    }
    if let Ok(d) = v.downcast::<PyDict>() {
        let mut m = serde_json::Map::new();
        for (k, val) in d.iter() {
            let k = k
                .downcast::<PyString>()
                .map_err(|_| err("manifest keys must be str"))?
                .to_str()?
                .to_owned();
            m.insert(k, py_to_json(&val, depth + 1)?);
        }
        return Ok(Value::Object(m));
    }
    Err(err(format!(
        "unsupported manifest value type: {}",
        v.get_type().name()?
    )))
}

/// Canonical bytes + signature to store in the archive.
#[pyclass(frozen, module = "branch_core")]
struct SignedManifest {
    manifest_bytes: Vec<u8>,
    signature: [u8; 64],
}

#[pymethods]
impl SignedManifest {
    #[getter]
    fn manifest_bytes<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.manifest_bytes)
    }
    #[getter]
    fn signature<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.signature)
    }
}

/// Canonical JSON bytes for a manifest-like value (integers only).
#[pyfunction]
fn canonical_json<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyBytes>> {
    let v = py_to_json(value, 0)?;
    Ok(PyBytes::new(py, &core::canonical_json(&v).map_err(err)?))
}

/// Canonicalise once and sign with a Creator Stamp private seed.
#[pyfunction]
fn sign_branch_manifest(
    manifest: &Bound<'_, PyAny>,
    private_key: &[u8],
) -> PyResult<SignedManifest> {
    let v = py_to_json(manifest, 0)?;
    let s = core::sign_branch_manifest(&v, private_key).map_err(err)?;
    Ok(SignedManifest {
        manifest_bytes: s.manifest_bytes,
        signature: s.signature,
    })
}

/// `valid | invalid_signature | stamp_id_mismatch | malformed`.
#[pyfunction]
fn verify_branch_signature(
    manifest_bytes: &[u8],
    signature: &[u8],
    public_key: &[u8],
) -> &'static str {
    core::verify_branch_signature(manifest_bytes, signature, public_key).as_str()
}

/// Archive hash over `(relative_path, content)` pairs.
#[pyfunction]
fn compute_branch_archive_hash<'py>(
    py: Python<'py>,
    entries: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyBytes>> {
    let mut items: Vec<(String, Vec<u8>)> = Vec::new();
    for e in entries.try_iter()? {
        let (p, c): (String, Vec<u8>) = e?
            .extract()
            .map_err(|_| err("entries must be (str, bytes) pairs"))?;
        items.push((p, c));
    }
    let h = core::compute_branch_archive_hash(&items).map_err(err)?;
    Ok(PyBytes::new(py, &h))
}

#[pymodule]
fn branch_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("BranchCoreError", m.py().get_type::<BranchCoreError>())?;
    m.add("LEASE_PREFIX", core::LEASE_PREFIX)?;
    m.add_class::<CreatorKeypair>()?;
    m.add_class::<LeaseVerdict>()?;
    m.add_class::<SignedManifest>()?;
    m.add_function(wrap_pyfunction!(generate_creator_keypair, m)?)?;
    m.add_function(wrap_pyfunction!(keypair_from_seed, m)?)?;
    m.add_function(wrap_pyfunction!(public_key_from_seed, m)?)?;
    m.add_function(wrap_pyfunction!(derive_creator_stamp_id, m)?)?;
    m.add_function(wrap_pyfunction!(is_valid_creator_stamp_id, m)?)?;
    m.add_function(wrap_pyfunction!(derive_device_id_hash, m)?)?;
    m.add_function(wrap_pyfunction!(issue_device_license_lease, m)?)?;
    m.add_function(wrap_pyfunction!(issue_denial_notice, m)?)?;
    m.add_function(wrap_pyfunction!(verify_device_license_lease, m)?)?;
    m.add_function(wrap_pyfunction!(lease_key_id, m)?)?;
    m.add_function(wrap_pyfunction!(canonical_json, m)?)?;
    m.add_function(wrap_pyfunction!(sign_branch_manifest, m)?)?;
    m.add_function(wrap_pyfunction!(verify_branch_signature, m)?)?;
    m.add_function(wrap_pyfunction!(compute_branch_archive_hash, m)?)?;
    phase02::register(m)?;
    phase03::register(m)?;
    Ok(())
}

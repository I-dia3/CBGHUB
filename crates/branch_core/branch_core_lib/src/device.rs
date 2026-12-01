//! Device id hashing (desktop side; exposed to Python for tests only).
use sha2::{Digest, Sha256};

use crate::{CoreError, DEVICE_DOMAIN};

/// `hex(SHA-256("CBG-DEVICE-v1\0" ‖ app_id ‖ 0x00 ‖ machine_id))`.
///
/// `machine_id` is the OS identifier (Windows `MachineGuid`, macOS
/// `IOPlatformUUID`, Linux `/etc/machine-id`). The raw id never leaves the
/// machine; only this hash is sent to the server.
pub fn derive_device_id_hash(app_id: &str, machine_id: &str) -> Result<String, CoreError> {
    if app_id.is_empty() || app_id.contains('\0') {
        return Err(CoreError::InvalidInput(
            "app_id must be non-empty and NUL-free",
        ));
    }
    if machine_id.trim().is_empty() || machine_id.contains('\0') {
        return Err(CoreError::InvalidInput(
            "machine_id must be non-empty and NUL-free",
        ));
    }
    let digest = Sha256::new()
        .chain_update(DEVICE_DOMAIN)
        .chain_update(app_id.as_bytes())
        .chain_update([0u8])
        .chain_update(machine_id.as_bytes())
        .finalize();
    Ok(crate::to_hex(&digest))
}

use thiserror::Error;

/// Errors from *producing* artefacts (issuing, signing, hashing).
///
/// Verification never returns an error: it returns a verdict, and malformed
/// input maps to `invalid_signature` / `malformed` without panicking.
#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum CoreError {
    /// A key or seed had the wrong length.
    #[error("{what} must be {expected} bytes, got {got}")]
    InvalidLength {
        /// Which input was wrong.
        what: &'static str,
        /// Required length.
        expected: usize,
        /// Supplied length.
        got: usize,
    },
    /// A lease payload field failed validation.
    #[error("invalid lease field `{0}`")]
    InvalidField(&'static str),
    /// An archive path was empty, absolute, contained `..`, a backslash, etc.
    #[error("non-normalised archive path: {0:?}")]
    UnsafePath(String),
    /// Two archive entries had the same path.
    #[error("duplicate archive path: {0:?}")]
    DuplicatePath(String),
    /// Manifests may contain integers only.
    #[error("floating-point numbers are not allowed in manifests")]
    FloatNotAllowed,
    /// Manifest nesting exceeded the supported depth.
    #[error("manifest nesting too deep")]
    TooDeep,
    /// The manifest root must be a JSON object.
    #[error("manifest must be a JSON object")]
    NotAnObject,
    /// The manifest is missing a string `creator_stamp_id`.
    #[error("manifest must contain a string `creator_stamp_id`")]
    MissingStampId,
    /// The manifest's `creator_stamp_id` does not belong to the signing key.
    #[error("manifest creator_stamp_id does not match the signing key")]
    StampIdMismatch,
    /// The canonical manifest exceeded [`crate::MAX_MANIFEST_LEN`].
    #[error("manifest too large")]
    TooLarge,
    /// Invalid identifier input to a helper (empty, contains NUL, ...).
    #[error("invalid input: {0}")]
    InvalidInput(&'static str),
}

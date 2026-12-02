#!/bin/sh
# Toolbox entrypoint (Linux container): builds the branch_core extension into a
# cached venv, then runs the given command from the repo root.
#   docker compose -f infra/docker-compose.test.yml run --rm toolbox pytest
#   ... run --rm toolbox cargo
set -eu
VENV=/cache/venv
if [ ! -x "$VENV/bin/python" ]; then
  python -m venv --system-site-packages "$VENV"
fi
. "$VENV/bin/activate"
case "${1:-}" in
  cargo)
    shift
    cd /work/crates/branch_core
    cargo fmt --all --check
    cargo clippy --all-targets --locked -- -D warnings
    cargo test --locked "$@"
    # branch_core_wasm: build for the browser target and run the shared vectors through it
    cargo build --locked -q -p branch_core_wasm --target wasm32-unknown-unknown --release
    wasm-bindgen --target nodejs --out-dir /cache/wasm-pkg "$CARGO_TARGET_DIR/wasm32-unknown-unknown/release/branch_core_wasm.wasm"
    exec node branch_core_wasm/tests/smoke.mjs /cache/wasm-pkg
    ;;
  wasm)
    # Browser package for Branch web: crates/branch_core/branch_core_wasm/pkg (git-ignored)
    cd /work/crates/branch_core
    cargo build --locked -q -p branch_core_wasm --target wasm32-unknown-unknown --release
    exec wasm-bindgen --target web --out-dir branch_core_wasm/pkg "$CARGO_TARGET_DIR/wasm32-unknown-unknown/release/branch_core_wasm.wasm"
    ;;
  pytest)
    shift
    (cd /work/crates/branch_core && maturin develop --locked -q -m branch_core_py/Cargo.toml >/dev/null)
    cd /work/server
    exec python -m pytest "$@"
    ;;
  alembic|python)
    (cd /work/crates/branch_core && maturin develop --locked -q -m branch_core_py/Cargo.toml >/dev/null)
    cd /work/server
    exec "$@"
    ;;
  *)
    exec "$@"
    ;;
esac

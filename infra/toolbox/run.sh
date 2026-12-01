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
    exec cargo test --locked "$@"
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

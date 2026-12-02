# CBG Hub task runner. Install `just`: https://github.com/casey/just
#   Windows: winget install Casey.Just      macOS: brew install just      Linux: your package manager
#
# Every recipe is a single command so it behaves the same in PowerShell
# (Windows) and sh (Linux/macOS). Rust and the Python suite run inside a pinned
# Linux toolbox container, so Windows needs only Docker Desktop + Node 22.
set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

compose := env("COMPOSE", "docker compose")
dev := compose + " -f infra/docker-compose.yml"
testenv := compose + " -f infra/docker-compose.test.yml"
tools := testenv + " --profile tools run --rm toolbox"

default:
    @just --list --unsorted

# --- setup -------------------------------------------------------------------

# First-time setup: web deps, Playwright browser, toolbox image
setup: web-install
    npm --prefix web exec -- playwright install chromium
    {{testenv}} --profile tools build toolbox

web-install:
    npm --prefix web ci --no-audit --no-fund

# --- dev stack (postgres, api, nginx on 127.0.0.1) ----------------------------

# Start postgres + api + nginx: http://cbg.localhost:8080/auth/ and http://admin.cbg.localhost:8080/
up:
    {{dev}} up -d --build --wait

down:
    {{dev}} down

logs service="api":
    {{dev}} logs -f {{service}}

# Run the ops CLI in the dev api container, e.g. `just cli create-super-admin --email you@x --name You`
cli *args:
    {{dev}} exec api python -m app.cli {{args}}

# --- tests ----------------------------------------------------------------------

# Everything CI runs: Rust, Python, web checks, Playwright E2E
test: test-rust test-server web-check e2e

# cargo fmt --check, clippy -D warnings, cargo test (shared vectors, fixtures, fuzz) + WASM build & conformance
test-rust:
    {{tools}} cargo

# pytest against real PostgreSQL 16 + pgvector (offline, frozen clock)
test-server *args:
    {{tools}} pytest {{args}}

# Typecheck both SPAs and fail if generated API types drift from server/openapi.json
web-check:
    npm --prefix web run check:api
    npm --prefix web run typecheck

web-build:
    npm --prefix web run build

# Start the E2E stack (test DB, API with CBG_ENV=test, nginx + built SPAs on :8088)
e2e-up:
    {{testenv}} --profile e2e up -d --build --wait --force-recreate api nginx

# Playwright E2E for web/auth and web/admin (starts the stack first)
e2e: e2e-up
    npm --prefix web run e2e

# Tear down the whole test stack (tmpfs DB is discarded)
test-down:
    {{testenv}} --profile e2e --profile tools down

# --- contracts ------------------------------------------------------------------

# Regenerate the OpenAPI snapshot and the web's generated TypeScript types
openapi:
    {{tools}} python -m app.openapi_export
    npm --prefix web run gen:api

# Regenerate crates/branch_core/test-vectors (byte-exact; review the diff!)
vectors:
    {{tools}} sh -c "cd /work/crates/branch_core && cargo run -q -p branch_core_lib --example gen_test_vectors -- test-vectors"

# Build branch_core_wasm for Branch web -> crates/branch_core/branch_core_wasm/pkg (wasm-bindgen --target web)
wasm:
    {{tools}} wasm

# Build the branch_core wheel (abi3) into ./dist
wheel:
    {{tools}} maturin build --release --locked -m crates/branch_core/branch_core_py/Cargo.toml -o dist

# Build all images (what CI's docker job runs)
build:
    {{dev}} build

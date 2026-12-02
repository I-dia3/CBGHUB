// WASM conformance: the wasm-bindgen build must reproduce the shared vectors
// exactly as the native lib and the Python binding do.
//   node crates/branch_core/branch_core_wasm/tests/smoke.mjs <pkg-dir (wasm-bindgen --target nodejs)>
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import assert from "node:assert/strict";

const pkgDir = process.argv[2];
const require = createRequire(import.meta.url);
const w = require(join(pkgDir, "branch_core_wasm.js"));
const vectors = join(dirname(fileURLToPath(import.meta.url)), "../../test-vectors");
const pv = JSON.parse(readFileSync(join(vectors, "provenance.json"), "utf8"));
const leases = JSON.parse(readFileSync(join(vectors, "leases.json"), "utf8"));
const fixture = (n) => new Uint8Array(readFileSync(join(vectors, "fixtures", n)));
const authorities = JSON.stringify([{ kid: pv.authority.kid, public_key: pv.authority.public_key_hex }]);

let checks = 0;
for (const c of pv.jcs_cases) {
  assert.equal(w.jcs(c.input), c.jcs);
  assert.equal(w.recordFingerprint(c.input), c.fingerprint_hex);
  checks += 2;
}
for (const f of pv.fixtures) {
  const bytes = fixture(f.file);
  const insp = JSON.parse(w.inspectBranch(bytes));
  assert.equal(insp.content_root, f.content_root_hex, f.file);
  assert.equal(insp.records.length, f.record_count, f.file);
  assert.equal(insp.story_count, f.story_count, f.file);
  assert.equal(JSON.parse(w.verifyBranchFile(bytes, authorities)).status, f.status, f.file);
  const stripped = w.stripForWorkForHire(bytes);
  assert.equal(JSON.parse(w.verifyBranchFile(stripped, authorities)).status, f.stripped_status, f.file);
  checks += 5;
}
const signed = JSON.parse(w.verifyBranchFile(fixture(pv.signed.file), authorities));
assert.equal(signed.status, "signed_valid");
assert.equal(signed.facts.pen_name, pv.signed.pen_name);
const reattached = w.attachProvenance(fixture(pv.signed.source), Buffer.from(pv.signed.manifest), Buffer.from(pv.signed.signature));
assert.equal(JSON.parse(w.verifyBranchFile(reattached, authorities)).status, "signed_valid");
assert.equal(JSON.parse(w.verifyBranchFile(new Uint8Array([1, 2, 3]), authorities)).status, "unreadable");
checks += 4;
for (const lease of leases.leases) {
  for (const c of lease.checks.filter((c) => c.key === "server")) {
    const v = JSON.parse(w.verifyDeviceLicenseLease(lease.token, c.device_id_hash, leases.server_public_key_hex, c.now, c.expected_app_id ?? undefined));
    assert.equal(v.status, c.status, `${lease.name}/${c.name}`);
    checks += 1;
  }
}
console.log(`branch_core_wasm conformance OK (${checks} checks)`);

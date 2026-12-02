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
// Phase 03: Branch-generated AI vectors and chunker offsets that JS slices directly.
const ai = JSON.parse(readFileSync(join(vectors, "branch-ai.json"), "utf8"));
const rag = JSON.parse(readFileSync(join(vectors, "rag-chunks.json"), "utf8"));
const isUndef = (v) => v !== null && typeof v === "object" && !Array.isArray(v) && v.undefined === true;
const asJson = (v) => (isUndef(v) ? undefined : JSON.stringify(v));
for (const c of ai.normalize) {
  assert.equal(w.branchNormalize(asJson(c.input)), c.normalized, JSON.stringify(c.input));
  checks += 1;
}
for (const c of ai.hash) {
  assert.equal(w.branchHash(c.input), c.hash);
  checks += 1;
}
for (const c of ai.fingerprints) {
  const got =
    c.kind === "field" ? w.fieldFingerprint(c.type, c.id ?? undefined, c.field, asJson(c.value))
    : c.kind === "create" ? w.createFingerprint(c.type, c.name)
    : w.ideaFingerprint(c.text);
  assert.equal(got, c.fingerprint, JSON.stringify(c));
  checks += 1;
}
for (const c of ai.verbatim) {
  assert.equal(w.containsVerbatim(c.prose, c.quote), c.verbatim, JSON.stringify(c.quote));
  checks += 1;
}
const lowSurrogate = (u) => u >= 0xdc00 && u <= 0xdfff;
const highSurrogate = (u) => u >= 0xd800 && u <= 0xdbff;
for (const c of rag.cases) {
  const chunks = JSON.parse(w.chunkScene(c.text));
  assert.deepEqual(chunks, c.chunks, c.name);
  for (const [, start, end] of chunks) {
    const piece = c.text.slice(start, end);
    assert.equal(piece, piece.trim(), `${c.name}: trimmed`);
    assert.ok(end - start <= rag.max, `${c.name}: max`);
    assert.ok(!lowSurrogate(piece.charCodeAt(0)) && !highSurrogate(piece.charCodeAt(piece.length - 1)), `${c.name}: surrogate-safe`);
  }
  checks += 1;
}
// Phase 04: narration / dialogue script, offsets that JavaScript slices directly.
const dlg = JSON.parse(readFileSync(join(vectors, "dialogue.json"), "utf8"));
for (const c of dlg.cases) {
  const segs = JSON.parse(w.dialogueScript(c.text, JSON.stringify(dlg.cast)));
  assert.deepEqual(segs, c.segments, c.name);
  for (const [, start, end] of segs) {
    const piece = c.text.slice(start, end);
    assert.equal(piece, piece.trim(), `${c.name}: trimmed`);
  }
  checks += 1;
}
console.log(`branch_core_wasm conformance OK (${checks} checks)`);

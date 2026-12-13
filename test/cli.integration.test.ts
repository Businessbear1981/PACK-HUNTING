import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
const BIN = new URL("../bin/pack-hunt", import.meta.url).pathname; const home = mkdtempSync(join(tmpdir(), "pack-cli-"));
const env = { ...process.env, HELLFIRE_PACK_HOME: home, HELLFIRE_PACK_NOW: String(Date.parse("2026-12-13T10:00:00Z")) };
const run = (...a: string[]) => spawnSync(BIN, a, { env, encoding: "utf8" });
test("cli: init, hunt --json, hunt --rogue, verify, tamper reject, status --json", () => {
  assert.match(execFileSync(BIN, ["init"], { env, encoding: "utf8" }), /7 hunters/);
  const h = JSON.parse(run("hunt", "--objective", "Capture the cleanest covenant route", "--seed", "cli", "--json").stdout); assert.equal(h.ok, true); assert.equal(h.verdict, "consensus"); assert.equal(h.gate.signaturesVerified, 6);
  const out = join(home, "rogue.hunt.json"); const r = JSON.parse(run("hunt", "--seed", "cli", "--rogue", "--json", "--out", out).stdout); assert.deepEqual(r.quarantined, ["striker-9"]); assert.equal(r.verdict, "consensus");
  const v = run("verify", out); assert.equal(v.status, 0); assert.match(v.stdout, /^VERIFIED .*replay ok/);
  const doc = JSON.parse(readFileSync(out, "utf8")); doc.quorum.route = "route-x"; const bad = join(home, "bad.hunt.json"); writeFileSync(bad, JSON.stringify(doc));
  const vb = run("verify", bad, "--json"); assert.equal(vb.status, 1); assert.match(JSON.parse(vb.stdout).reason, /digest mismatch/);
  const s = JSON.parse(run("status", "--json").stdout); assert.equal(s.hunts, 2); assert.equal(s.latest.id, r.id); assert.ok(s.reputation["striker-9"] < 0.5); assert.ok(s.reputation["scout-1"] > 0.5);
  assert.equal(run("hunt", "--seed", "bad seed!").status, 2); assert.equal(run("bogus").status, 2);
});

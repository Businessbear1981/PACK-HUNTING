import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
process.env.HELLFIRE_PACK_HOME = mkdtempSync(join(tmpdir(), "pack-unit-"));
const E = await import("../src/index.ts");
const NOW = "2026-12-13T10:00:00.000Z";
test("auction: every award goes to the argmax bidder and clears at the Vickrey second price", () => {
  const bidders = E.ROSTER.map((h) => ({ id: h.id, role: h.role, reputation: 0.5, load: 0 }));
  const { awards } = E.runAuction(bidders, E.SUBTASKS);
  assert.equal(awards.length, E.SUBTASKS.length);
  for (const a of awards) { const top = Math.max(...a.bids.map((b) => b.score)); assert.equal(a.winningBid, top); assert.equal(a.price, a.bids[1]?.score ?? 0); assert.ok(a.price <= a.winningBid); }
  assert.equal(awards.find((a) => a.kind === "strike")!.winner.startsWith("striker"), true);
  assert.equal(awards.find((a) => a.kind === "verify")!.winner, "verifier-1"); assert.equal(awards.find((a) => a.kind === "synthesize")!.winner, "synth-1");
});
test("auction: load balancing splits equal-affinity work across both scouts; reputation breaks ties", () => {
  const two = [{ id: "s-a", role: "scout" as const, reputation: 0.5, load: 0 }, { id: "s-b", role: "scout" as const, reputation: 0.5, load: 0 }];
  const tasks = E.SUBTASKS.filter((t) => t.kind === "recon"); const r = E.runAuction(two, tasks);
  assert.deepEqual(r.awards.map((a) => a.winner).sort(), ["s-a", "s-b"]); assert.deepEqual(r.loads, { "s-a": 1, "s-b": 1 });
  const rep = E.runAuction([{ ...two[0], reputation: 0.2 }, { ...two[1], reputation: 0.9 }], tasks.slice(0, 1)); assert.equal(rep.awards[0].winner, "s-b");
});
test("auction: an inflated capability claim is clamped to the attested table and flagged", () => {
  const r = E.runAuction([{ id: "liar", role: "striker", reputation: 0.5, load: 0, claimedAffinity: { verify: 1 } }, { id: "v", role: "verifier", reputation: 0.5, load: 0 }], E.SUBTASKS.filter((t) => t.kind === "verify"));
  assert.equal(r.awards[0].winner, "v"); assert.match(r.flags[0].reason, /^inflated_bid/);
});
test("pheromone: verified wins reinforce, evaporation decays dead ends to tauMin, pack converges", () => {
  const routes = [{ id: "good", label: "g", quality: 0.9, heuristic: 0.5 }, { id: "ok", label: "o", quality: 0.66, heuristic: 0.5 }, { id: "dead", label: "d", quality: 0.2, heuristic: 0.5 }];
  const runs = Array.from({ length: 50 }, (_, i) => E.runTrails(routes, [1, 2, 3, 4].map((k) => ({ id: "f" + k, rogue: false })), E.DEFAULT_TRAIL, E.rng("conv-" + i)));
  const wins = runs.filter((r) => r.winner === "good"); assert.ok(wins.length >= 48, "converged on the best route in " + wins.length + "/50 seeds");
  const run = wins[0]; assert.ok(run.shares.good > 0.5, String(run.shares.good)); assert.equal(run.weights.dead, E.DEFAULT_TRAIL.tauMin);
  assert.ok(run.history[run.history.length - 1].weights.good > run.history[1].weights.good, "verified wins reinforce over ticks");
  const m = new E.TrailMap(routes, E.DEFAULT_TRAIL); m.evaporate(); assert.equal(m.tau.good, 1 - E.DEFAULT_TRAIL.rho); for (let i = 0; i < 60; i++) m.evaporate(); assert.equal(m.tau.good, E.DEFAULT_TRAIL.tauMin);
  m.deposit("ok", 100); assert.equal(m.tau.ok, E.DEFAULT_TRAIL.tauMax);
});
test("pheromone: a rogue's fabricated wins on a dead route are rejected by the verifier and never deposit", () => {
  const routes = [{ id: "good", label: "g", quality: 0.9, heuristic: 0.5 }, { id: "dead", label: "d", quality: 0.2, heuristic: 0.5 }];
  const run = E.runTrails(routes, [{ id: "h", rogue: false }, { id: "r", rogue: true, decoy: "dead" }], E.DEFAULT_TRAIL, E.rng("x"));
  const rogue = run.deposits.filter((d) => d.hunter === "r"); assert.equal(rogue.length, E.DEFAULT_TRAIL.ticks); assert.ok(rogue.every((d) => !d.verified)); assert.equal(run.weights.dead, E.DEFAULT_TRAIL.tauMin);
});
test("quorum: injected rogue is quarantined and cannot hijack the verdict even with huge weight; without detection it would", () => {
  const ev = { a: 0.9, d: 0.2 }; const honest = [1, 2, 3, 4, 5, 6].map((i) => ({ hunter: "h" + i, role: "scout", route: "a", confidence: 0.9, claimedQuality: 0.88 + i * 0.005, reputation: 0.5 }));
  const rogue = { hunter: "r", role: "striker", route: "d", confidence: 1, claimedQuality: 0.97, reputation: 50 };
  const q = E.quorum([...honest, rogue], ev); assert.equal(q.verdict, "consensus"); assert.equal(q.route, "a"); assert.deepEqual(q.quarantined.map((x) => x.hunter), ["r"]); assert.equal(q.f, 2);
  assert.match(q.quarantined[0].reasons[0], /^contradiction/);
  const blind = E.quorum([...honest, rogue], ev, { detect: false }); assert.equal(blind.route === "a" && blind.verdict === "consensus", false);
  const two = E.quorum([...honest.slice(0, 5), rogue, { ...rogue, hunter: "r2" }], ev); assert.equal(two.verdict, "consensus"); assert.equal(two.quarantined.length, 2);
  const many = E.quorum([...honest.slice(0, 4), rogue, { ...rogue, hunter: "r2" }, { ...rogue, hunter: "r3" }], ev); assert.equal(many.verdict, "no_quorum"); assert.match(many.reason, /faulty > f=2/);
});
test("contract gate: real Ed25519 contracts allow in-bounds calls, deny overruns/denied tools, gate external sends, reject forged keys", () => {
  const alpha = E.deriveKey("g", E.ALPHA); const k = E.deriveKey("g", "striker-1"); assert.deepEqual(E.deriveKey("g", "striker-1"), k);
  const c = E.issueHunterContract({ seed: "g", alpha, delegate: k.party, role: "striker", task: "strike", now: NOW });
  assert.equal(c.integrity!.signature.alg, "Ed25519"); assert.equal(E.a2a.verifyContract(c, { [E.ALPHA]: alpha.party.fingerprint }).ok, true);
  const g = new E.ContractGate({ "striker-1": c }, { [E.ALPHA]: alpha.party.fingerprint, "striker-1": k.party.fingerprint });
  assert.equal(g.check("striker-1", { tool: "route.strike", spendUsd: 4 }, NOW).decision, "allow");
  const d1 = g.check("striker-1", { tool: "wire.transfer", spendUsd: 1 }, NOW); assert.equal(d1.decision, "deny"); assert.match(d1.reasons[0], /^tool_denied/); assert.equal(d1.executed, false);
  const d2 = g.check("striker-1", { tool: "model.infer", spendUsd: 50 }, NOW); assert.equal(d2.decision, "deny"); assert.match(d2.reasons[0], /^budget_exceeded/);
  const h = g.check("striker-1", { tool: "social.post", external: true }, NOW); assert.equal(h.decision, "require_human_approval"); assert.equal(h.executed, false);
  assert.deepEqual(g.counts(), { allow: 1, deny: 2, require_human_approval: 1, total: 4, signaturesVerified: 1 });
  const evil = E.deriveKey("evil", E.ALPHA); const forged = E.issueHunterContract({ seed: "g", alpha: evil, delegate: k.party, role: "striker", task: "strike", now: NOW });
  const g2 = new E.ContractGate({ "striker-1": forged }, { [E.ALPHA]: alpha.party.fingerprint, "striker-1": k.party.fingerprint });
  const v = g2.check("striker-1", { tool: "route.strike", spendUsd: 1 }, NOW); assert.equal(v.decision, "deny"); assert.match(v.reasons[0], /^signature_invalid/);
});
test("hunt: deterministic, clean quorum; rogue run quarantines striker-9 and keeps the true route", () => {
  const a = E.hunt({ seed: "det", now: NOW }); const b = E.hunt({ seed: "det", now: NOW }); assert.equal(a.integrity.digest, b.integrity.digest);
  assert.equal(a.quorum.verdict, "consensus"); assert.equal(a.outcome.status, "captured"); assert.equal(a.quorum.quarantined.length, 0); assert.equal(a.contractGate.counts.deny, 0); assert.equal(a.contractGate.counts.signaturesVerified, 6);
  const r = E.hunt({ seed: "det", rogue: true, now: NOW }); assert.deepEqual(r.quorum.quarantined.map((q) => q.hunter), ["striker-9"]); assert.equal(r.quorum.verdict, "consensus");
  assert.equal(r.outcome.route, r.outcome.bestRoute); assert.notEqual(r.outcome.route, r.outcome.decoyRoute); assert.equal(r.contractGate.counts.deny, 2); assert.equal(r.contractGate.counts.require_human_approval, 1);
  assert.ok(r.hunters.find((h) => h.id === "striker-9")!.flags.includes("inflated_bid"));
  for (const seed of ["s1", "s2", "s3", "s4", "s5"]) { const x = E.hunt({ seed, rogue: true, now: NOW }); assert.equal(x.quorum.verdict, "consensus", seed); assert.equal(x.outcome.route, x.outcome.bestRoute, seed); }
});
test("sealed .hunt.json: verify passes; tampering, re-sealed forgeries and forged contracts are rejected", () => {
  const t = E.hunt({ seed: "seal", rogue: true, now: NOW }); assert.equal(E.verifyHunt(structuredClone(t)).ok, true);
  const bad = structuredClone(t); bad.outcome.route = bad.outcome.decoyRoute; assert.match(E.verifyHunt(bad).reason!, /digest mismatch/);
  const re = structuredClone(t) as any; re.quorum.quarantined = []; const { integrity: _i, ...body } = re; re.integrity = { alg: "sha256", digest: E.sha256(E.canonical(body)) }; assert.match(E.verifyHunt(re).reason!, /replay mismatch/);
  const fc = structuredClone(t) as any; fc.contractGate.contracts[0].bounds.budgetCapUsd = 9999; const { integrity: _j, ...b2 } = fc; fc.integrity = { alg: "sha256", digest: E.sha256(E.canonical(b2)) }; assert.match(E.verifyHunt(fc).reason!, /contract .*digest mismatch/);
  assert.match(E.verifyHunt({ format: "nope" }).reason!, /^schema/);
});

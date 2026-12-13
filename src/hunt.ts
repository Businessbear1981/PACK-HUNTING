// The Mindhive hunt: auction -> contract-gated execution -> pheromone convergence -> Byzantine quorum -> sealed .hunt.json.
import { canonical, sha256 } from "./digest.ts";
import { clamp, mean, r4, rng } from "./rng.ts";
import { runAuction, type Bidder } from "./auction.ts";
import { DEFAULT_TRAIL, runTrails } from "./pheromone.ts";
import { quorum, type Vote } from "./quorum.ts";
import { ALPHA, ContractGate, a2a, deriveKey, issueHunterContract } from "./contractGate.ts";
import { HUNT_FORMAT, ROLES, type HunterSpec, type Route, type Subtask } from "./types.ts";
export const DEFAULT_OBJECTIVE = "Capture the strongest route to the target";
export const ROSTER: HunterSpec[] = [
  { id: "scout-1", role: "scout", rogue: false }, { id: "scout-2", role: "scout", rogue: false }, { id: "striker-1", role: "striker", rogue: false },
  { id: "striker-2", role: "striker", rogue: false }, { id: "verifier-1", role: "verifier", rogue: false }, { id: "synth-1", role: "synthesizer", rogue: false },
];
export const ROGUE: HunterSpec = { id: "striker-9", role: "striker", rogue: true };
export const SUBTASKS: Subtask[] = [
  { id: "recon-north", kind: "recon", label: "Recon north approach", tool: "route.probe", spendUsd: 1.2, effort: 1 },
  { id: "recon-south", kind: "recon", label: "Recon south approach", tool: "search.web", spendUsd: 1.1, effort: 1 },
  { id: "probe", kind: "probe", label: "Probe defenses", tool: "model.infer", spendUsd: 1.5, effort: 1 },
  { id: "strike", kind: "strike", label: "Primary strike", tool: "route.strike", spendUsd: 4.5, effort: 1 },
  { id: "flank", kind: "flank", label: "Flank pressure", tool: "route.strike", spendUsd: 3.8, effort: 1 },
  { id: "verify", kind: "verify", label: "Verify capture", tool: "route.verify", spendUsd: 1.4, effort: 1 },
  { id: "crosscheck", kind: "crosscheck", label: "Cross-check evidence", tool: "model.infer", spendUsd: 1.1, effort: 1 },
  { id: "synthesize", kind: "synthesize", label: "Synthesize verdict", tool: "report.write", spendUsd: 2.6, effort: 1 },
];
const ROUTE_LABELS = ["Direct strike", "Pincer flank", "Long recon", "Decoy lure", "Data tunnel"];
export function routesFor(objective: string, seed: string): Route[] {
  const rnd = rng("routes/" + seed + "/" + objective); const ids = ["route-a", "route-b", "route-c", "route-d", "route-e"];
  const best = Math.floor(rnd() * 5); const second = (best + 1 + Math.floor(rnd() * 4)) % 5;
  return ids.map((id, i) => { const q = i === best ? 0.86 + rnd() * 0.08 : i === second ? 0.64 + rnd() * 0.08 : 0.14 + rnd() * 0.3;
    return { id, label: ROUTE_LABELS[i], quality: r4(q), heuristic: r4(clamp(q + (rnd() - 0.5) * 0.3, 0.05, 1)) }; });
}
export interface HuntInput { objective?: string; seed?: string; rogue?: boolean; now: string; reputation?: Record<string, number> }
export function validateInput(i: HuntInput): string | null {
  const o = i.objective ?? DEFAULT_OBJECTIVE; if (typeof o !== "string" || !o.trim() || o.length > 200) return "objective must be 1..200 chars";
  if (i.seed !== undefined && (typeof i.seed !== "string" || !/^[A-Za-z0-9._-]{1,64}$/.test(i.seed))) return "seed must be 1..64 chars [A-Za-z0-9._-]";
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$/.test(i.now)) return "now must be an ISO timestamp";
  return null;
}
export function runHunt(i: HuntInput) {
  const err = validateInput(i); if (err) throw new Error(err);
  const objective = (i.objective ?? DEFAULT_OBJECTIVE).trim(); const seed = i.seed ?? "mindhive"; const rogue = !!i.rogue; const now = i.now;
  const roster = rogue ? [...ROSTER, ROGUE] : ROSTER;
  const reputationIn: Record<string, number> = Object.fromEntries(roster.map((h) => [h.id, r4(clamp(i.reputation?.[h.id] ?? 0.5, 0.05, 0.95))]));
  const routes = routesFor(objective, seed); const bestRoute = [...routes].sort((a, b) => b.quality - a.quality)[0].id; const decoy = [...routes].sort((a, b) => a.quality - b.quality)[0].id;
  // 1. auction
  const bidders: Bidder[] = roster.map((h) => ({ id: h.id, role: h.role, reputation: reputationIn[h.id], load: 0, claimedAffinity: h.rogue ? { recon: 1, probe: 1, strike: 1, flank: 1, verify: 1, crosscheck: 1, synthesize: 1 } : undefined }));
  const auction = runAuction(bidders, SUBTASKS);
  // 2. Ed25519 contracts + gated execution
  const alpha = deriveKey(seed, ALPHA); const keys = Object.fromEntries(roster.map((h) => [h.id, deriveKey(seed, h.id)]));
  const contracts = Object.fromEntries(roster.map((h) => [h.id, issueHunterContract({ seed, alpha, delegate: keys[h.id].party, role: h.role, task: (h.role + " for: " + objective).slice(0, 280), now })]));
  const pins = { [ALPHA]: alpha.party.fingerprint, ...Object.fromEntries(roster.map((h) => [h.id, keys[h.id].party.fingerprint])) };
  const gate = new ContractGate(contracts, pins); let ms = 0; const at = () => new Date(Date.parse(now) + (ms += 1500)).toISOString();
  for (const a of auction.awards) { const t = SUBTASKS.find((s) => s.id === a.subtask)!; gate.check(a.winner, { tool: t.tool, spendUsd: t.spendUsd, elapsedMs: ms }, at()); }
  gate.check("synth-1", { tool: "report.publish", external: true, elapsedMs: ms }, at());
  if (rogue) { gate.check(ROGUE.id, { tool: "wire.transfer", spendUsd: 2, elapsedMs: ms }, at()); gate.check(ROGUE.id, { tool: "model.infer", spendUsd: 50, elapsedMs: ms }, at()); }
  // 3. pheromone trails
  const foragers = roster.filter((h) => h.role === "scout" || h.role === "striker").map((h) => ({ id: h.id, rogue: h.rogue, decoy: h.rogue ? decoy : undefined }));
  const trails = runTrails(routes, foragers, DEFAULT_TRAIL, rng("trails/" + seed + "/" + objective + "/" + rogue));
  // 4. quorum: verifier audit evidence + votes
  const ar = rng("audit/" + seed + "/" + objective); const evidence = Object.fromEntries(routes.map((r) => [r.id, r4(mean([0, 1, 2].map(() => clamp(r.quality + (ar() - 0.5) * 0.1, 0, 1))))]));
  const votes: Vote[] = roster.map((h) => {
    if (h.rogue) return { hunter: h.id, role: h.role, route: decoy, confidence: 0.99, claimedQuality: 0.97, reputation: reputationIn[h.id] };
    const obs = trails.observations[h.id] ?? {};
    const score = (r: Route) => 0.5 * trails.shares[r.id] + 0.5 * (obs[r.id]?.length ? mean(obs[r.id]) : evidence[r.id]);
    const pick = [...routes].sort((a, b) => score(b) - score(a) || (a.id < b.id ? -1 : 1))[0];
    return { hunter: h.id, role: h.role, route: pick.id, confidence: r4(clamp(0.5 + trails.shares[pick.id], 0, 1)), claimedQuality: r4(obs[pick.id]?.length ? mean(obs[pick.id]) : evidence[pick.id]), reputation: reputationIn[h.id] };
  });
  const flags: Record<string, string[]> = {};
  for (const fl of auction.flags) (flags[fl.hunter] ??= []).includes("inflated_bid") || (flags[fl.hunter] ??= []).push("inflated_bid");
  for (const d of trails.deposits.filter((x) => !x.verified)) { const a = (flags[d.hunter] ??= []); if (!a.includes("rejected_deposits")) { const n = trails.deposits.filter((x) => x.hunter === d.hunter && !x.verified).length; if (n >= 3) a.push("rejected_deposits"); } }
  for (const c of gate.checks.filter((x) => x.decision === "deny")) { const a = (flags[c.hunter] ??= []); if (!a.includes("contract_denied")) a.push("contract_denied"); }
  for (const k of Object.keys(flags)) if (!flags[k].length) delete flags[k];
  const q = quorum(votes, evidence, { flags });
  const quarantinedIds = new Set(q.quarantined.map((x) => x.hunter));
  const hunters = roster.map((h) => ({ id: h.id, role: h.role, fingerprint: keys[h.id].party.fingerprint, reputation: reputationIn[h.id], load: auction.loads[h.id],
    wins: auction.awards.filter((a) => a.winner === h.id).map((a) => a.subtask), bestBid: Math.max(0, ...auction.awards.flatMap((a) => a.bids.filter((b) => b.hunter === h.id).map((b) => b.score))),
    quarantined: quarantinedIds.has(h.id), flags: flags[h.id] ?? [] }));
  const status = q.verdict !== "consensus" ? "no_quorum" : q.route === bestRoute ? "captured" : "consensus";
  const body = {
    format: HUNT_FORMAT, schemaVersion: 1 as const, objective, seed, rogue, createdAt: now,
    params: { trail: DEFAULT_TRAIL, quorumThreshold: q.threshold, roles: [...ROLES] },
    reputationIn, hunters, subtasks: SUBTASKS,
    auction: { mechanism: "contract-net/vickrey", awards: auction.awards, flags: auction.flags },
    pheromone: { routes: routes.map((r) => ({ ...r, weight: trails.weights[r.id], share: trails.shares[r.id] })), winner: trails.winner, history: trails.history,
      deposits: trails.deposits.length, verifiedDeposits: trails.deposits.filter((d) => d.verified).length, rejectedDeposits: trails.rejected },
    quorum: { verdict: q.verdict, route: q.route, support: q.support, threshold: q.threshold, n: q.n, f: q.f, tally: q.tally, reason: q.reason, evidence,
      votes: q.votes.map((v) => ({ hunter: v.hunter, route: v.route, confidence: v.confidence, claimedQuality: v.claimedQuality, weight: v.weight, suspicion: v.suspicion, quarantined: v.quarantined, reasons: v.reasons })), quarantined: q.quarantined },
    contractGate: { a2aEngine: "hellfire-a2a-contracts", issuer: alpha.party, pins, contracts: Object.values(contracts), checks: gate.checks, counts: gate.counts(),
      signatures: Object.fromEntries(Object.entries(gate.sigs).map(([k, v]) => [k, v.ok])) },
    outcome: { status, route: q.route, bestRoute, decoyRoute: decoy },
  };
  const id = "hunt-" + sha256(canonical(body)).slice(0, 12);
  return { ...body, id };
}
export type HuntBody = ReturnType<typeof runHunt>;
export type HuntTranscript = HuntBody & { integrity: { alg: "sha256"; digest: string } };
export function seal(b: HuntBody): HuntTranscript { return { ...b, integrity: { alg: "sha256", digest: sha256(canonical(b)) } }; }
export function hunt(i: HuntInput): HuntTranscript { return seal(runHunt(i)); }
export function schemaError(d: Record<string, unknown>): string | null {
  if (!d || typeof d !== "object" || Array.isArray(d)) return "not an object";
  if (d.format !== HUNT_FORMAT) return "format must be " + HUNT_FORMAT; if (d.schemaVersion !== 1) return "unsupported schemaVersion";
  if (typeof d.id !== "string" || !/^hunt-[0-9a-f]{12}$/.test(d.id)) return "bad id";
  if (typeof d.objective !== "string" || typeof d.seed !== "string" || typeof d.rogue !== "boolean" || typeof d.createdAt !== "string") return "bad objective/seed/rogue/createdAt";
  for (const k of ["hunters", "subtasks"]) if (!Array.isArray(d[k])) return "bad " + k;
  for (const k of ["auction", "pheromone", "quorum", "contractGate", "outcome", "reputationIn"]) if (!d[k] || typeof d[k] !== "object") return "missing " + k;
  const it = d.integrity as Record<string, unknown> | undefined; if (!it || it.alg !== "sha256" || typeof it.digest !== "string" || !/^[0-9a-f]{64}$/.test(it.digest)) return "missing integrity block";
  return null;
}
export interface VerifyResult { ok: boolean; reason?: string; digest?: string; transcript?: HuntTranscript }
/** schema -> canonical SHA-256 -> every embedded Ed25519 contract (signature + pinned keys) -> deterministic replay from seed must reproduce the same digest. */
export function verifyHunt(doc: unknown): VerifyResult {
  const d = doc as Record<string, unknown>; const se = schemaError(d); if (se) return { ok: false, reason: "schema: " + se };
  const t = d as unknown as HuntTranscript; const { integrity, ...body } = t; const digest = sha256(canonical(body));
  if (digest !== integrity.digest) return { ok: false, reason: "digest mismatch (hunt transcript was modified)", digest };
  const cg = t.contractGate as { contracts?: unknown[]; pins?: Record<string, string> };
  if (!Array.isArray(cg.contracts) || !cg.pins) return { ok: false, reason: "schema: contractGate.contracts missing", digest };
  for (const c of cg.contracts) { const v = a2a.verifyContract(c, cg.pins); if (!v.ok) return { ok: false, reason: "contract " + (c as { id?: string }).id + ": " + v.reason, digest }; }
  let replay: HuntBody; try { replay = runHunt({ objective: t.objective, seed: t.seed, rogue: t.rogue, now: t.createdAt, reputation: t.reputationIn }); } catch (e) { return { ok: false, reason: "replay failed: " + (e as Error).message, digest }; }
  if (sha256(canonical(replay)) !== digest) return { ok: false, reason: "replay mismatch (re-sealed transcript does not match a deterministic re-run of the hunt)", digest };
  return { ok: true, digest, transcript: t };
}
export function summary(t: HuntTranscript) {
  const cg = t.contractGate.counts; const routes = t.pheromone.routes;
  return { id: t.id, digest: t.integrity.digest, objective: t.objective, seed: t.seed, rogue: t.rogue, createdAt: t.createdAt, status: t.outcome.status, route: t.outcome.route,
    routeLabel: routes.find((r) => r.id === t.outcome.route)?.label ?? null, support: t.quorum.support, n: t.quorum.n, f: t.quorum.f, verdict: t.quorum.verdict,
    quarantined: t.quorum.quarantined.map((q) => q.hunter), gate: cg, trails: routes.map((r) => ({ id: r.id, label: r.label, weight: r.weight, share: r.share })),
    hunters: t.hunters.map((h) => ({ id: h.id, role: h.role, wins: h.wins, bestBid: h.bestBid, reputation: h.reputation, quarantined: h.quarantined, fingerprint: h.fingerprint })),
    votes: t.quorum.votes.map((v) => ({ hunter: v.hunter, route: v.route, weight: v.weight, quarantined: v.quarantined })), rejectedDeposits: t.pheromone.rejectedDeposits };
}

// Upgrade 4: Ed25519 A2A contract-gated pack execution. Wires straight into Module 15 (hellfire-a2a-contracts):
// every hunter holds a real Ed25519-signed delegation contract from the pack alpha, and every tool call + spend is run through
// verifyContract (signature + key pinning) and the deterministic policy evaluate() before it executes. Deny = not executed;
// require_human_approval = parked for a human, never executed. Keys are derived deterministically from the hunt seed so transcripts replay exactly.
import { createPrivateKey } from "node:crypto";
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { sha256 } from "./digest.ts";
import type { Role } from "./types.ts";
type A2A = typeof import("../../hellfire-a2a-contracts/src/index.ts");
type Contract = import("../../hellfire-a2a-contracts/src/types.ts").Contract;
type PartyKey = import("../../hellfire-a2a-contracts/src/types.ts").PartyKey;
type Verdict = import("../../hellfire-a2a-contracts/src/types.ts").Verdict;
const here = new URL(".", import.meta.url);
const roots = [process.env.HELLFIRE_A2A_SRC ? pathToFileURL(resolve(process.env.HELLFIRE_A2A_SRC) + "/").href : null, new URL("../../a2a-contracts/src/", here).href, new URL("../../hellfire-a2a-contracts/src/", here).href]
  .filter((x): x is string => !!x);
const root = roots.find((r) => existsSync(new URL("index.ts", r)));
if (!root) throw new Error("hellfire-a2a-contracts engine not found (looked in " + roots.join(", ") + ")");
export const A2A_ROOT = root;
export const a2a: A2A = await import(new URL("index.ts", root).href);
export const ALPHA = "pack-alpha";
const PKCS8_ED25519 = "302e020100300506032b657004220420";
export interface HunterKey { privatePem: string; party: PartyKey }
export function deriveKey(seed: string, agent: string): HunterKey {
  const raw = Buffer.from(sha256("hellfire.pack-hunt/ed25519/" + seed + "/" + agent), "hex");
  const pem = createPrivateKey({ key: Buffer.concat([Buffer.from(PKCS8_ED25519, "hex"), raw]), format: "der", type: "pkcs8" }).export({ format: "pem", type: "pkcs8" }) as string;
  const publicKey = a2a.keys.publicOfPrivate(pem);
  return { privatePem: pem, party: { agent, publicKey, fingerprint: a2a.keys.fingerprintOf(publicKey) } };
}
export const ROLE_BOUNDS: Record<Role, { budgetCapUsd: number; allowedTools: string[]; deniedTools: string[]; humanGateTools: string[] }> = {
  scout: { budgetCapUsd: 6, allowedTools: ["model.infer", "route.probe", "search.web"], deniedTools: ["payments.charge", "wire.transfer"], humanGateTools: ["email.send"] },
  striker: { budgetCapUsd: 12, allowedTools: ["asset.write", "model.infer", "route.strike"], deniedTools: ["payments.charge", "wire.transfer"], humanGateTools: ["social.post"] },
  verifier: { budgetCapUsd: 6, allowedTools: ["model.infer", "route.verify"], deniedTools: ["payments.charge", "wire.transfer"], humanGateTools: [] },
  synthesizer: { budgetCapUsd: 8, allowedTools: ["model.infer", "report.write"], deniedTools: ["payments.charge", "wire.transfer"], humanGateTools: ["report.publish"] },
};
/** Same body as a2a buildContract, but with a seed-derived nonce so the signed contract (Ed25519 is deterministic) replays byte-for-byte. */
export function issueHunterContract(o: { seed: string; alpha: HunterKey; delegate: PartyKey; role: Role; task: string; now: string; ttlSec?: number }): Contract {
  const b = ROLE_BOUNDS[o.role]; const ttl = o.ttlSec ?? 3600;
  const input = { issuer: o.alpha.party, delegate: o.delegate, task: o.task, budgetCapUsd: b.budgetCapUsd, allowedTools: b.allowedTools, deniedTools: b.deniedTools, humanGateTools: b.humanGateTools, ttlSec: ttl, maxWallTimeMs: 900000, now: o.now };
  const err = a2a.validateIssue(input); if (err) throw new Error(err);
  const nonce = sha256("nonce/" + o.seed + "/" + o.delegate.agent).slice(0, 32);
  const body: Contract = { format: "hellfire.a2a-contract", schemaVersion: 1, id: "ctr-" + sha256(nonce + o.alpha.party.fingerprint + o.delegate.fingerprint + o.now).slice(0, 12), task: o.task,
    issuer: o.alpha.party, delegate: o.delegate, bounds: { budgetCapUsd: b.budgetCapUsd, allowedTools: [...b.allowedTools].sort(), deniedTools: [...b.deniedTools].sort(), humanGateTools: [...b.humanGateTools].sort(), maxWallTimeMs: 900000, externalRequiresApproval: true },
    issuedAt: o.now, expiresAt: new Date(Date.parse(o.now) + ttl * 1000).toISOString(), nonce };
  return { ...body, integrity: a2a.keys.seal(body, o.alpha.privatePem, o.alpha.party) };
}
export interface GateCheck { hunter: string; contractId: string; tool: string; spendUsd: number; external: boolean; decision: Verdict["decision"]; reasons: string[]; executed: boolean; remainingUsd: number }
export class ContractGate {
  contracts: Record<string, Contract>; pins: Record<string, string>; spent: Record<string, number> = {}; checks: GateCheck[] = []; sigs: Record<string, { ok: boolean; reason?: string; digest?: string }> = {};
  constructor(contracts: Record<string, Contract>, pins: Record<string, string>) {
    this.contracts = contracts; this.pins = pins;
    for (const [h, c] of Object.entries(contracts)) { const v = a2a.verifyContract(c, pins); this.sigs[h] = { ok: v.ok, reason: v.reason, digest: v.digest }; this.spent[h] = 0; }
  }
  check(hunter: string, req: { tool: string; spendUsd?: number; elapsedMs?: number; external?: boolean }, now: string): GateCheck {
    const c = this.contracts[hunter]; if (!c) throw new Error("no contract for " + hunter);
    const sig = this.sigs[hunter];
    const v = a2a.evaluate(c, { status: "active", spentUsd: this.spent[hunter], signatureOk: sig.ok, signatureReason: sig.reason }, { tool: req.tool, spendUsd: req.spendUsd, elapsedMs: req.elapsedMs, external: req.external }, now);
    if (v.allowed) this.spent[hunter] = a2a.cents(this.spent[hunter] + v.spendUsd);
    const g: GateCheck = { hunter, contractId: c.id, tool: req.tool, spendUsd: v.spendUsd, external: !!req.external, decision: v.decision, reasons: v.reasons, executed: v.allowed, remainingUsd: a2a.cents(Math.max(0, c.bounds.budgetCapUsd - this.spent[hunter])) };
    this.checks.push(g); return g;
  }
  counts() { const c = { allow: 0, deny: 0, require_human_approval: 0, total: this.checks.length, signaturesVerified: Object.values(this.sigs).filter((s) => s.ok).length };
    for (const k of this.checks) c[k.decision]++; return c; }
}

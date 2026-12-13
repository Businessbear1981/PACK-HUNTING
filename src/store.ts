// Local store: <home>/registry.json (outcome-weighted reputation), hunts/*.hunt.json, latest.json, audit.jsonl (ids + hashes only).
// Home = HELLFIRE_PACK_HOME or <pkg>/data. Clock = HELLFIRE_PACK_NOW (ms) or now (rounded to the second).
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync, readdirSync } from "node:fs";
import { join, resolve } from "node:path";
import { ROSTER, ROGUE, hunt as runSealed, summary, verifyHunt, type HuntInput, type HuntTranscript } from "./hunt.ts";
import { HUNT_EXT } from "./types.ts";
import { r4, clamp } from "./rng.ts";
export const home = () => resolve(process.env.HELLFIRE_PACK_HOME || new URL("../data/", import.meta.url).pathname);
export const clock = () => new Date(process.env.HELLFIRE_PACK_NOW ? Number(process.env.HELLFIRE_PACK_NOW) : Math.floor(Date.now() / 1000) * 1000).toISOString();
interface Registry { format: "hellfire.pack-registry"; schemaVersion: 1; createdAt: string; hunts: number; reputation: Record<string, number> }
const reg = () => join(home(), "registry.json");
const atomic = (p: string, s: string) => { const t = p + ".tmp"; writeFileSync(t, s); renameSync(t, p); };
export function init(): Registry {
  mkdirSync(join(home(), "hunts"), { recursive: true }); if (existsSync(reg())) return JSON.parse(readFileSync(reg(), "utf8"));
  const r: Registry = { format: "hellfire.pack-registry", schemaVersion: 1, createdAt: clock(), hunts: 0, reputation: Object.fromEntries([...ROSTER, ROGUE].map((h) => [h.id, 0.5])) };
  atomic(reg(), JSON.stringify(r, null, 2) + "\n"); return r;
}
export function hunt(o: Omit<HuntInput, "now" | "reputation"> & { now?: string }): { transcript: HuntTranscript; file: string } {
  const r = init(); const t = runSealed({ ...o, now: o.now ?? clock(), reputation: r.reputation });
  const file = join(home(), "hunts", t.id + HUNT_EXT); atomic(file, JSON.stringify(t, null, 2) + "\n"); atomic(join(home(), "latest.json"), JSON.stringify({ id: t.id, file }) + "\n");
  // outcome-weighted reputation: consensus voters gain, quarantined hunters lose
  for (const v of t.quorum.votes) r.reputation[v.hunter] = r4(clamp((r.reputation[v.hunter] ?? 0.5) + (v.quarantined ? -0.2 : t.quorum.verdict === "consensus" && v.route === t.quorum.route ? 0.03 : -0.02), 0.05, 0.95));
  r.hunts++; atomic(reg(), JSON.stringify(r, null, 2) + "\n");
  appendFileSync(join(home(), "audit.jsonl"), JSON.stringify({ at: clock(), op: "hunt", id: t.id, digest: t.integrity.digest, status: t.outcome.status, quarantined: t.quorum.quarantined.map((q) => q.hunter) }) + "\n");
  return { transcript: t, file };
}
export function latest(): HuntTranscript | null { const p = join(home(), "latest.json"); if (!existsSync(p)) return null; try { const { file } = JSON.parse(readFileSync(p, "utf8")); return JSON.parse(readFileSync(file, "utf8")); } catch { return null; } }
export function verifyFile(path: string) { let doc: unknown; try { doc = JSON.parse(readFileSync(path, "utf8")); } catch (e) { return { ok: false, reason: "not valid JSON: " + (e as Error).message }; } return verifyHunt(doc); }
export function status() {
  const r = init(); const l = latest(); const files = existsSync(join(home(), "hunts")) ? readdirSync(join(home(), "hunts")).filter((x) => x.endsWith(HUNT_EXT)).length : 0;
  return { home: home(), hunts: r.hunts, files, reputation: r.reputation, roster: [...ROSTER, ROGUE].map((h) => ({ id: h.id, role: h.role, injectable: h.rogue })), latest: l ? summary(l) : null };
}

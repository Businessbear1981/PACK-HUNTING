// Upgrade 3: Byzantine weighted-majority quorum with rogue dissent detection.
// n hunters tolerate f = floor((n - 1) / 3) faulty ones. A vote is suspicious when its claimed quality contradicts the verifier's
// independent evidence for that route (|claim - evidence| > contradictionTol) or is a robust outlier (modified z-score via MAD > zMax).
// Prior flags (inflated bids, rejected pheromone deposits, contract denials) add suspicion. Suspicion >= 1 quarantines the hunter: weight 0.
// Verdict: consensus when the top route holds >= threshold (2/3) of the remaining weight and quarantined <= f; otherwise no_quorum.
import { median, r4 } from "./rng.ts";
export interface Vote { hunter: string; role: string; route: string; confidence: number; claimedQuality: number; reputation: number }
export interface QuorumOpts { threshold: number; contradictionTol: number; zMax: number; detect: boolean; flags: Record<string, string[]> }
export const DEFAULT_QUORUM: QuorumOpts = { threshold: 2 / 3, contradictionTol: 0.3, zMax: 3.5, detect: true, flags: {} };
export interface ScoredVote extends Vote { weight: number; suspicion: number; reasons: string[]; quarantined: boolean; z: number }
export interface QuorumResult { verdict: "consensus" | "no_quorum"; route: string | null; support: number; threshold: number; n: number; f: number;
  tally: Record<string, number>; quarantined: { hunter: string; reasons: string[] }[]; votes: ScoredVote[]; reason: string }
export function quorum(votes: Vote[], evidence: Record<string, number>, o: Partial<QuorumOpts> = {}): QuorumResult {
  const opt = { ...DEFAULT_QUORUM, ...o }; const n = votes.length; const f = Math.floor((n - 1) / 3);
  const claims = votes.map((v) => v.claimedQuality); const med = median(claims); const mad = median(claims.map((c) => Math.abs(c - med))) || 0.01;
  const scored: ScoredVote[] = votes.map((v) => {
    const reasons: string[] = []; let s = 0; const z = r4((0.6745 * Math.abs(v.claimedQuality - med)) / mad);
    if (opt.detect) {
      const ev = evidence[v.route];
      if (ev !== undefined && Math.abs(v.claimedQuality - ev) > opt.contradictionTol) { s += 1; reasons.push("contradiction: claims " + v.claimedQuality.toFixed(2) + " on " + v.route + " vs verified " + ev.toFixed(2)); }
      if (z > opt.zMax) { s += 0.5; reasons.push("outlier: modified z " + z.toFixed(1) + " > " + opt.zMax); }
      for (const fl of opt.flags[v.hunter] ?? []) { s += 0.25; reasons.push(fl); }
    }
    const quarantined = opt.detect && s >= 1;
    return { ...v, weight: quarantined ? 0 : r4(v.reputation * v.confidence), suspicion: r4(s), reasons, quarantined, z };
  });
  const tally: Record<string, number> = {}; for (const v of scored) tally[v.route] = r4((tally[v.route] ?? 0) + v.weight);
  const total = Object.values(tally).reduce((a, b) => a + b, 0); const top = Object.entries(tally).sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? -1 : 1))[0];
  const quarantined = scored.filter((v) => v.quarantined).map((v) => ({ hunter: v.hunter, reasons: v.reasons }));
  const support = total > 0 && top ? r4(top[1] / total) : 0;
  let verdict: QuorumResult["verdict"] = "consensus"; let reason = "weighted supermajority";
  if (quarantined.length > f) { verdict = "no_quorum"; reason = quarantined.length + " faulty > f=" + f + " tolerated"; }
  else if (!top || support < opt.threshold) { verdict = "no_quorum"; reason = "support " + support + " < " + r4(opt.threshold); }
  return { verdict, route: verdict === "consensus" ? top[0] : null, support, threshold: r4(opt.threshold), n, f, tally, quarantined, votes: scored, reason };
}

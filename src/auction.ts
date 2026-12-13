// Upgrade 1: Auction-based role specialization (Contract-Net announce/bid/award with Vickrey second-price clearing).
// bid = 0.6 * capability affinity + 0.3 * outcome-weighted reputation - 0.25 * current load. Claimed affinity is clamped to the
// role's published capability table (an attested capability), so an inflated bid cannot buy work; the inflation is flagged.
import { r4 } from "./rng.ts";
import type { Role, SubKind, Subtask } from "./types.ts";
export const AFFINITY: Record<Role, Record<SubKind, number>> = {
  scout: { recon: 0.95, probe: 0.85, strike: 0.2, flank: 0.35, verify: 0.3, crosscheck: 0.25, synthesize: 0.2 },
  striker: { recon: 0.3, probe: 0.5, strike: 0.95, flank: 0.9, verify: 0.2, crosscheck: 0.2, synthesize: 0.15 },
  verifier: { recon: 0.2, probe: 0.4, strike: 0.1, flank: 0.15, verify: 0.95, crosscheck: 0.9, synthesize: 0.4 },
  synthesizer: { recon: 0.15, probe: 0.2, strike: 0.05, flank: 0.1, verify: 0.45, crosscheck: 0.5, synthesize: 0.95 },
};
export const WEIGHTS = { affinity: 0.6, reputation: 0.3, load: 0.25 } as const;
export const MIN_AFFINITY = 0.3; // contract-net eligibility: only capable hunters bid
export interface Bidder { id: string; role: Role; reputation: number; load: number; claimedAffinity?: Partial<Record<SubKind, number>> }
export interface Bid { hunter: string; score: number; affinity: number }
export interface Award { subtask: string; kind: SubKind; winner: string; winningBid: number; price: number; runnerUp: string | null; bids: Bid[] }
export interface AuctionFlag { hunter: string; reason: string; subtask: string }
export const bidScore = (affinity: number, reputation: number, load: number) => r4(WEIGHTS.affinity * affinity + WEIGHTS.reputation * reputation - WEIGHTS.load * load);
/** Sequential single-item auctions in announcement order; each award adds the task's effort to the winner's load. */
export function runAuction(bidders: Bidder[], subtasks: Subtask[]): { awards: Award[]; loads: Record<string, number>; flags: AuctionFlag[] } {
  const loads: Record<string, number> = Object.fromEntries(bidders.map((b) => [b.id, b.load]));
  const awards: Award[] = []; const flags: AuctionFlag[] = [];
  for (const t of subtasks) {
    const bids: Bid[] = [];
    for (const b of bidders) {
      const attested = AFFINITY[b.role][t.kind]; const claimed = b.claimedAffinity?.[t.kind];
      if (claimed !== undefined && claimed > attested + 1e-9) flags.push({ hunter: b.id, reason: "inflated_bid: claimed " + claimed.toFixed(2) + " > attested " + attested.toFixed(2) + " for " + t.kind, subtask: t.id });
      if (attested < MIN_AFFINITY) continue;
      bids.push({ hunter: b.id, affinity: attested, score: bidScore(attested, b.reputation, loads[b.id]) });
    }
    bids.sort((x, y) => y.score - x.score || (x.hunter < y.hunter ? -1 : 1));
    if (!bids.length) throw new Error("no eligible bidder for " + t.id);
    const win = bids[0]; loads[win.hunter] = r4(loads[win.hunter] + t.effort);
    awards.push({ subtask: t.id, kind: t.kind, winner: win.hunter, winningBid: win.score, price: bids[1]?.score ?? 0, runnerUp: bids[1]?.hunter ?? null, bids });
  }
  return { awards, loads, flags };
}

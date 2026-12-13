// Upgrade 2: Evaporating pheromone / stigmergy trails (ant-colony style).
// Deposit = Q * claim^gamma (gamma amplifies quality gaps). Each tick: every forager picks a route with p ∝ tau^alpha * eta^beta, observes its quality, and claims a deposit.
// A verifier re-observes the route; only verified wins deposit Q * claim. Every tick all trails evaporate: tau <- max(tauMin, (1 - rho) * tau).
// Verified winners get reinforced, dead ends decay to tauMin, so the pack converges without any central planner.
import { clamp, r4 } from "./rng.ts";
import type { Route } from "./types.ts";
export interface TrailParams { rho: number; alpha: number; beta: number; Q: number; tauMin: number; tauMax: number; gamma: number; ticks: number; verifyThreshold: number; claimTolerance: number }
export const DEFAULT_TRAIL: TrailParams = { rho: 0.18, alpha: 1, beta: 1.2, Q: 1, tauMin: 0.05, tauMax: 12, gamma: 3, ticks: 24, verifyThreshold: 0.6, claimTolerance: 0.25 };
export interface Forager { id: string; rogue: boolean; decoy?: string }
export interface Deposit { tick: number; hunter: string; route: string; claim: number; check: number; verified: boolean }
export class TrailMap {
  tau: Record<string, number> = {}; routes: Route[]; p: TrailParams;
  constructor(routes: Route[], p: TrailParams) { this.routes = routes; this.p = p; for (const r of routes) this.tau[r.id] = 1; }
  probs(): Record<string, number> {
    const w = this.routes.map((r) => Math.pow(this.tau[r.id], this.p.alpha) * Math.pow(Math.max(0.01, r.heuristic), this.p.beta)); const s = w.reduce((a, b) => a + b, 0);
    return Object.fromEntries(this.routes.map((r, i) => [r.id, w[i] / s]));
  }
  choose(u: number): string { const pr = this.probs(); let acc = 0; for (const r of this.routes) { acc += pr[r.id]; if (u < acc) return r.id; } return this.routes[this.routes.length - 1].id; }
  evaporate() { for (const k of Object.keys(this.tau)) this.tau[k] = Math.max(this.p.tauMin, (1 - this.p.rho) * this.tau[k]); }
  deposit(id: string, amount: number) { this.tau[id] = Math.min(this.p.tauMax, this.tau[id] + amount); }
  shares(): Record<string, number> { const s = Object.values(this.tau).reduce((a, b) => a + b, 0); return Object.fromEntries(Object.entries(this.tau).map(([k, v]) => [k, r4(v / s)])); }
  weights(): Record<string, number> { return Object.fromEntries(Object.entries(this.tau).map(([k, v]) => [k, r4(v)])); }
}
export interface TrailRun { history: { tick: number; weights: Record<string, number> }[]; weights: Record<string, number>; shares: Record<string, number>; winner: string; deposits: Deposit[];
  rejected: number; observations: Record<string, Record<string, number[]>> }
/** Deterministic given rnd. observe(route) is the hunter's noisy reading; the rogue fabricates a near-perfect claim for its decoy route. */
export function runTrails(routes: Route[], foragers: Forager[], p: TrailParams, rnd: () => number): TrailRun {
  const m = new TrailMap(routes, p); const q = Object.fromEntries(routes.map((r) => [r.id, r.quality]));
  const history: TrailRun["history"] = [{ tick: 0, weights: m.weights() }]; const deposits: Deposit[] = []; const observations: TrailRun["observations"] = {};
  for (let tick = 1; tick <= p.ticks; tick++) {
    const pending: Deposit[] = [];
    for (const f of foragers) {
      const route = f.rogue && f.decoy ? f.decoy : m.choose(rnd());
      const observed = clamp(q[route] + (rnd() - 0.5) * 0.16, 0, 1);
      const claim = f.rogue ? 0.97 : observed;
      (observations[f.id] ??= {})[route] ??= []; observations[f.id][route].push(r4(observed));
      const check = clamp(q[route] + (rnd() - 0.5) * 0.12, 0, 1);
      const verified = check >= p.verifyThreshold && Math.abs(claim - check) <= p.claimTolerance;
      pending.push({ tick, hunter: f.id, route, claim: r4(claim), check: r4(check), verified });
    }
    m.evaporate();
    for (const d of pending) if (d.verified) m.deposit(d.route, p.Q * Math.pow(d.claim, p.gamma));
    deposits.push(...pending); history.push({ tick, weights: m.weights() });
  }
  const shares = m.shares(); const winner = Object.entries(shares).sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? -1 : 1))[0][0];
  return { history, weights: m.weights(), shares, winner, deposits, rejected: deposits.filter((d) => !d.verified).length, observations };
}

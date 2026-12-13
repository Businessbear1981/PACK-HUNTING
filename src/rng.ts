// Deterministic PRNG (mulberry32 seeded from SHA-256) + rounding helpers so transcripts are stable.
import { createHash } from "node:crypto";
export const seedInt = (s: string) => createHash("sha256").update(s).digest().readUInt32LE(0);
export function rng(seed: string): () => number {
  let a = seedInt(seed);
  return () => { a = (a + 0x6d2b79f5) | 0; let t = Math.imul(a ^ (a >>> 15), 1 | a); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}
export const r4 = (n: number) => Math.round(n * 1e4) / 1e4;
export const clamp = (n: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, n));
export const median = (a: number[]) => { if (!a.length) return 0; const s = [...a].sort((x, y) => x - y); const m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };
export const mean = (a: number[]) => (a.length ? a.reduce((x, y) => x + y, 0) / a.length : 0);

// Canonical JSON (recursively sorted keys, undefined dropped) + SHA-256.
import { createHash } from "node:crypto";
export const canonical = (v: unknown): string => {
  if (Array.isArray(v)) return "[" + v.map(canonical).join(",") + "]";
  if (v && typeof v === "object") return "{" + Object.keys(v).filter((k) => (v as Record<string, unknown>)[k] !== undefined).sort().map((k) => JSON.stringify(k) + ":" + canonical((v as Record<string, unknown>)[k])).join(",") + "}";
  return JSON.stringify(v);
};
export const sha256 = (b: string | Uint8Array) => createHash("sha256").update(b).digest("hex");

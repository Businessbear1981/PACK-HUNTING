// pack-hunt CLI: init | hunt --objective <text> [--seed S] [--rogue] [--json] [--out file] | verify <file> [--json] | status [--json]
import { copyFileSync } from "node:fs";
import * as S from "./store.ts";
import { summary } from "./hunt.ts";
const argv = process.argv.slice(2); const cmd = argv[0];
const flag = (n: string) => argv.includes("--" + n); const opt = (n: string) => { const i = argv.indexOf("--" + n); return i >= 0 ? argv[i + 1] : undefined; };
const out = (o: unknown) => console.log(JSON.stringify(o, null, 2));
function usage(code = 2) { console.error("pack-hunt - Hellfire Pack Hunting Mindhive (auction roles, pheromone trails, Byzantine quorum, Ed25519 contract gate)\n  pack-hunt init\n  pack-hunt hunt --objective <text> [--seed S] [--rogue] [--json] [--out file]\n  pack-hunt verify <file.hunt.json> [--json]\n  pack-hunt status [--json]"); process.exit(code); }
try {
  if (cmd === "init") { const r = S.init(); console.log("pack-hunt home " + S.home() + " · " + Object.keys(r.reputation).length + " hunters · " + r.hunts + " hunts"); }
  else if (cmd === "hunt") {
    const { transcript: t, file } = S.hunt({ objective: opt("objective"), seed: opt("seed"), rogue: flag("rogue") }); const o = opt("out"); if (o) copyFileSync(file, o);
    const s = summary(t);
    if (flag("json")) out({ ok: true, file, ...s });
    else { console.log("HUNT " + s.id + " · " + s.status.toUpperCase() + " · " + s.verdict + " on " + s.route + " (" + s.routeLabel + ") support " + (s.support * 100).toFixed(0) + "% · n=" + s.n + " f=" + s.f);
      for (const h of s.hunters) console.log("  " + (h.quarantined ? "QUARANTINED " : "") + h.id.padEnd(11) + h.role.padEnd(12) + "wins " + (h.wins.join(",") || "-") + " · rep " + h.reputation);
      console.log("  trails " + s.trails.map((r) => r.id + "=" + (r.share * 100).toFixed(0) + "%").join(" ") + " · rejected deposits " + s.rejectedDeposits);
      console.log("  Ed25519 gate · " + s.gate.allow + " allow · " + s.gate.deny + " deny · " + s.gate.require_human_approval + " human-gate · " + s.gate.signaturesVerified + " contracts verified");
      console.log("  sha256 " + s.digest + "\n  " + file); }
  } else if (cmd === "verify") {
    const p = argv[1]; if (!p) usage(); const v = S.verifyFile(p);
    if (flag("json")) out({ ok: v.ok, reason: v.reason, digest: v.digest }); else console.log(v.ok ? "VERIFIED " + p + " · sha256 " + v.digest + " · Ed25519 contracts ok · replay ok" : "REJECTED " + p + " · " + v.reason);
    process.exit(v.ok ? 0 : 1);
  } else if (cmd === "status") { const s = S.status(); if (flag("json")) out(s); else { console.log("pack-hunt · " + s.hunts + " hunts · home " + s.home); if (s.latest) console.log("latest " + s.latest.id + " · " + s.latest.status + " · " + s.latest.route + " · quarantined " + (s.latest.quarantined.join(",") || "none")); console.log("reputation " + Object.entries(s.reputation).map(([k, v]) => k + "=" + v).join(" ")); } }
  else usage(cmd ? 2 : 0);
} catch (e) { console.error("pack-hunt: " + (e as Error).message); process.exit(2); }

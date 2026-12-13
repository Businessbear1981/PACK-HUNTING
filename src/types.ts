// Hellfire OS Module 17: Pack Hunting Mindhive — shared types.
export const HUNT_FORMAT = "hellfire.pack-hunt";
export const HUNT_EXT = ".hunt.json";
export const ROLES = ["scout", "striker", "verifier", "synthesizer"] as const;
export type Role = (typeof ROLES)[number];
export const SUBKINDS = ["recon", "probe", "strike", "flank", "verify", "crosscheck", "synthesize"] as const;
export type SubKind = (typeof SUBKINDS)[number];
/** rogue is ground truth used only to drive the injected hunter's behaviour; detection never reads it. */
export interface HunterSpec { id: string; role: Role; rogue: boolean }
export interface Subtask { id: string; kind: SubKind; label: string; tool: string; spendUsd: number; effort: number }
export interface Route { id: string; label: string; quality: number; heuristic: number }

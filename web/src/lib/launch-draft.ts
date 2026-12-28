import type { RunTargetSelection } from "@/contracts";
import type { LineupPicks } from "@/components/team-lineup";

/** A benchmark launcher's picks, kept for one browser tab so a reload reopens the form as it was left. */
export interface LaunchDraft {
  readonly targets: readonly RunTargetSelection[];
  readonly rounds: number;
  readonly maxConcurrency: string | null;
  readonly useActiveSkill: boolean;
  readonly skillOverlay: { readonly overlayId: string; readonly compare: boolean };
  /** Null until picked, as the default depends on the tasks selected. */
  readonly automaticRetries: number | null;
  readonly runLane: string | null;
  readonly provisioning?: string;
  /** Seats picked for team tasks. */
  readonly lineup?: LineupPicks;
  readonly judge: { readonly backend: string; readonly model: string; readonly effort: string; readonly credentialId: string };
}

/** Which launcher on a benchmark's page the picks belong to. */
export type LaunchDraftPurpose = "tasks" | "prompts" | "campaign";

/** The session-storage slot for one user's launcher on one benchmark. */
export function launchDraftSlot(devUserId: string, sourceKey: string, purpose: LaunchDraftPurpose): string {
  return `ge.launch-draft.v1:${devUserId}:${sourceKey}:${purpose}`;
}

/** Whether *value* is an object, so its fields can be checked. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** *value* as a draft this version wrote, or null for anything else. */
// Review finding shown invalid (2026-11-11): only shapes are checked here. A stale lane, judge or card
// meets the launcher's existing refusals, a deleted overlay meets the server's SkillOverlayNotFound,
// and rounds and retries come only from this launcher's own 1-8 and 0-8 selects, its sole writer.
function parseDraft(value: unknown): LaunchDraft | null {
  if (!isRecord(value) || !isRecord(value.skillOverlay) || !isRecord(value.judge)) return null;
  const { targets, rounds, maxConcurrency, useActiveSkill, skillOverlay, automaticRetries, runLane, judge } = value;
  const shaped =
    Array.isArray(targets) && targets.every((target) => isRecord(target) && typeof target.harness === "string") &&
    Number.isSafeInteger(rounds) && (automaticRetries === null || Number.isSafeInteger(automaticRetries)) &&
    (maxConcurrency === null || typeof maxConcurrency === "string") &&
    typeof useActiveSkill === "boolean" &&
    typeof skillOverlay.overlayId === "string" && typeof skillOverlay.compare === "boolean" &&
    (runLane === null || typeof runLane === "string") &&
    (value.lineup === undefined || (isRecord(value.lineup) && isRecord(value.lineup.shared) && isRecord(value.lineup.own))) &&
    ["backend", "model", "effort", "credentialId"].every((field) => typeof judge[field] === "string");
  if (!shaped) return null;
  // Review finding shown invalid (2026-11-11): the casts trust fields past the checked shape because only
  // this launcher writes the slot, from its own typed state, so only a hand-edited entry could break them.
  // A stored freshness is not live, so validation falls back to the roster's own.
  const live = (targets as RunTargetSelection[]).map(
    (target) => Object.fromEntries(Object.entries(target).filter(([field]) => field !== "modelFreshness")) as RunTargetSelection,
  );
  return { ...(value as unknown as LaunchDraft), targets: live };
}

/** The draft in *slot*, or null when there is none, it is malformed, or storage is off. */
export function readLaunchDraft(slot: string): LaunchDraft | null {
  try {
    return parseDraft(JSON.parse(window.sessionStorage.getItem(slot) ?? "null"));
  } catch {
    return null;
  }
}

/** Keeps *draft* in *slot*; without storage the form starts empty after a reload. */
export function writeLaunchDraft(slot: string, draft: LaunchDraft): void {
  try {
    window.sessionStorage.setItem(slot, JSON.stringify(draft));
  } catch {
    // Storage may be off or full; the picks still hold for as long as the page stays open.
  }
}

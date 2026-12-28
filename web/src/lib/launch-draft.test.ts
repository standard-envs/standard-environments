import { afterEach, expect, it, vi } from "vitest";

import { launchDraftSlot, readLaunchDraft, writeLaunchDraft, type LaunchDraft } from "./launch-draft";

const SLOT = launchDraftSlot("dev-contributor", "custom:b1", "tasks");
/** A draft as the launcher writes it, with one OpenRouter target. */
const DRAFT: LaunchDraft = {
  targets: [{ harness: "claude-code", providerModelId: "deepseek/deepseek-v4.1-flash-1017", credentialId: "c1", credentialSource: "byo_api_key", harnessVersion: "2.1.322" }],
  rounds: 2, maxConcurrency: "4", useActiveSkill: false,
  skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "gcpbatch",
  judge: { backend: "codex", model: "gpt-5.6-sol", effort: "low", credentialId: "j1" },
};

afterEach(() => { vi.restoreAllMocks(); });

it("reads back what it wrote, without the stored model freshness", () => {
  const fresh = { ...DRAFT, targets: [{ ...DRAFT.targets[0]!, modelFreshness: "fresh" as const }] };
  writeLaunchDraft(SLOT, fresh);
  expect(readLaunchDraft(SLOT)).toEqual(DRAFT);
  expect(readLaunchDraft(launchDraftSlot("dev-contributor", "custom:b1", "prompts"))).toBeNull();
});

it("reopens on the seats picked for team tasks, with no retry count until one is picked", () => {
  const teams: LaunchDraft = { ...DRAFT, automaticRetries: null, provisioning: "SPOT",
    lineup: { shared: { seats: { lead: { credentialId: "c1" } } }, own: { t1: {} } } };
  writeLaunchDraft(SLOT, teams);
  expect(readLaunchDraft(SLOT)).toEqual(teams);
});

it("reads a draft saved while the launcher still had a continuation pick, without it", () => {
  const slot = launchDraftSlot("dev-contributor", "dataset:old", "tasks");
  window.sessionStorage.setItem(slot, JSON.stringify({ ...DRAFT, continuation: "on" }));

  const read = readLaunchDraft(slot);

  expect(read?.rounds).toBe(DRAFT.rounds);
  expect(read?.targets).toHaveLength(1);
});

it("reads a malformed or foreign value as no draft", () => {
  for (const stored of ["{", "[]", JSON.stringify({ ...DRAFT, rounds: "2" }), JSON.stringify({ ...DRAFT, targets: [{}] }),
    JSON.stringify({ ...DRAFT, lineup: "x" }), JSON.stringify({ ...DRAFT, lineup: { shared: {} } })]) {
    window.sessionStorage.setItem(SLOT, stored);
    expect(readLaunchDraft(SLOT)).toBeNull();
  }
});

it("reads none and writes nothing when the browser refuses storage", () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("storage off"); });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage off"); });
  expect(() => writeLaunchDraft(SLOT, DRAFT)).not.toThrow();
  expect(readLaunchDraft(SLOT)).toBeNull();
});

import { describe, expect, it } from "vitest";

import type { AgentRosterEntry } from "@/contracts";
import type { CampaignSetup } from "@/data/campaigns-client";

import { lockedTarget, seedTarget } from "./campaign-target";

// `web_search` and `max_turns` as `resolved_setup` stores them, through `str(value)`.
const setup: CampaignSetup = {
  harness: "codex",
  harnessVersion: "0.156.1",
  provider: "openai",
  model: "gpt-6-luna",
  reasoningEffort: "high",
  options: { web_search: "True", max_turns: "40", approval: "never" },
  nAttempts: 2,
  judge: {},
  lane: "gcpbatch",
  continueUntilBudget: null,
};

/** A roster row listing *ids* on its native route, with its launch options declared. */
function row(ids: readonly string[]): AgentRosterEntry {
  return {
    modelCatalog: { choices: ids },
    launchOptions: [
      { name: "web_search", kind: "bool", choices: [], source: "cli_flag" },
      { name: "max_turns", kind: "int", choices: [], source: "cli_flag" },
      { name: "approval", kind: "str", choices: [], source: "cli_flag" },
    ],
  } as unknown as AgentRosterEntry;
}

describe("a join's locked target", () => {
  it("seeds the card from the setup", () => {
    expect(seedTarget(setup)).toMatchObject({
      harness: "codex",
      providerModelId: "openai/gpt-6-luna",
      harnessVersion: "0.156.1",
    });
  });

  it("keeps the picked route and puts back what a route change moved", () => {
    const moved = { harness: "codex", providerModelId: "other-model", credentialId: "key", credentialSource: "byo_oauth" as const };

    expect(lockedTarget(moved, setup, row(["openai/gpt-6-luna"]))).toMatchObject({
      harness: "codex",
      providerModelId: "openai/gpt-6-luna",
      credentialId: "key",
      credentialSource: "byo_oauth",
      harnessVersion: "0.156.1",
    });
  });

  it("uses the catalog's spelling on a route that drops the provider", () => {
    expect(lockedTarget({ harness: "codex" }, setup, row(["gpt-6-luna"])).providerModelId).toBe("gpt-6-luna");
  });

  it("gives stored options back their declared kinds", () => {
    expect(lockedTarget({ harness: "codex" }, setup, row([])).options).toEqual({
      web_search: true,
      max_turns: 40,
      approval: "never",
      reasoning_effort: "high",
    });
  });

  it("marks a join to a campaign locked at the CLI's default, and only that one", /** A setup with no level keeps the default; one with a level does not. */ () => {
    const fallback = { ...setup, reasoningEffort: null };

    expect(lockedTarget({ harness: "codex" }, fallback, row([]))).toMatchObject({ keepsDefaultEffort: true });
    expect(lockedTarget({ harness: "codex" }, setup, row([])).keepsDefaultEffort).toBeUndefined();
  });

  it("reads a stored False as off", () => {
    const off = { ...setup, options: { web_search: "False" } };

    expect(lockedTarget({ harness: "codex" }, off, row([])).options).toMatchObject({ web_search: false });
  });
});

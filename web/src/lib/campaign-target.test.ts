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
  compacts: false,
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
  it("takes the campaign's compaction, whatever the card had picked", () => {
    const compacting = { ...setup, compacts: true };
    const off = { harness: "codex", compaction: false as const };

    expect(seedTarget(setup).compaction).toBe(false);
    expect(seedTarget(compacting)).not.toHaveProperty("compaction");
    expect(lockedTarget({ harness: "codex" }, setup, undefined).compaction).toBe(false);
    expect(lockedTarget(off, compacting, undefined)).not.toHaveProperty("compaction");
  });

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

  it("keeps an xAI model's native id when the choice catalog also lists its Harbor name", () => {
    const model = {
      providerModelId: "grok-4.7",
      harborModelName: "xai/grok-4.7",
      provider: "xai",
      displayName: "Grok 4.7",
      contextLength: null,
      inputModalities: ["text"],
      outputModalities: ["text"],
      supportedParameters: [],
      price: null,
      efforts: ["high"],
      isFree: false,
      available: true,
    };
    const grokSetup: CampaignSetup = {
      harness: "grok-build",
      harnessVersion: "1.0.77",
      provider: "xai",
      model: "grok-4.7",
      reasoningEffort: "high",
      options: {},
      nAttempts: 1,
      judge: {},
      lane: "gcpbatch",
      compacts: false,
    };
    const grokBuild = {
      name: "grok-build",
      state: "available",
      credentialProvider: "openrouter",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: "openrouter-key",
      satisfyingCredentialSource: "byo_api_key",
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openrouter", "xai"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: ["openrouter/grok-4.7"] },
      credentialChoices: [
        {
          credentialId: "xai-key",
          provider: "xai",
          kind: "oauth_subscription",
          source: "byo_oauth",
          label: "xAI",
          preferred: false,
          modelCatalog: {
            state: "credential_derived",
            choices: ["xai/grok-4.7"],
            freshness: "fresh",
            models: [model],
          },
        },
      ],
    } as unknown as AgentRosterEntry;

    expect(
      lockedTarget(
        { harness: "grok-build", credentialId: "xai-key", credentialSource: "byo_oauth" },
        grokSetup,
        grokBuild,
      ).providerModelId,
    ).toBe("grok-4.7");
  });

  it("gives stored options back their declared kinds", () => {
    expect(lockedTarget({ harness: "codex" }, setup, row([])).options).toEqual({
      web_search: true,
      max_turns: 40,
      approval: "never",
      reasoning_effort: "high",
    });
  });

  it("keeps a provider prefix that is part of the route's native model id", () => {
    const listed = row(["openrouter/openai/gpt-6-luna"]);
    const route = {
      ...listed,
      modelCatalog: {
        ...listed.modelCatalog,
        models: [{
          providerModelId: "openai/gpt-6-luna",
          harborModelName: "openrouter/openai/gpt-6-luna",
          displayName: "GPT 6 Luna",
          contextLength: null,
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: null,
          efforts: [],
          isFree: false,
          available: true,
        }],
      },
    };

    expect(lockedTarget({ harness: "codex" }, setup, route).providerModelId).toBe("openai/gpt-6-luna");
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

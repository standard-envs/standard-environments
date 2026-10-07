import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";

import { configuredRunRequest, judgeSelectionEnvironment } from "./run-setup";

// agy's judge list after the 2026-10-02 fold: one base, its tiers, no default tier.
const agy: JudgeSourceCatalog = {
  id: "agy",
  state: "live",
  models: [{ slug: "gemini-3.8-flash", efforts: ["high", "medium", "low"] }],
  label: "agy",
  credentialProvider: "antigravity",
  judgeSelector: "cli_name",
  credentialRequired: true,
};

describe("judgeSelectionEnvironment", () => {
  it("sends the agy judge tier the user picked", () => {
    expect(judgeSelectionEnvironment([agy], "agy", "gemini-3.8-flash", "low")).toEqual({
      REWARDKIT_JUDGE: "agy",
      REWARDKIT_MODEL: "gemini-3.8-flash",
      AGY_MODEL_EFFORT: "low",
    });
  });

  it("falls back to the first listed tier when none is picked", () => {
    expect(judgeSelectionEnvironment([agy], "agy", "gemini-3.8-flash", "")).toEqual({
      REWARDKIT_JUDGE: "agy",
      REWARDKIT_MODEL: "gemini-3.8-flash",
      AGY_MODEL_EFFORT: "high",
    });
  });
});

describe("configuredRunRequest and the compaction switch", () => {
  const ALIAS = "sh-0123abcd-qwen";
  // A roster row as `agentRosterFromWire` builds it for a self-hosted model.
  const goose: AgentRosterEntry = {
    name: "goose",
    state: "available",
    credentialKinds: [],
    compaction: true,
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["openai"],
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
      selfHostedSmokeProven: true,
    },
    modelCatalog: { state: "unknown", choices: [] },
    selfHostedModels: {
      state: "gateway_proven",
      freshness: "fresh",
      choices: [ALIAS],
      models: [
        {
          providerModelId: ALIAS,
          harborModelName: `openai/${ALIAS}`,
          displayName: "Qwen",
          contextLength: 40_553,
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: null,
          efforts: [],
          isFree: true,
          available: true,
        },
      ],
    },
  };
  const target: RunTargetSelection = {
    harness: "goose",
    providerModelId: ALIAS,
    gateway: "litellm",
  };
  const request = (roster: readonly AgentRosterEntry[], picked: RunTargetSelection) =>
    configuredRunRequest({
      roster,
      selectedTargets: [picked],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
    });

  it("sends compaction off only for the card that switched it off", () => {
    expect(request([goose], { ...target, compaction: false })).toMatchObject({
      gateway: "litellm",
      compaction: { goose: false },
    });
    expect(request([goose], target)).not.toHaveProperty("compaction");
  });

  it("carries each card's own choice when two cards differ", () => {
    const aider = { ...goose, name: "aider" };
    const order = configuredRunRequest({
      roster: [goose, aider],
      selectedTargets: [
        { ...target, compaction: false },
        { ...target, harness: "aider" },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
    });

    // goose is off and aider, left alone, is on: only the off card is stated.
    expect(order?.compaction).toEqual({ goose: false });
  });

  it("sends nothing for an off left on a card that no longer offers the switch", () => {
    const plain = { ...goose, compaction: false };
    expect(request([plain], { ...target, compaction: false })).not.toHaveProperty(
      "compaction",
    );
  });
});

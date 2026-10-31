import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";

import { configuredRunRequest, judgePickFromEnvironment, judgeSelectionEnvironment } from "./run-setup";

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

describe("judgePickFromEnvironment", () => {
  it("takes the longest route prefix a stored judge matches", () => {
    const sources: JudgeSourceCatalog[] = [
      { ...agy, id: "openai", judgeSelector: "provider_route", judgeRoutePrefix: "openai" },
      {
        ...agy,
        id: "cheaperinference",
        judgeSelector: "provider_route",
        judgeRoutePrefix: "openai/cheaperinference",
      },
    ];

    expect(judgePickFromEnvironment({ REWARDKIT_JUDGE: "openai/cheaperinference/glm-5" }, sources)).toEqual({
      backend: "cheaperinference",
      model: "glm-5",
      effort: "",
    });
  });
});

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

describe("configuredRunRequest for a gateway pick past the roster's embedded page", () => {
  /** One available catalog row, shaped as `agentRosterFromWire` builds it. */
  const row = (id: string, harbor: string) => ({
    providerModelId: id,
    harborModelName: harbor,
    displayName: id,
    contextLength: 200_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts: [],
    isFree: false,
    available: true,
  });
  // claude-code as production lists it: a subscription plus 200 of 440 gateway rows.
  const claudeCode: AgentRosterEntry = {
    name: "claude-code",
    state: "available",
    credentialProvider: "anthropic",
    credentialKinds: ["oauth_subscription"],
    satisfyingCredentialId: "cred-sub",
    satisfyingCredentialSource: "byo_oauth",
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["anthropic"],
      credentialChannel: "model_connection",
      gatewaySmokeProven: true,
      gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: ["claude-opus-5-5"],
      freshness: "fresh",
      models: [row("claude-opus-5-5", "anthropic/claude-opus-5-5")],
    },
    gatewayModels: {
      state: "gateway_proven",
      choices: ["acme/embedded"],
      freshness: "fresh",
      models: [row("acme/embedded", "openrouter/acme/embedded")],
      providerTotal: 440,
      truncated: true,
    },
  };
  // What the picker builds for a search row on this card: gateway, no credential.
  const picked: RunTargetSelection = {
    harness: "claude-code",
    providerModelId: "mistralai/mistral-large-4-0",
    gateway: "litellm",
    modelFreshness: "fresh",
  };

  it("launches it through the gateway, never as a native run", () => {
    const sent = configuredRunRequest({
      roster: [claudeCode],
      selectedTargets: [picked],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
    });

    expect(sent).toMatchObject({ gateway: "litellm", selection: [picked] });
    expect(sent).not.toHaveProperty("model");
  });
});


/** Gateway effort survives conversion to the shared submission request. */
it("serializes selected gateway effort for both benchmark and task submissions", () => {
  const agent: AgentRosterEntry = {
    name: "codex", state: "available", credentialKinds: [],
    routing: { classification: "shared-routing", acceptedProviders: ["openai"], credentialChannel: "model_connection", evidenceFreshness: "fresh", gatewaySmokeProven: true, gatewaySmokeModel: "openrouter/vendor/model" },
    modelCatalog: { state: "unknown", choices: [] },
    gatewayModels: { state: "gateway_proven", freshness: "fresh", choices: ["vendor/model"] },
  };
  const picked: RunTargetSelection = { harness: "codex", providerModelId: "vendor/model", gateway: "litellm", options: { reasoning_effort: "high" } };
  const request = configuredRunRequest({ roster: [agent], selectedTargets: [picked], judgeSources: [], judgeBackend: "", judgeModel: "", judgeEffort: "", judgeCredentialId: "", sandboxProvider: "docker" });
  expect(request).toMatchObject({ gateway: "litellm", agentOptions: { reasoning_effort: "high" } });
});

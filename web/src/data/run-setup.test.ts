import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import { JUDGE_SOURCE_LEVELS } from "@/data/judge-source-levels.fixture";

import type { Credential } from "@/contracts";

import {
  configuredRunRequest,
  credentialsForJudge,
  judgePickFromEnvironment,
  judgeRouteRefusal,
  judgeSelectionEnvironment,
} from "./run-setup";

// agy's judge list after the 2026-10-02 fold: one base, its tiers, no default tier.
const agy: JudgeSourceCatalog = {
  id: "agy",
  ...JUDGE_SOURCE_LEVELS["agy"],
  state: "live",
  models: [{ slug: "gemini-3.8-flash", efforts: ["high", "medium", "low"] }],
  label: "agy",
  credentialProvider: "antigravity",
  credentialKinds: ["oauth_subscription"],
  credentialRequired: true,
};

const cheaperinference: JudgeSourceCatalog = {
  ...agy,
  id: "cheaperinference",
  ...JUDGE_SOURCE_LEVELS["cheaperinference"],
  models: [{ slug: "glm-5.3-flash", efforts: [] }],
  credentialProvider: "cheaperinference",
  credentialRequired: false,
  judgeRoutePrefix: "openai/cheaperinference",
  ownKeyRoutePrefix: "openai/byok/cheaperinference",
  credentialKinds: ["api_key"],
};

describe("a judge on a saved API key", () => {
  it("takes the own-key route only when a key is picked", () => {
    expect(
      judgeSelectionEnvironment([cheaperinference], "cheaperinference", "glm-5.3-flash", "", "key-1"),
    ).toEqual({
      REWARDKIT_JUDGE: "openai/byok/cheaperinference/glm-5.3-flash",
      REWARDKIT_JUDGE_EFFORT: "medium",
    });
    expect(
      judgeSelectionEnvironment([cheaperinference], "cheaperinference", "glm-5.3-flash", ""),
    ).toEqual({
      REWARDKIT_JUDGE: "openai/cheaperinference/glm-5.3-flash",
      REWARDKIT_JUDGE_EFFORT: "medium",
    });
  });

  it("uses the gateway route for an OpenRouter key", () => {
    const openrouter: JudgeSourceCatalog = {
      ...cheaperinference,
      id: "openrouter",
      ...JUDGE_SOURCE_LEVELS["openrouter"],
      credentialProvider: "openrouter",
      credentialRequired: true,
      judgeRoutePrefix: "openrouter",
      ownKeyRoutePrefix: "openai/byok/openrouter",
    };

    expect(
      judgeSelectionEnvironment([openrouter], "openrouter", "anthropic/claude-opus-5-5", "", "key-1"),
    ).toEqual({
      REWARDKIT_JUDGE: "openai/byok/openrouter/anthropic/claude-opus-5-5",
      REWARDKIT_JUDGE_EFFORT: "medium",
    });
  });

  it("reads a stored own-key route back to its row and model", () => {
    expect(
      judgePickFromEnvironment(
        { REWARDKIT_JUDGE: "openai/byok/cheaperinference/glm-5.3-flash" },
        [{ ...agy, id: "openai", judgeRoutePrefix: "openai" }, cheaperinference],
      ),
    ).toEqual({ backend: "cheaperinference", model: "glm-5.3-flash", effort: "" });
  });

  it("does not ask for a gateway target once a key is picked", () => {
    const targets = [{ harness: "goose" }] as readonly RunTargetSelection[];

    expect(judgeRouteRefusal([cheaperinference], "cheaperinference", [], targets, "key-1")).toBeNull();
    expect(judgeRouteRefusal([cheaperinference], "cheaperinference", [], targets)).not.toBeNull();
  });

  it("lists only the kinds a row can run on", () => {
    const apiKey = { id: "a", provider: "anthropic", kind: "api_key" } as Credential;
    const signIn = { id: "b", provider: "anthropic", kind: "oauth_subscription" } as Credential;
    const anthropic: JudgeSourceCatalog = {
      ...agy,
      id: "anthropic",
      ...JUDGE_SOURCE_LEVELS["anthropic"],
      credentialProvider: "anthropic",
      credentialKinds: ["api_key"],
    };
    const claudeCode: JudgeSourceCatalog = {
      ...anthropic,
      id: "claude-code",
      ...JUDGE_SOURCE_LEVELS["claude-code"],
      credentialKinds: ["oauth_subscription", "api_key"],
    };

    expect(credentialsForJudge([apiKey, signIn], anthropic)).toEqual([apiKey]);
    expect(credentialsForJudge([apiKey, signIn], claudeCode)).toEqual([apiKey, signIn]);
  });

  it("lists nothing for a row that takes no credential", () => {
    // A self-hosted judge grades on the gateway; a stored endpoint key would be refused.
    const endpointKey = { id: "c", provider: "self_hosted", kind: "api_key" } as Credential;
    const selfHosted: JudgeSourceCatalog = {
      ...agy,
      id: "self-hosted",
      ...JUDGE_SOURCE_LEVELS["self-hosted"],
      credentialProvider: "self_hosted",
      credentialRequired: false,
      credentialKinds: [],
    };

    expect(credentialsForJudge([endpointKey], selfHosted)).toEqual([]);
  });
});

describe("judgePickFromEnvironment", () => {
  it("takes the longest route prefix a stored judge matches", () => {
    const sources: JudgeSourceCatalog[] = [
      { ...agy, id: "openai", judgeRoutePrefix: "openai" },
      {
        ...agy,
        id: "cheaperinference",
        ...JUDGE_SOURCE_LEVELS["cheaperinference"],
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

  it("starts at medium when none is picked and the model lists it (2026-11-10)", () => {
    expect(judgeSelectionEnvironment([agy], "agy", "gemini-3.8-flash", "")).toEqual({
      REWARDKIT_JUDGE: "agy",
      REWARDKIT_MODEL: "gemini-3.8-flash",
      AGY_MODEL_EFFORT: "medium",
    });
  });

  it("sends a claude-code judge's level and the routed judge's level by row", () => {
    const claude: JudgeSourceCatalog = {
      ...agy,
      id: "claude-code",
      ...JUDGE_SOURCE_LEVELS["claude-code"],
      models: [{ slug: "claude-opus-5-5", efforts: [] }],
    };
    expect(judgeSelectionEnvironment([claude], "claude-code", "claude-opus-5-5", "max")).toEqual({
      REWARDKIT_JUDGE: "claude-code",
      REWARDKIT_MODEL: "claude-opus-5-5",
      CLAUDE_CODE_MODEL_EFFORT: "max",
    });
    expect(
      judgePickFromEnvironment(
        { REWARDKIT_JUDGE: "openai/cheaperinference/glm-5", REWARDKIT_JUDGE_EFFORT: "high" },
        [cheaperinference],
      ),
    ).toEqual({ backend: "cheaperinference", model: "glm-5", effort: "high" });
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

  it("sends compaction on only for the card that switched it on", () => {
    expect(request([goose], { ...target, compaction: true })).toMatchObject({
      gateway: "litellm",
      compaction: { goose: true },
    });
    expect(request([goose], target)).not.toHaveProperty("compaction");
  });

  it("carries each card's own choice when two cards differ", () => {
    const aider = { ...goose, name: "aider" };
    const order = configuredRunRequest({
      roster: [goose, aider],
      selectedTargets: [
        { ...target, compaction: true },
        { ...target, harness: "aider" },
      ],
      judgeSources: [],
      judgeBackend: "",
      judgeModel: "",
      judgeEffort: "",
      judgeCredentialId: "",
      sandboxProvider: "docker",
    });

    // goose is on and aider, left alone, is off: only the on card is stated.
    expect(order?.compaction).toEqual({ goose: true });
  });

  it("sends nothing for an on left on a card that no longer offers the switch", () => {
    const plain = { ...goose, compaction: false };
    expect(request([plain], { ...target, compaction: true })).not.toHaveProperty(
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

  it.each(["vendor/m", "openrouter/vendor/m"])("sends the saved spelling %s and its key's effort through the task gateway", (id) => {
    const listed = { ...row("vendor/m", "openrouter/vendor/m"), provider: "openrouter", efforts: ["high", "low"] };
    const agent: AgentRosterEntry = {
      ...claudeCode,
      modelRoutes: [{ provider: "openrouter", credentialId: "cred-or", gateway: "litellm",
        catalog: { state: "gateway_proven", choices: ["vendor/m"], models: [listed], freshness: "fresh" } }],
      launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["high", "low"], source: "cli_flag",
        required: true, gatewayProviders: ["openrouter"] }],
    };
    const sent = configuredRunRequest({
      roster: [agent], selectedTargets: [{ ...picked, providerModelId: id, credentialId: "cred-or", options: { reasoning_effort: "high" } }],
      judgeSources: [], judgeBackend: "", judgeModel: "", judgeEffort: "", judgeCredentialId: "", sandboxProvider: "docker",
    });
    expect(sent).toMatchObject({ gateway: "litellm", credentialId: "cred-or", agentOptions: { reasoning_effort: "high" },
      selection: [{ harness: "claude-code", providerModelId: id, credentialId: "cred-or" }] });
    expect(sent).not.toHaveProperty("model");
  });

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

// Greptile 2026-11-28 said a listed Muse model launches by its bare id; the request carries `meta/`.
it("launches a listed Muse model by the meta/ name admission checks, not its bare picker id", () => {
  const model = {
    providerModelId: "muse-spark-1.3",
    harborModelName: "meta/muse-spark-1.3",
    displayName: "Muse Spark 1.3",
    contextLength: 1_000_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts: [],
    isFree: false,
    available: true,
  };
  const muse: AgentRosterEntry = {
    name: "muse-code",
    state: "available",
    credentialKinds: ["oauth_subscription", "api_key"],
    credentialProvider: "meta",
    routing: {
      classification: "subscription-cli",
      acceptedProviders: ["meta"],
      credentialChannel: "harbor_env",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", userListed: true },
    credentialChoices: [{
      credentialId: "meta-sign-in",
      provider: "meta",
      kind: "oauth_subscription",
      source: "byo_oauth",
      label: "Meta",
      preferred: true,
      modelCatalog: {
        state: "credential_derived",
        choices: [model.harborModelName],
        freshness: "fresh",
        userListed: true,
        models: [model],
      },
    }],
  };
  const picked: RunTargetSelection = {
    harness: "muse-code",
    providerModelId: model.providerModelId,
    credentialId: "meta-sign-in",
    credentialSource: "byo_oauth",
  };
  const request = configuredRunRequest({ roster: [muse], selectedTargets: [picked], judgeSources: [], judgeBackend: "", judgeModel: "", judgeEffort: "", judgeCredentialId: "", sandboxProvider: "docker" });
  expect(request).toMatchObject({ selection: "muse-code", model: "meta/muse-spark-1.3", credentialId: "meta-sign-in" });
});

it("sends a single-suffixed AGY model and its derived required effort once on ordinary launch", () => {
  const flashLow = {
    providerModelId: "gemini-3.8-flash-low",
    harborModelName: "antigravity/gemini-3.8-flash-low",
    displayName: "gemini-3.8-flash-low",
    contextLength: null,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts: ["low"],
    isFree: false,
    available: true,
  };
  const agy: AgentRosterEntry = {
    name: "antigravity-cli",
    state: "available",
    credentialKinds: ["api_proxy"],
    credentialProvider: "antigravity",
    routing: {
      classification: "subscription-cli",
      acceptedProviders: ["antigravity"],
      credentialChannel: "harbor_env",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: [flashLow.providerModelId],
      freshness: "fresh",
      models: [flashLow],
    },
    launchOptions: [{
      name: "reasoning_effort",
      kind: "enum",
      choices: ["high", "low", "medium"],
      source: "cli_flag",
      catalogField: "efforts",
      required: true,
    }],
  };
  const picked: RunTargetSelection = {
    harness: "antigravity-cli",
    providerModelId: flashLow.providerModelId,
    credentialId: "agy-proxy",
    options: { reasoning_effort: "low" },
  };
  const request = configuredRunRequest({
    roster: [agy],
    selectedTargets: [picked],
    judgeSources: [],
    judgeBackend: "",
    judgeModel: "",
    judgeEffort: "",
    judgeCredentialId: "",
    sandboxProvider: "docker",
  });
  expect(request).toMatchObject({
    selection: "antigravity-cli",
    model: "antigravity/gemini-3.8-flash-low",
    agentOptions: { reasoning_effort: "low" },
    credentialId: "agy-proxy",
  });
});

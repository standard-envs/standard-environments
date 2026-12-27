import { describe, expect, it } from "vitest";

import type {
  AgentCatalogModel,
  AgentRosterEntry,
  LaunchOption,
  RunTargetSelection,
} from "@/contracts";

import {
  carryLaunchOptions,
  fixedLaunchOptionValue,
  launchOptionChoices,
  launchOptionDefault,
  launchOptionRefusal,
  launchOptionRequired,
  offeredLaunchOptions,
  offersCompaction,
  pickedCatalogModel,
  withCompaction,
  withFixedLaunchOptions,
  withLaunchOption,
} from "./launch-options";

const effort: LaunchOption = {
  name: "reasoning_effort",
  kind: "enum",
  choices: ["low", "medium", "high", "xhigh"],
  source: "cli_flag",
  catalogField: "efforts",
};
const webSearch: LaunchOption = {
  name: "web_search",
  kind: "enum",
  choices: ["disabled", "cached", "live"],
  source: "cli_flag",
};
const maxTurns: LaunchOption = {
  name: "max_turns",
  kind: "int",
  choices: [],
  source: "cli_flag",
};
const stream: LaunchOption = {
  name: "stream",
  kind: "bool",
  choices: [],
  default: true,
  source: "env_var",
};

function catalogModel(providerModelId: string, efforts: string[] = []): AgentCatalogModel {
  return {
    providerModelId,
    harborModelName: `openai/${providerModelId}`,
    displayName: providerModelId,
    contextLength: null,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts,
    ...(efforts.length ? { defaultEffort: efforts[0] } : {}),
    isFree: false,
    available: true,
  };
}

const astra = catalogModel("gpt-6-astra", ["high", "xhigh"]);
const plain = catalogModel("gpt-5.5");
const codex: AgentRosterEntry = {
  name: "codex",
  state: "available",
  credentialProvider: "openai",
  credentialKinds: ["api_key"],
  satisfyingCredentialId: "cred-1",
  satisfyingCredentialSource: "byo_api_key",
  routing: {
    classification: "subscription-cli",
    acceptedProviders: ["openai"],
    credentialChannel: "model_connection",
    evidenceFreshness: "fresh",
  },
  modelCatalog: {
    state: "credential_derived",
    choices: ["gpt-6-astra", "gpt-5.5"],
    freshness: "fresh",
    models: [astra, plain],
  },
  launchOptions: [effort, webSearch, maxTurns, stream],
};
const target: RunTargetSelection = {
  harness: "codex",
  providerModelId: "gpt-6-astra",
  credentialId: "cred-1",
};

describe("launch option choices and defaults (launch-options layer 3)", () => {
  it("takes a catalog-bound option's vocabulary and default from the picked model", () => {
    expect(launchOptionChoices(effort, astra)).toEqual(["high", "xhigh"]);
    expect(launchOptionDefault(effort, astra)).toBe("high");
    expect(launchOptionChoices(effort, plain)).toEqual([]);
    expect(launchOptionChoices(effort)).toEqual([]);
  });

  it("uses Harbor's declared choices and default for every other option", () => {
    expect(launchOptionChoices(webSearch, astra)).toEqual(["disabled", "cached", "live"]);
    expect(launchOptionDefault(webSearch, astra)).toBeUndefined();
    expect(launchOptionDefault(stream)).toBe(true);
  });
});

describe("offeredLaunchOptions", () => {
  it("hides every option on a gateway route", () => {
    expect(
      offeredLaunchOptions(codex, { ...target, gateway: "litellm" }, astra),
    ).toEqual([]);
  });

  it("hides a catalog-bound option until the picked model lists a vocabulary", () => {
    expect(offeredLaunchOptions(codex, target, plain).map((o) => o.name)).toEqual([
      "web_search",
      "max_turns",
      "stream",
    ]);
    expect(offeredLaunchOptions(codex, target, astra).map((o) => o.name)).toEqual([
      "reasoning_effort",
      "web_search",
      "max_turns",
      "stream",
    ]);
  });

  it("offers nothing for an agent the roster lists without options", () => {
    const { launchOptions, ...bare } = codex;
    void launchOptions;
    expect(offeredLaunchOptions(bare, target, astra)).toEqual([]);
  });
});

describe("self-hosted effort", () => {
  const alias = "sh-00000001-local-demo";
  const other = "sh-00000002-local-demo";
  const current = { ...catalogModel(alias, ["low", "high", "max"]), provider: "self_hosted" };
  const empty = { ...catalogModel(other), provider: "self_hosted" };
  const agent: AgentRosterEntry = {
    ...codex,
    launchOptions: [{ ...effort, gatewayProviders: ["self_hosted"] }],
    selfHostedModels: {
      state: "gateway_proven", choices: [alias, other], freshness: "fresh", models: [current, empty],
    },
  };
  const local: RunTargetSelection = { harness: "codex", providerModelId: alias, gateway: "litellm" };

  it("offers the selected endpoint's shared levels and keeps the default optional", () => {
    const model = pickedCatalogModel(agent, local, true);
    expect(offeredLaunchOptions(agent, local, model)).toMatchObject([
      { choices: ["low", "high"], required: false },
    ]);
    expect(launchOptionRefusal(agent, local, model)).toBeNull();
    const second = { ...local, providerModelId: other };
    expect(offeredLaunchOptions(agent, second, pickedCatalogModel(agent, second, true))).toEqual([]);
    expect(launchOptionRefusal(agent, withLaunchOption(second, effort.name, "high"), empty)).toMatch(/cannot set/);
  });

  it("uses refreshed levels ahead of a carried row and cannot revive a delisted alias", () => {
    const pick = { ...local, gatewayCatalogModel: { ...current, efforts: ["xhigh"] },
      options: { reasoning_effort: "xhigh" } };
    const refreshed = pickedCatalogModel(agent, pick, true);
    expect(carryLaunchOptions(agent, pick, local)).toEqual({ ...local, options: pick.options });
    expect(carryLaunchOptions(agent, pick, { ...local, providerModelId: other })).not.toHaveProperty("options");
    expect(launchOptionRefusal(agent, pick, refreshed)).toMatch(/does not accept xhigh/);
    expect(pickedCatalogModel({ ...agent, selfHostedModels: undefined }, pick, true)).toBeUndefined();
    expect(pickedCatalogModel({ ...agent, selfHostedModels: {
      ...agent.selfHostedModels!, freshness: "unavailable",
    } }, pick, true)).toBeUndefined();
  });
});

describe("withLaunchOption", () => {
  it("sets, replaces and clears one option, dropping the key when empty", () => {
    const set = withLaunchOption(target, "reasoning_effort", "xhigh");
    expect(set.options).toEqual({ reasoning_effort: "xhigh" });
    const two = withLaunchOption(set, "max_turns", 12);
    expect(two.options).toEqual({ reasoning_effort: "xhigh", max_turns: 12 });
    const one = withLaunchOption(two, "reasoning_effort", undefined);
    expect(one.options).toEqual({ max_turns: 12 });
    expect(withLaunchOption(one, "max_turns", "")).toEqual(target);
  });
});

describe("carryLaunchOptions", () => {
  const chosen = {
    ...target,
    options: { reasoning_effort: "xhigh", web_search: "live", max_turns: 3 },
  };

  it("keeps every option when the model stays", () => {
    expect(carryLaunchOptions(codex, chosen, { ...target }).options).toEqual(
      chosen.options,
    );
  });

  it("resets only catalog-bound options on a model change", () => {
    expect(
      carryLaunchOptions(codex, chosen, { ...target, providerModelId: "gpt-5.5" })
        .options,
    ).toEqual({ web_search: "live", max_turns: 3 });
  });

  it("drops every option when the target moves to a gateway route", () => {
    expect(
      carryLaunchOptions(codex, chosen, { harness: "codex", gateway: "litellm" }),
    ).toEqual({ harness: "codex", gateway: "litellm" });
  });
});

describe("launchOptionRefusal", () => {
  it("accepts declared options with fitting values", () => {
    expect(
      launchOptionRefusal(
        codex,
        { ...target, options: { reasoning_effort: "xhigh", max_turns: 3, stream: false } },
        astra,
      ),
    ).toBeNull();
    expect(launchOptionRefusal(codex, target, astra)).toBeNull();
  });

  it("refuses an option the agent does not declare", () => {
    expect(
      launchOptionRefusal(codex, { ...target, options: { test_cmd: "make" } }, astra),
    ).toBe("codex does not accept launch option test_cmd.");
  });

  it("refuses options on a gateway route", () => {
    expect(
      launchOptionRefusal(
        codex,
        { ...target, gateway: "litellm", options: { web_search: "live" } },
        astra,
        true,
      ),
    ).toBe("codex cannot set web search on this route.");
  });

  it("refuses a catalog-bound value the picked model does not offer", () => {
    expect(
      launchOptionRefusal(codex, { ...target, options: { reasoning_effort: "low" } }, astra),
    ).toBe("reasoning_effort low is not offered for gpt-6-astra.");
    // Without a catalog match the server's vocabulary is the rule.
    expect(
      launchOptionRefusal(codex, { ...target, options: { reasoning_effort: "low" } }),
    ).toBeNull();
  });

  it("needs a level from a CLI's own list for any model, listed or not", () => {
    const ownList: LaunchOption = { ...effort, catalogField: undefined, required: true };
    const claude: AgentRosterEntry = { ...codex, name: "claude-code", launchOptions: [ownList] };
    const pick: RunTargetSelection = { ...target, harness: "claude-code", providerModelId: "claude-haiku-5-5" };

    expect(launchOptionRequired(ownList, plain)).toBe(true);
    expect(launchOptionRefusal(claude, pick)).toBe(
      "claude-haiku-5-5 needs a reasoning effort; pick one of its tiers.",
    );
    expect(launchOptionRefusal(claude, { ...pick, options: { reasoning_effort: "medium" } })).toBeNull();
  });

  it("asks no level of a join to a campaign locked at the CLI's default", /** The lock decides the level, so the launcher asks for none. */ () => {
    const ownList: LaunchOption = { ...effort, catalogField: undefined, required: true };
    const claude: AgentRosterEntry = { ...codex, name: "claude-code", launchOptions: [ownList] };
    const pick: RunTargetSelection = {
      ...target, harness: "claude-code", providerModelId: "claude-haiku-5-5", keepsDefaultEffort: true,
    };

    expect(launchOptionRefusal(claude, pick)).toBeNull();
  });

  it("sends a tier-bound CLI on a direct OpenRouter target to the gateway", () => {
    const bound: LaunchOption = { ...effort, required: true };
    const routed: AgentRosterEntry = {
      ...codex,
      credentialProvider: "openrouter",
      launchOptions: [bound],
    };
    const pick: RunTargetSelection = { ...target, providerModelId: "gpt-6-astra" };
    const direct = "gpt-6-astra needs a reasoning effort; a direct OpenRouter target cannot carry one, so launch it through the gateway";

    expect(launchOptionRefusal(routed, pick, astra)).toBe(`${direct}.`);
    expect(launchOptionRefusal(routed, pick, astra, false, false)).toBe(
      `${direct}, one target per launch.`,
    );
    // A CLI's own list of levels is still the native refusal's, as on the server.
    const ownList: LaunchOption = { ...effort, catalogField: undefined, required: true };
    expect(launchOptionRefusal({ ...routed, launchOptions: [ownList] }, pick, astra)).toBe(
      "gpt-6-astra needs a reasoning effort; pick one of its tiers.",
    );
  });

  it("needs a tier for a model that lists tiers, even one naming a default", () => {
    const flash: AgentCatalogModel = {
      ...catalogModel("gemini-3.8-flash", ["high", "medium", "low"]),
      defaultEffort: undefined,
    };
    const agyEffort: LaunchOption = { ...effort, required: true };
    const agy: AgentRosterEntry = {
      ...codex,
      name: "antigravity-cli",
      launchOptions: [agyEffort],
    };
    const pick: RunTargetSelection = {
      ...target,
      harness: "antigravity-cli",
      providerModelId: "gemini-3.8-flash",
    };

    expect(launchOptionRequired(agyEffort, flash)).toBe(true);
    expect(launchOptionRequired(agyEffort, astra)).toBe(true); // a model default is no choice
    expect(launchOptionRequired(agyEffort, plain)).toBe(false); // no tiers at all
    // Only an option the server marks required is held to a tier.
    expect(launchOptionRequired(effort, flash)).toBe(false);
    expect(launchOptionRequired(effort, astra)).toBe(false);
    expect(launchOptionRefusal(agy, pick, flash)).toBe(
      "gemini-3.8-flash needs a reasoning effort; pick one of its tiers.",
    );
    expect(
      launchOptionRefusal(agy, { ...pick, options: { reasoning_effort: "high" } }, flash),
    ).toBeNull();
  });

  it("refuses a value outside a declared enum and a non-integer count", () => {
    expect(
      launchOptionRefusal(codex, { ...target, options: { web_search: "sometimes" } }),
    ).toBe("Launch option web_search does not accept sometimes.");
    expect(
      launchOptionRefusal(codex, { ...target, options: { max_turns: 2.5 } }),
    ).toBe("Launch option max_turns needs a whole number.");
    expect(
      launchOptionRefusal(codex, { ...target, options: { stream: "yes" } }),
    ).toBe("Launch option stream is on or off.");
  });
});

/** An own-key OpenRouter listing row that the cut-short gateway page lacks. */
const DEEPSEEK = "openrouter/deepseek/deepseek-v4.1-flash-1017";
const deepseek: AgentCatalogModel = {
  ...catalogModel(DEEPSEEK, ["high", "low", "none"]),
  harborModelName: DEEPSEEK,
  provider: "openrouter",
};
const claudeEffort: LaunchOption = {
  name: "reasoning_effort",
  kind: "enum",
  choices: ["low", "medium", "high", "xhigh", "max"],
  source: "cli_flag",
  required: true,
  gatewayProviders: ["openrouter"],
};
const claudeCode: AgentRosterEntry = {
  ...codex,
  name: "claude-code",
  launchOptions: [claudeEffort],
  gatewayModels: {
    state: "gateway_proven",
    choices: [],
    freshness: "fresh",
    models: [catalogModel("openrouter/vendor/gw")],
    providerTotal: 739,
    truncated: true,
  },
  modelRoutes: [
    {
      provider: "openrouter",
      credentialId: "cred-or",
      gateway: "litellm",
      catalog: { state: "gateway_proven", choices: [DEEPSEEK], freshness: "fresh", models: [deepseek] },
    },
  ],
};
const ownKeyPick: RunTargetSelection = {
  harness: "claude-code",
  providerModelId: DEEPSEEK,
  gateway: "litellm",
  credentialId: "cred-or",
  credentialSource: "byo_api_key",
};

describe("pickedCatalogModel", () => {
  it("takes a saved Harbor name's tiers from its own key before the public row", () => {
    const listed = { ...deepseek, providerModelId: "deepseek/deepseek-v4.1-flash-1017" };
    const route = claudeCode.modelRoutes![0];
    const row = {
      ...claudeCode,
      modelRoutes: [{ ...route, catalog: { ...route.catalog, choices: [listed.providerModelId], models: [listed] } }],
      gatewayModels: { ...claudeCode.gatewayModels!, models: [{ ...deepseek, efforts: ["medium"] }] },
    };
    const pick = { ...ownKeyPick, credentialSource: undefined };
    const model = pickedCatalogModel(row, pick, true);
    expect(model?.efforts).toEqual(["high", "low", "none"]);
    expect(launchOptionRefusal(row, pick, model)).toBe(`${DEEPSEEK} needs a reasoning effort; pick one of its tiers.`);
    expect(launchOptionRefusal(row, { ...pick, options: { reasoning_effort: "high" } }, model)).toBeNull();
    expect(launchOptionRefusal(row, { ...pick, options: { reasoning_effort: "medium" } }, model)).toMatch(/does not accept/);
  });

  it("does not carry the previous key's tiers onto an equal spelling on another key", () => {
    const previous = { ...ownKeyPick, gatewayCatalogModel: deepseek, options: { reasoning_effort: "high" } };
    const next = carryLaunchOptions(claudeCode, previous, { ...ownKeyPick, credentialId: "other" });
    expect(next.gatewayCatalogModel).toBeUndefined();
    expect(next.options).toBeUndefined();
  });

  it("reads a gateway pick's row from the own-key route its credential names", () => {
    expect(pickedCatalogModel(claudeCode, ownKeyPick, true)).toBe(deepseek);
    expect(pickedCatalogModel(claudeCode, { ...ownKeyPick, credentialId: undefined }, true)).toBeUndefined();
  });

  it("prefers the row the pick carried, and reads a native pick from the native catalog", () => {
    const carried = { ...deepseek, efforts: ["high"] };
    expect(pickedCatalogModel(claudeCode, { ...ownKeyPick, gatewayCatalogModel: carried }, true)).toBe(carried);
    expect(pickedCatalogModel(codex, target, false)).toBe(astra);
  });
});

describe("launchOptionRefusal for a gateway pick with no catalog row in hand", () => {
  const pick = { ...ownKeyPick, options: { reasoning_effort: "high" } };

  it("leaves an option some gateway takes to admission, whatever the id's shape", () => {
    expect(launchOptionRefusal(claudeCode, pick, undefined, true)).toBeNull();
    // The platform page lists OpenRouter rows by bare id, such as `aion-labs/aion-2.0`.
    expect(
      launchOptionRefusal(claudeCode, { ...pick, providerModelId: "deepseek/deepseek-v4.1-flash-1017" }, undefined, true),
    ).toBeNull();
  });

  it("names an option no gateway takes, and one the row's provider cannot take", () => {
    const turns: LaunchOption = { ...maxTurns, choices: [] };
    const claude = { ...claudeCode, launchOptions: [claudeEffort, turns] };
    expect(launchOptionRefusal(claude, { ...pick, options: { max_turns: 3 } }, undefined, true)).toBe(
      "claude-code cannot set max turns on this route.",
    );
    expect(
      launchOptionRefusal(claude, pick, { ...deepseek, provider: "cheaperinference" }, true),
    ).toBe("claude-code cannot set reasoning effort on this route.");
  });

  it("holds a carried row to its tiers", () => {
    expect(launchOptionRefusal(claudeCode, ownKeyPick, deepseek, true)).toBe(
      `${DEEPSEEK} needs a reasoning effort; pick one of its tiers.`,
    );
    expect(launchOptionRefusal(claudeCode, pick, deepseek, true)).toBeNull();
    expect(
      launchOptionRefusal(claudeCode, { ...pick, options: { reasoning_effort: "max" } }, deepseek, true),
    ).toBe("Launch option reasoning_effort does not accept max.");
  });
});

describe("the compaction switch", () => {
  const ALIAS = "sh-0123abcd-qwen";
  const windowed = { ...catalogModel(ALIAS), contextLength: 40_553 };
  const goose: AgentRosterEntry = {
    ...codex,
    name: "goose",
    compaction: true,
    selfHostedModels: {
      state: "gateway_proven",
      freshness: "fresh",
      choices: [ALIAS, "sh-0123abcd-bare"],
      models: [windowed, catalogModel("sh-0123abcd-bare")],
    },
  };
  const picked: RunTargetSelection = {
    harness: "goose",
    providerModelId: ALIAS,
    gateway: "litellm",
  };

  it("is offered for a self-hosted model with a context window on an agent that takes a setting", () => {
    expect(offersCompaction(goose, picked)).toBe(true);
  });

  it("is offered for any provider's gateway model that lists a window", () => {
    const qwen = { ...catalogModel("qwen/qwen3.6-27b"), contextLength: 131_072 };
    const hosted = { ...goose, gatewayModels: { state: "gateway_proven" as const, freshness: "fresh" as const, choices: [qwen.providerModelId], models: [qwen] } };
    expect(offersCompaction(hosted, { ...picked, providerModelId: qwen.providerModelId })).toBe(true);
    // A pick kept past the roster's page carries its own row and window.
    expect(
      offersCompaction(goose, { ...picked, providerModelId: "qwen/far", gatewayCatalogModel: { ...qwen, providerModelId: "qwen/far" } }),
    ).toBe(true);
  });

  it("is not offered without the agent's flag, a window, or a gateway route", () => {
    expect(offersCompaction({ ...goose, compaction: false }, picked)).toBe(false);
    expect(
      offersCompaction(goose, { ...picked, providerModelId: "sh-0123abcd-bare" }),
    ).toBe(false);
    expect(offersCompaction(goose, { ...picked, providerModelId: "gpt-5.5" })).toBe(false);
    expect(offersCompaction(goose, { harness: "goose", providerModelId: ALIAS })).toBe(false);
    expect(offersCompaction(undefined, picked)).toBe(false);
  });

  it("is not offered when the model's context length is outside the row's range", () => {
    // The fixture model states 40,553: inside a row with no bounds, outside these two.
    expect(offersCompaction({ ...goose, compactionLeastContext: 74_445 }, picked)).toBe(
      false,
    );
    expect(offersCompaction({ ...goose, compactionMostContext: 16_000 }, picked)).toBe(
      false,
    );
    expect(
      offersCompaction(
        { ...goose, compactionLeastContext: 16_000, compactionMostContext: 142_222 },
        picked,
      ),
    ).toBe(true);
  });

  it("stores on on the target and off as absent", () => {
    const on = withCompaction(picked, true);
    expect(on).toEqual({ ...picked, compaction: true });
    expect(withCompaction(on, false)).toEqual(picked);
  });

  it("stays on when the card's target is rebuilt for another model", () => {
    expect(
      carryLaunchOptions(goose, withCompaction(picked, true), {
        harness: "goose",
        providerModelId: "sh-0123abcd-bare",
        gateway: "litellm",
      }),
    ).toEqual({
      harness: "goose",
      providerModelId: "sh-0123abcd-bare",
      gateway: "litellm",
      compaction: true,
    });
  });
});

/** Gateway effort follows the model catalog and harness capability intersection. */
describe("OpenRouter reasoning", () => {
  const model: AgentCatalogModel = {
    ...catalogModel("anthropic/claude-haiku-5.5"),
    provider: "openrouter",
    supportedParameters: ["reasoning", "reasoning_effort"],
    efforts: ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
  };
  const agent = { ...codex, launchOptions: [
    { ...effort, gatewayProviders: ["openrouter"] }, webSearch,
  ] };
  const pick = { harness: "codex", providerModelId: model.providerModelId, gateway: "litellm" as const };

  /** Only mutually supported effort values can be selected. */
  it("offers only the effort values shared by the model and harness", () => {
    const options = offeredLaunchOptions(agent, pick, model);
    expect(options).toHaveLength(1);
    expect(launchOptionChoices(options[0], model)).toEqual(["low", "medium", "high", "xhigh"]);
    expect(launchOptionDefault(options[0], model)).toBeUndefined();
    expect(launchOptionRefusal(agent, { ...pick, options: { reasoning_effort: "high" } }, model)).toBeNull();
    expect(launchOptionRefusal(agent, { ...pick, options: { reasoning_effort: "max" } }, model)).not.toBeNull();
  });

  /** A gateway route that can pass a level is held to the same rule as a native one. */
  it("needs a tier on a gateway route that can pass one", () => {
    expect(launchOptionRefusal(agent, pick, model)).toBe(
      "anthropic/claude-haiku-5.5 needs a reasoning effort; pick one of its tiers.",
    );
  });

  /** Unadvertised capabilities never become gateway options. */
  it("refuses unsupported models and unrelated gateway options", () => {
    expect(offeredLaunchOptions(agent, pick, { ...model, efforts: [] })).toEqual([]);
    expect(offeredLaunchOptions(agent, pick, { ...model, provider: "cheaperinference" })).toEqual([]);
    expect(launchOptionRefusal(agent, { ...pick, options: { web_search: "live" } }, model)).not.toBeNull();
  });

  /** Fresh capabilities remove a previously valid effort selection. */
  it("uses refreshed metadata and drops an effort the model no longer offers", () => {
    const previous = { ...pick, gatewayCatalogModel: model, options: { reasoning_effort: "high" } };
    const fresh = { ...model, efforts: ["low"] };
    const rebuilt = carryLaunchOptions(agent, previous, { ...pick, gatewayCatalogModel: fresh });
    expect(rebuilt.gatewayCatalogModel).toEqual(fresh);
    expect(rebuilt.options).toBeUndefined();
  });

  /** Catalog refresh preserves a valid selection and new available choices. */
  it("keeps valid effort while retaining newly advertised choices", () => {
    const previous = { ...pick, gatewayCatalogModel: { ...model, efforts: ["high"] }, options: { reasoning_effort: "high" } };
    const rebuilt = carryLaunchOptions(agent, previous, { ...pick, gatewayCatalogModel: model });
    expect(rebuilt.gatewayCatalogModel).toEqual(model);
    expect(rebuilt.options).toEqual(previous.options);
  });

  /** Carry effort only while model and route identity stay unchanged. */
  it("keeps an unchanged gateway selection but resets effort across model or route changes", () => {
    const chosen = { ...pick, options: { reasoning_effort: "high" } };
    expect(carryLaunchOptions(agent, chosen, pick).options).toEqual(chosen.options);
    expect(carryLaunchOptions(agent, chosen, { ...pick, providerModelId: "another/model" }).options).toBeUndefined();
    expect(carryLaunchOptions(agent, chosen, { ...pick, gateway: undefined }).options).toBeUndefined();
  });
});

/** A free-string effort offers the picked model's tiers whole on a gateway route. */
describe("pass-through reasoning (mini-swe-agent, swe-agent)", () => {
  // The roster's shape for an effort Harbor declares as a free string: no list of
  // its own, bound to the catalog (`ge_core.harbor.launch_options._passthrough_bound`).
  const passthrough: LaunchOption = {
    name: "reasoning_effort",
    kind: "enum",
    choices: [],
    source: "agent_option",
    catalogField: "efforts",
    gatewayProviders: ["openrouter"],
  };
  const model: AgentCatalogModel = {
    ...catalogModel("anthropic/claude-haiku-5.5"),
    provider: "openrouter",
    supportedParameters: ["reasoning", "reasoning_effort"],
    efforts: ["none", "minimal", "low", "medium", "high", "xhigh"],
  };
  const agent: AgentRosterEntry = { ...codex, name: "mini-swe-agent", launchOptions: [passthrough] };
  const pick = { harness: "mini-swe-agent", providerModelId: model.providerModelId, gateway: "litellm" as const };

  /** With no list of its own, every tier the picked model lists is a choice. */
  it("offers every tier the picked gateway model lists", () => {
    const options = offeredLaunchOptions(agent, pick, model);
    expect(options).toHaveLength(1);
    expect(launchOptionChoices(options[0], model)).toEqual(model.efforts);
    expect(launchOptionRefusal(agent, { ...pick, options: { reasoning_effort: "xhigh" } }, model)).toBeNull();
    expect(launchOptionRefusal(agent, { ...pick, options: { reasoning_effort: "max" } }, model)).not.toBeNull();
  });

  /** A model with no tiers, or a provider the option does not name, offers none. */
  it("offers nothing for a model without tiers or another provider", () => {
    expect(offeredLaunchOptions(agent, pick, { ...model, efforts: [] })).toEqual([]);
    expect(offeredLaunchOptions(agent, pick, { ...model, provider: "cheaperinference" })).toEqual([]);
  });

  /** A refreshed catalog keeps a tier it still lists. */
  it("keeps a tier the refreshed model still lists", () => {
    const previous = { ...pick, gatewayCatalogModel: model, options: { reasoning_effort: "high" } };
    const rebuilt = carryLaunchOptions(agent, previous, { ...pick, gatewayCatalogModel: model });
    expect(rebuilt.options).toEqual(previous.options);
  });
});

/** Grok Build context_window binds to catalog context_windows and stays optional. */
describe("catalog-bound context_window (grok-build)", () => {
  const contextWindow: LaunchOption = {
    name: "context_window",
    kind: "int",
    choices: [],
    source: "agent_option",
    catalogField: "context_windows",
    required: false,
  };
  const grokModel: AgentCatalogModel = {
    ...catalogModel("grok-4.7", ["low", "medium", "high", "xhigh"]),
    harborModelName: "xai/grok-4.7",
    contextLength: 256_000,
    contextWindows: [256_000, 500_000],
  };
  const grok: AgentRosterEntry = {
    ...codex,
    name: "grok-build",
    credentialProvider: "xai",
    credentialKinds: ["oauth_subscription"],
    modelCatalog: {
      state: "credential_derived",
      choices: ["grok-4.7"],
      freshness: "fresh",
      models: [grokModel],
    },
    launchOptions: [{ ...effort, required: true }, contextWindow, maxTurns],
  };
  const grokTarget: RunTargetSelection = {
    harness: "grok-build",
    providerModelId: "grok-4.7",
    credentialId: "cred-1",
    options: { reasoning_effort: "high" },
  };

  /** Choices and default come from contextWindows and contextLength, never a constant. */
  it("derives choices from contextWindows and default from contextLength", () => {
    expect(launchOptionChoices(contextWindow, grokModel)).toEqual(["256000", "500000"]);
    expect(launchOptionDefault(contextWindow, grokModel)).toBe(256_000);
    expect(launchOptionDefault(contextWindow, { ...grokModel, contextLength: 128_000 })).toBe(128_000);
    expect(launchOptionRequired(contextWindow, grokModel)).toBe(false);
    expect(offeredLaunchOptions(grok, grokTarget, { ...grokModel, contextWindows: [] }).map((o) => o.name)).toEqual([
      "reasoning_effort",
      "max_turns",
    ]);
  });

  /** Admits listed integers or omission, and refuses unlisted or non-integer values. */
  it("admits omitted or listed windows and refuses unlisted values", () => {
    expect(launchOptionRefusal(grok, grokTarget, grokModel)).toBeNull();
    expect(
      launchOptionRefusal(
        grok,
        { ...grokTarget, options: { reasoning_effort: "high", context_window: 500_000 } },
        grokModel,
      ),
    ).toBeNull();
    expect(
      launchOptionRefusal(
        grok,
        { ...grokTarget, options: { reasoning_effort: "high", context_window: 300_000 } },
        grokModel,
      ),
    ).toBe("context_window 300000 is not offered for grok-4.7.");
  });
});

/** A key's list that names no levels, as OpenAI's, Anthropic's and CheaperInference's did on 2026-12-22. */
describe("a gateway model that lists no levels", () => {
  const model: AgentCatalogModel = { ...catalogModel("gpt-6-luna"), provider: "openai" };
  const own: LaunchOption = { ...effort, catalogField: undefined, required: true, gatewayProviders: ["openai"] };
  const opencode: AgentRosterEntry = { ...codex, name: "opencode", launchOptions: [own, webSearch] };
  const plugin = { ...opencode, ownLevels: true };
  const pick = { harness: "opencode", providerModelId: model.providerModelId, credentialId: "key-1", gateway: "litellm" as const };
  const high = { ...pick, gatewayCatalogModel: model, options: { reasoning_effort: "high" } };

  it("offers a plugin's pick the harness's own levels, and needs none", () => {
    const [option, ...rest] = offeredLaunchOptions(plugin, pick, model);
    expect(rest).toEqual([]);
    expect(launchOptionChoices(option, model)).toEqual(["low", "medium", "high", "xhigh"]);
    expect(launchOptionRefusal(plugin, pick, model)).toBeNull();
    expect(launchOptionRefusal(plugin, high, model)).toBeNull();
    expect(carryLaunchOptions(plugin, high, pick).options).toEqual(high.options);
  });

  it("narrows a plugin's pick to the levels a model does list", () => {
    const listed = { ...model, efforts: ["high", "max"] };
    expect(launchOptionChoices(offeredLaunchOptions(plugin, pick, listed)[0], listed)).toEqual(["high"]);
    expect(launchOptionRefusal(plugin, pick, listed)).toBe("gpt-6-luna needs a reasoning effort; pick one of its tiers.");
  });

  it("offers none to a run Harbor admits, or to a harness whose levels are the model's", () => {
    expect(offeredLaunchOptions(opencode, pick, model)).toEqual([]);
    expect(launchOptionRefusal(opencode, high, model)).not.toBeNull();
    const bound = { ...plugin, launchOptions: [{ ...own, catalogField: "efforts" }] };
    expect(offeredLaunchOptions(bound, pick, model)).toEqual([]);
  });
});

/** A required single effort encoded by the model ID is derived once without changing other models. */
describe("fixed single effort encoded by the model ID", () => {
  const agyEffort: LaunchOption = {
    name: "reasoning_effort",
    kind: "enum",
    choices: ["high", "low", "medium"],
    source: "cli_flag",
    catalogField: "efforts",
    required: true,
  };
  const flashLow: AgentCatalogModel = {
    ...catalogModel("gemini-3.8-flash-low", ["low"]),
    harborModelName: "antigravity/gemini-3.8-flash-low",
    defaultEffort: undefined,
  };
  const flashBase: AgentCatalogModel = {
    ...catalogModel("gemini-3.8-flash", ["high", "medium", "low"]),
    harborModelName: "antigravity/gemini-3.8-flash",
    defaultEffort: undefined,
  };
  const gptOssFolded: AgentCatalogModel = {
    ...catalogModel("gpt-oss-120b", ["medium"]),
    defaultEffort: undefined,
  };
  const codexMax: AgentCatalogModel = {
    ...catalogModel("gpt-codex-max", ["low", "medium", "high", "xhigh"]),
    defaultEffort: undefined,
  };
  const codexFolded: AgentRosterEntry = {
    ...codex,
    modelCatalog: {
      state: "credential_derived",
      choices: [gptOssFolded.providerModelId],
      freshness: "fresh",
      models: [gptOssFolded],
    },
    launchOptions: [{ ...effort, required: true }],
  };
  const agy: AgentRosterEntry = {
    ...codex,
    name: "antigravity-cli",
    credentialProvider: "antigravity",
    modelCatalog: {
      state: "credential_derived",
      choices: [flashLow.providerModelId, flashBase.providerModelId],
      freshness: "fresh",
      models: [flashLow, flashBase],
    },
    launchOptions: [agyEffort],
  };
  const basePick: RunTargetSelection = {
    harness: "antigravity-cli",
    providerModelId: flashLow.providerModelId,
    credentialId: "cred-agy",
  };

  it("derives only a required single effort whose exact level is already the model ID suffix", () => {
    expect(fixedLaunchOptionValue(agyEffort, flashLow)).toBe("low");
    expect(fixedLaunchOptionValue(agyEffort, gptOssFolded)).toBeUndefined();
    expect(fixedLaunchOptionValue(agyEffort, flashBase)).toBeUndefined();
    expect(fixedLaunchOptionValue(agyEffort, codexMax)).toBeUndefined();
    expect(fixedLaunchOptionValue(agyEffort, astra)).toBeUndefined();
    expect(fixedLaunchOptionValue({ ...agyEffort, required: false }, flashLow)).toBeUndefined();
    expect(fixedLaunchOptionValue(agyEffort, { ...flashLow, providerModelId: "gemini-3.8-flash-low-preview" })).toBeUndefined();
  });

  it("fills fixed effort on transitions, clears it on switch-away, and preserves stale and keepsDefaultEffort", () => {
    expect(withFixedLaunchOptions(agy, basePick, flashLow)).toEqual({
      ...basePick,
      options: { reasoning_effort: "low" },
    });
    expect(
      withFixedLaunchOptions(agy, { ...basePick, keepsDefaultEffort: true }, flashLow),
    ).toEqual({ ...basePick, keepsDefaultEffort: true });
    expect(
      withFixedLaunchOptions(agy, { ...basePick, options: { reasoning_effort: "high" } }, flashLow),
    ).toEqual({ ...basePick, options: { reasoning_effort: "high" } });

    const fromBase = carryLaunchOptions(
      agy,
      { ...basePick, providerModelId: flashBase.providerModelId, options: { reasoning_effort: "high" } },
      basePick,
    );
    expect(fromBase).toEqual({ ...basePick, options: { reasoning_effort: "low" } });

    const toBase = carryLaunchOptions(
      agy,
      fromBase,
      { ...basePick, providerModelId: flashBase.providerModelId },
    );
    expect(toBase.options).toBeUndefined();

    const toFolded = carryLaunchOptions(
      codexFolded,
      { harness: "codex", providerModelId: "gpt-6-astra", credentialId: "cred-1", options: { reasoning_effort: "high" } },
      { harness: "codex", providerModelId: gptOssFolded.providerModelId, credentialId: "cred-1" },
    );
    expect(toFolded.options).toBeUndefined();

    const stale = carryLaunchOptions(
      agy,
      { ...basePick, options: { reasoning_effort: "high" } },
      basePick,
    );
    expect(stale.options).toEqual({ reasoning_effort: "high" });
    expect(launchOptionRefusal(agy, stale, flashLow)).toBe(
      "reasoning_effort high is not offered for gemini-3.8-flash-low.",
    );
    expect(launchOptionRefusal(agy, basePick, flashLow)).toBe(
      "gemini-3.8-flash-low needs a reasoning effort; pick one of its tiers.",
    );
    expect(launchOptionRefusal(agy, fromBase, flashLow)).toBeNull();
  });

  it("derives fixed effort on a gateway switch without refilling a same-identity refresh drop", () => {
    const gwModel: AgentCatalogModel = {
      ...catalogModel("openrouter/openai/gpt-6-low", ["low"]),
      provider: "openrouter",
      harborModelName: "openrouter/openai/gpt-6-low",
      defaultEffort: undefined,
    };
    const gwAgent: AgentRosterEntry = {
      ...codex,
      launchOptions: [{ ...agyEffort, gatewayProviders: ["openrouter"] }],
    };
    const previous: RunTargetSelection = {
      harness: "codex",
      providerModelId: "openrouter/openai/gpt-6",
      gateway: "litellm",
      options: { reasoning_effort: "high" },
    };
    const switched = carryLaunchOptions(gwAgent, previous, {
      harness: "codex",
      providerModelId: gwModel.providerModelId,
      gateway: "litellm",
      gatewayCatalogModel: gwModel,
      modelFreshness: "fresh",
    });
    expect(switched.options).toEqual({ reasoning_effort: "low" });

    const staleGateway = carryLaunchOptions(gwAgent, previous, {
      harness: "codex",
      providerModelId: gwModel.providerModelId,
      gateway: "litellm",
      gatewayCatalogModel: gwModel,
      modelFreshness: "stale",
    });
    expect(staleGateway.options).toBeUndefined();

    const staleOwnerKeys = carryLaunchOptions(
      {
        ...gwAgent,
        gatewayModels: {
          state: "gateway_proven",
          freshness: "stale",
          choices: [gwModel.providerModelId],
          models: [gwModel],
        },
      },
      previous,
      {
        harness: "codex",
        providerModelId: gwModel.providerModelId,
        gateway: "litellm",
      },
    );
    expect(staleOwnerKeys.options).toBeUndefined();

    const staleNative = carryLaunchOptions(
      { ...agy, modelCatalog: { ...agy.modelCatalog, freshness: "stale" } },
      { ...basePick, providerModelId: flashBase.providerModelId, options: { reasoning_effort: "high" } },
      basePick,
    );
    expect(staleNative.options).toBeUndefined();

    const droppedOnRefresh = carryLaunchOptions(
      gwAgent,
      { ...switched, options: { reasoning_effort: "high" } },
      { ...switched, options: undefined },
    );
    expect(droppedOnRefresh.options).toBeUndefined();
  });
});

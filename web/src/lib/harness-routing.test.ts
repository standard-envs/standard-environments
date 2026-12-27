import { describe, expect, it } from "vitest";

import type { AgentCatalogModel, AgentModelRoute, AgentRosterEntry, ModelEndpoint, RunTargetSelection } from "@/contracts";
import {
  judgeEnvironment,
  judgeConfigurationRefusal,
  judgeRouteRefusal,
  targetsUseGateway,
} from "@/data/run-setup";

import {
  agentOffersByokModel,
  gatewayPickPastPage,
  agentOffersAnyByokModel,
  agentOffersGatewayModel,
  credentialListingRefusal,
  agentOffersModel,
  agentOffersSelfHostedModel,
  agentUsesGatewayRoute,
  agentUsesOrderedRoute,
  byokRouteLabel,
  catalogModelProvider,
  catalogUnavailableReasonLabel,
  harnessOptionLabel,
  isByokRoute,
  byokModelProvider,
  ownKeyRouteLacksModel,
  ownKeyRouteUnread,
  ownerKeysRouteLabel,
  nativeRouteLabel,
  rosterObservedAt,
  rosterWithListings,
  storedListings,
  STUDIO_RELOAD_REFUSAL,
  studioLoadNoticeText,
  studioLoadNotices,
  samplingPendingRefusal,
  selectorVerdictsWithCatalog,
  withCatalogHarnesses,
  withSamplingPending,
  studioLoadRefusal,
  withSatisfyingCredential,
  needsKeyPick,
} from "./harness-routing";

const ALIAS = "sh-1a2b3c4d-qwen-qwen3.8-27b";

function agent(overrides: Partial<AgentRosterEntry> = {}): AgentRosterEntry {
  return {
    name: "goose",
    state: "available",
    credentialKinds: [],
    modelCatalog: { state: "gateway_proven", choices: [] },
    routing: {
      classification: "shared-routing",
      acceptedProviders: [],
      credentialChannel: "harbor_env",
      gatewaySmokeProven: false,
      selfHostedSmokeProven: true,
      selfHostedSmokeModel: "sh-00000000-proof",
      evidenceFreshness: "fresh",
    },
    selfHostedModels: {
      state: "gateway_proven",
      choices: [ALIAS],
      models: [
        {
          providerModelId: ALIAS,
          harborModelName: `openai/${ALIAS}`,
          displayName: "Qwen 3.8 27B · workstation",
          contextLength: 40553,
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: ["tools"],
          price: null,
          efforts: [],
          isFree: true,
          available: true,
        },
      ],
    },
    ...overrides,
  };
}

describe("self-hosted aliases on the roster", () => {
  it("are offered only where the server listed them", () => {
    expect(agentOffersSelfHostedModel(agent(), ALIAS)).toBe(true);
    expect(agentOffersSelfHostedModel(agent(), "sh-deadbeef-other")).toBe(false);
    expect(
      agentOffersSelfHostedModel(agent({ selfHostedModels: undefined }), ALIAS),
    ).toBe(false);
    expect(agentOffersSelfHostedModel(agent({ state: "unavailable" }), ALIAS)).toBe(
      false,
    );
    expect(agentOffersSelfHostedModel(undefined, ALIAS)).toBe(false);
  });

  it("count as a gateway route whatever the caller passed for gateway", () => {
    expect(agentUsesGatewayRoute(agent(), ALIAS)).toBe(true);
    expect(agentUsesGatewayRoute(agent(), ALIAS, "litellm")).toBe(true);
    expect(agentOffersModel(agent(), ALIAS)).toBe(true);
    // Without a self-hosted list the alias is not a route at all.
    expect(agentUsesGatewayRoute(agent({ selfHostedModels: undefined }), ALIAS)).toBe(
      false,
    );
  });

  it("mention the self-hosted proof in the harness label", () => {
    expect(harnessOptionLabel(agent())).toContain("self-hosted proven");
    expect(
      harnessOptionLabel(
        agent({ routing: { ...agent().routing, selfHostedSmokeProven: false } }),
      ),
    ).not.toContain("self-hosted proven");
  });
});

describe("studioLoadRefusal (studio-load layer 2)", () => {
  const target: RunTargetSelection = { harness: "goose", providerModelId: ALIAS };

  function studioEndpoint(loaded: boolean): ModelEndpoint {
    return {
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "workstation",
      access: "relay",
      hasUpstreamKey: true,
      anthropicDialect: true,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      models: [
        {
          modelId: "qwen/qwen3.8-27b",
          displayName: "Qwen 3.8 27B",
          gatewayAlias: ALIAS,
          harborModelName: `openai/${ALIAS}`,
          supportsTools: null,
          supportsVision: null,
          supportsReasoning: null,
          contextLength: 40553,
          loaded,
          modelFormat: "gguf",
          quantization: "UD-IQ1_M",
          declaredQuantization: null,
          quantizationSource: "probed",
          trainingContextLength: 262144,
          parameterCount: null,
          sizeBytes: null,
          parallelSlots: 4,
          speculativeDecoding: true,
          serverBuild: null,
          judgeCertified: false,
          seenAt: "2026-09-02T10:00:00Z",
          loadOptions: {
            nativeContextLength: 262144,
            contextLength: 40553,
            parallelSlots: 4,
            ggufVariant: "UD-IQ1_M",
            speculativeDecoding: true,
            serverBuild: null,
          },
        },
      ],
    };
  }

  it("does not block launch when the target's Studio model is unloaded (423)", () => {
    expect(
      studioLoadRefusal([agent()], [target], [studioEndpoint(false)]),
    ).toBeNull();
  });

  it("does not block launch when the target's Studio model was never activated (staged, 423 addendum)", () => {
    const endpoint = studioEndpoint(false);
    const staged: ModelEndpoint = {
      ...endpoint,
      models: [{ ...endpoint.models[0], loaded: null }],
    };
    expect(studioLoadRefusal([agent()], [target], [staged])).toBeNull();
  });

  it("names a failed endpoint query instead of checking forever (Codex, PR 421 r1)", () => {
    expect(
      studioLoadRefusal([agent()], [target], undefined, undefined, new Error("boom")),
    ).toMatch(/could not be loaded.*boom/);
  });

  it("does not block once the Studio model is loaded", () => {
    expect(studioLoadRefusal([agent()], [target], [studioEndpoint(true)])).toBeNull();
  });

  it("refuses launch while the chosen Studio model is reloading (PR 409 round 4)", () => {
    const refusal = studioLoadRefusal([agent()], [target], [studioEndpoint(true)], new Set([ALIAS]));
    expect(refusal).toMatch(/reloading/i);
    expect(refusal).toBe(STUDIO_RELOAD_REFUSAL);
    expect(
      studioLoadRefusal([agent()], [target], [studioEndpoint(true)], new Set(["other"])),
    ).toBeNull();
  });

  it("refuses launch while a chosen model's sampling is unsaved or saving", () => {
    // It names the button and where it is; "save the edit" alone left it unfound.
    expect(samplingPendingRefusal([target], new Map([["form-a", ALIAS]]))).toBe(
      'A self-hosted model\'s sampling has an unsaved edit: press "Save sampling" under that model, or undo the edit, before launching.',
    );
    expect(samplingPendingRefusal([target], new Map([["form-a", "other"]]))).toBeNull();
    expect(samplingPendingRefusal([target], new Map())).toBeNull();
  });

  it("keeps the launch refusal until every form for the model is clear", () => {
    // Two target cards on one model each render their own sampling form.
    let pending: ReadonlyMap<string, string> = new Map();
    pending = withSamplingPending(pending, "form-a", ALIAS, true);
    pending = withSamplingPending(pending, "form-b", ALIAS, true);
    pending = withSamplingPending(pending, "form-a", ALIAS, false);
    expect(samplingPendingRefusal([target], pending)).toMatch(/sampling/i);
    pending = withSamplingPending(pending, "form-b", ALIAS, false);
    expect(samplingPendingRefusal([target], pending)).toBeNull();
  });

  it("does not block a self-hosted target that is not a Studio model", () => {
    const endpoint = studioEndpoint(false);
    const plain: ModelEndpoint = {
      ...endpoint,
      models: [{ ...endpoint.models[0], loadOptions: null }],
    };
    expect(studioLoadRefusal([agent()], [target], [plain])).toBeNull();
  });

  it("does not block a target that is not self-hosted at all", () => {
    const nativeTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId: "vendor/native",
    };
    expect(
      studioLoadRefusal([agent()], [nativeTarget], [studioEndpoint(false)]),
    ).toBeNull();
  });

  it("blocks a self-hosted target while the endpoint list is still loading (PR 409 finding 3)", () => {
    expect(studioLoadRefusal([agent()], [target], undefined)).toMatch(
      /checking self-hosted model state/i,
    );
  });

  it("keeps an empty resolved list meaning 'nothing to load'", () => {
    expect(studioLoadRefusal([agent()], [target], [])).toBeNull();
  });

  describe("studioLoadNotices / studioLoadNoticeText (423)", () => {
    it("returns nothing for a target that is already loaded", () => {
      expect(studioLoadNotices([agent()], [target], [studioEndpoint(true)])).toEqual([]);
    });

    it("returns nothing while the endpoint list has not resolved", () => {
      expect(studioLoadNotices([agent()], [target], undefined)).toEqual([]);
    });

    it("names an unloaded self-hosted judge the worker will load (Codex, PR 430)", () => {
      const notices = studioLoadNotices([agent()], [], [studioEndpoint(false)], ALIAS);
      expect(notices).toEqual([
        {
          gatewayAlias: ALIAS,
          modelLabel: "Qwen 3.8 27B",
          endpointLabel: "workstation",
          swapsOutLabel: null,
        },
      ]);
    });

    it("reports one notice when a target and the judge name the same alias", () => {
      expect(
        studioLoadNotices([agent()], [target], [studioEndpoint(false)], ALIAS),
      ).toHaveLength(1);
    });

    it("names the model and endpoint for an unloaded target, with no swap", () => {
      const notices = studioLoadNotices([agent()], [target], [studioEndpoint(false)]);
      expect(notices).toEqual([
        {
          gatewayAlias: ALIAS,
          modelLabel: "Qwen 3.8 27B",
          endpointLabel: "workstation",
          swapsOutLabel: null,
        },
      ]);
      expect(studioLoadNoticeText(notices[0])).toBe(
        "Launching will load Qwen 3.8 27B on workstation.",
      );
    });

    it("names the model it will swap out when another model is loaded on the same endpoint", () => {
      const endpoint = studioEndpoint(false);
      const withLoadedSibling: ModelEndpoint = {
        ...endpoint,
        models: [
          endpoint.models[0],
          {
            ...endpoint.models[0],
            modelId: "qwen/qwen3.5-4b",
            displayName: "Qwen 3.5 4B",
            gatewayAlias: "sh-1a2b3c4d-qwen-qwen3.5-4b",
            loaded: true,
          },
        ],
      };
      const notices = studioLoadNotices([agent()], [target], [withLoadedSibling]);
      expect(notices).toEqual([
        {
          gatewayAlias: ALIAS,
          modelLabel: "Qwen 3.8 27B",
          endpointLabel: "workstation",
          swapsOutLabel: "Qwen 3.5 4B",
        },
      ]);
      expect(studioLoadNoticeText(notices[0])).toBe(
        "Launching will load Qwen 3.8 27B on workstation, swapping out Qwen 3.5 4B.",
      );
    });

    it("does not notice a target that is not a Studio model", () => {
      const endpoint = studioEndpoint(false);
      const plain: ModelEndpoint = {
        ...endpoint,
        models: [{ ...endpoint.models[0], loadOptions: null }],
      };
      expect(studioLoadNotices([agent()], [target], [plain])).toEqual([]);
    });
  });
});

describe("gateway targets", () => {
  it("offers every live OpenRouter model through a proven transport", () => {
    const routed = agent({
      gatewayModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: ["openai/gpt-4.1", "inclusionai/ling-3.0-flash-fin:free"],
      },
    });

    expect(agentOffersGatewayModel(routed, "openai/gpt-4.1")).toBe(true);
    expect(agentOffersModel(routed, "openai/gpt-4.1", "litellm")).toBe(true);
    expect(agentUsesGatewayRoute(routed, "openai/gpt-4.1", "litellm")).toBe(
      true,
    );
  });

  it("keeps a non-OpenRouter platform provider qualified", () => {
    const model = "cheaperinference/gpt-4.1-nano";
    const routed = agent({
      gatewayModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: [model],
      },
      routing: {
        ...agent().routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: model,
      },
    });

    expect(agentOffersGatewayModel(routed, model)).toBe(true);
    expect(agentUsesGatewayRoute(routed, model, "litellm")).toBe(true);
    expect(targetsUseGateway([routed], [{ harness: "goose", providerModelId: model }])).toBe(
      true,
    );
  });

  it("recognise a self-hosted target as a gateway run", () => {
    expect(
      targetsUseGateway([agent()], [{ harness: "goose", providerModelId: ALIAS }]),
    ).toBe(true);
    expect(
      targetsUseGateway(
        [agent({ selfHostedModels: undefined })],
        [{ harness: "goose", providerModelId: ALIAS }],
      ),
    ).toBe(false);
    expect(targetsUseGateway([agent()], [])).toBe(false);
  });

  it("routes any live gateway model through the platform, not only the smoke pin (193)", () => {
    const live = agent({
      selfHostedModels: undefined,
      routing: {
        ...agent().routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: ["inclusionai/ling-3.0-flash-sante:free"],
        freshness: "fresh",
      },
    });
    expect(
      targetsUseGateway(
        [live],
        [
          {
            harness: "goose",
            providerModelId: "inclusionai/ling-3.0-flash-sante:free",
            gateway: "litellm",
          },
        ],
      ),
    ).toBe(true);
  });
});

describe("a gateway pick past the roster's embedded page", () => {
  const embedded = {
    providerModelId: "acme/embedded",
    harborModelName: "openrouter/acme/embedded",
    displayName: "acme/embedded",
    contextLength: 200_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts: [],
    isFree: false,
    available: true,
  };
  /** claude-code as production lists it: a subscription plus 200 of 440 gateway rows. */
  const claudeCode = (gatewayModels: Partial<AgentRosterEntry["gatewayModels"]> = {}) =>
    agent({
      name: "claude-code",
      selfHostedModels: undefined,
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: "cred-sub",
      satisfyingCredentialSource: "byo_oauth",
      modelCatalog: { state: "credential_derived", choices: ["claude-opus-5-5"] },
      gatewayModels: {
        state: "gateway_proven",
        choices: [embedded.providerModelId],
        freshness: "fresh",
        models: [embedded],
        providerTotal: 440,
        truncated: true,
        ...gatewayModels,
      },
    });
  const PAST_PAGE = "mistralai/mistral-large-4-0";

  it("stays a gateway route when the picker marked it one", () => {
    expect(agentOffersGatewayModel(claudeCode(), PAST_PAGE, "litellm")).toBe(true);
    expect(agentUsesGatewayRoute(claudeCode(), PAST_PAGE, "litellm")).toBe(true);
    expect(agentOffersModel(claudeCode(), PAST_PAGE, "litellm")).toBe(true);
    expect(
      targetsUseGateway(
        [claudeCode()],
        [{ harness: "claude-code", providerModelId: PAST_PAGE, gateway: "litellm" }],
      ),
    ).toBe(true);
  });

  it("is not assumed for a pick nothing marked as gateway", () => {
    expect(agentOffersGatewayModel(claudeCode(), PAST_PAGE)).toBe(false);
    expect(agentUsesGatewayRoute(claudeCode(), PAST_PAGE, undefined, "cred-sub")).toBe(false);
  });

  it("is refused when the whole list is embedded and the model is not in it", () => {
    const whole = claudeCode({ truncated: false, providerTotal: 1 });
    expect(agentOffersGatewayModel(whole, PAST_PAGE, "litellm")).toBe(false);
    expect(agentUsesGatewayRoute(whole, PAST_PAGE, "litellm")).toBe(false);
  });

  it("is refused when the page lists the model as unavailable or the list is down", () => {
    const delisted = claudeCode({
      models: [{ ...embedded, providerModelId: PAST_PAGE, available: false }],
    });
    expect(agentOffersGatewayModel(delisted, PAST_PAGE, "litellm")).toBe(false);
    const down = claudeCode({ freshness: "unavailable" });
    expect(agentOffersGatewayModel(down, PAST_PAGE, "litellm")).toBe(false);
  });

  it("never stands in for a self-hosted alias its endpoint no longer serves", () => {
    // The alias is the self-hosted list's to offer; the OpenRouter page says nothing.
    expect(agentOffersGatewayModel(claudeCode(), ALIAS, "litellm")).toBe(false);
    expect(agentUsesGatewayRoute(claudeCode(), ALIAS, "litellm")).toBe(false);
  });
});

const SELF_HOSTED_JUDGE = {
  id: "self-hosted",
  state: "live" as const,
  models: [{ slug: "sh-1a2b3c4d-gemma-4-2b", efforts: [] }],
  label: "self-hosted",
  credentialProvider: "self_hosted",
  credentialKinds: [],
  credentialRequired: false,
  judgeRoutePrefix: "openai",
};

describe("a self-hosted judge", () => {
  it("needs no credential and routes through the provider row's prefix", () => {
    expect(
      judgeConfigurationRefusal(
        [SELF_HOSTED_JUDGE],
        "self-hosted",
        "sh-1a2b3c4d-gemma-4-2b",
        "",
        "",
      ),
    ).toBeNull();
    expect(
      judgeEnvironment("self-hosted", "sh-1a2b3c4d-gemma-4-2b", "openai"),
    ).toEqual({ REWARDKIT_JUDGE: "openai/sh-1a2b3c4d-gemma-4-2b" });
    // The pre-144 OpenRouter shape survives without a prefix on the wire.
    expect(judgeEnvironment("openrouter", "openai/gpt-5")).toEqual({
      REWARDKIT_JUDGE: "openrouter/openai/gpt-5",
    });
  });

  it("is refused for a run that does not ride the gateway", () => {
    const byo = agent({
      name: "codex",
      selfHostedModels: undefined,
      satisfyingCredentialId: "cred",
      modelCatalog: { state: "runtime_default", choices: ["gpt-5"] },
    });
    expect(
      judgeRouteRefusal(
        [SELF_HOSTED_JUDGE],
        "self-hosted",
        [byo],
        [{ harness: "codex", providerModelId: "gpt-5", credentialId: "cred" }],
      ),
    ).toMatch(/platform-gateway target/);
    expect(
      judgeRouteRefusal(
        [SELF_HOSTED_JUDGE],
        "self-hosted",
        [agent()],
        [{ harness: "goose", providerModelId: ALIAS, gateway: "litellm" }],
      ),
    ).toBeNull();
    expect(judgeRouteRefusal([SELF_HOSTED_JUDGE], "", [byo], [])).toBeNull();
  });
});

describe("nativeRouteLabel", () => {
  it("derives the label from the roster provider and credential source", () => {
    expect(
      nativeRouteLabel(
        agent({
          name: "codex",
          credentialProvider: "openai",
          satisfyingCredentialSource: "byo_oauth",
        }),
      ),
    ).toBe("OpenAI OAuth subscription");
  });

  it("labels a provider the web has never heard of without a code change", () => {
    expect(
      nativeRouteLabel(
        agent({
          name: "future-cli",
          credentialProvider: "mistral",
          credentialKinds: ["api_key"],
          satisfyingCredentialSource: "byo_api_key",
        }),
      ),
    ).toBe("mistral API key");
  });
});

describe("catalogUnavailableReasonLabel", () => {
  it("says why a direct-API-key provider (191) has no key on file", () => {
    expect(catalogUnavailableReasonLabel("credential_unusable")).toBe(
      "No usable credential to list models; add or replace one in Settings.",
    );
  });

  it("labels a stored CLI list the main VM is listing or gave up on", () => {
    expect(catalogUnavailableReasonLabel("listing")).toBe(
      "The main VM is listing this sign-in's models…",
    );
    expect(catalogUnavailableReasonLabel("listing_timed_out")).toBe(
      "The main VM could not list this sign-in's models; refresh to retry.",
    );
  });

  it("returns undefined for no reason at all", () => {
    expect(catalogUnavailableReasonLabel(undefined)).toBeUndefined();
  });

  it("rejects inherited object property names as unknown reasons", () => {
    expect(catalogUnavailableReasonLabel("__proto__")).toBeUndefined();
  });

  it("names the provider when the operator has no platform key at all (191)", () => {
    expect(
      catalogUnavailableReasonLabel("platform_key_missing", "anthropic"),
    ).toBe(
      "The operator has not added an API key for Anthropic; models cannot be enumerated.",
    );
  });

  it("falls back to a generic sentence with no provider to name", () => {
    expect(catalogUnavailableReasonLabel("platform_key_missing")).toBe(
      "The operator has not added an API key; models cannot be enumerated.",
    );
  });

  it("blames a rejected operator key on the operator, not the caller (PR 262)", () => {
    expect(catalogUnavailableReasonLabel("platform_key_unusable", "google")).toBe(
      "Google rejected the operator's enumeration key; only the operator can fix this.",
    );
    expect(catalogUnavailableReasonLabel("platform_key_unusable")).toBe(
      "The provider rejected the operator's enumeration key; only the operator can fix this.",
    );
  });
});

describe("route labels name the provider, not the gateway (principal, 2026-09-16)", () => {
  // Exactly what the API emits (litellm_proxy.platform_models): a
  // CheaperInference registration wears the OpenAI Harbor adapter name.
  const registered = {
    providerModelId: "cheaperinference/gpt-4.1-nano",
    harborModelName: "openai/cheaperinference/gpt-4.1-nano",
    displayName: "GPT 4.1 Nano",
    contextLength: null,
    inputModalities: [],
    outputModalities: [],
    supportedParameters: [],
    price: null,
    efforts: [],
    isFree: false,
    available: true,
    provider: "cheaperinference",
  };

  it("reads a gateway row's provider from the API's stamp, never from the Harbor name", () => {
    expect(catalogModelProvider(registered)).toBe("cheaperinference");
    expect(catalogModelProvider({ ...registered, provider: undefined })).toBeUndefined();
    expect(catalogModelProvider({ provider: "openrouter" })).toBe("openrouter");
  });

  it("labels the platform route by the row's provider; the smoke is OpenRouter; anything else names only the key", () => {
    const base = agent();
    const withRows = agent({
      routing: {
        ...base.routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [registered],
      },
    });
    expect(ownerKeysRouteLabel(withRows, "cheaperinference/gpt-4.1-nano")).toBe(
      "CheaperInference · owner's key",
    );
    expect(ownerKeysRouteLabel(withRows, "inclusionai/ling-3.0-flash-fin:free")).toBe(
      "OpenRouter · owner's key",
    );
    expect(ownerKeysRouteLabel(withRows, "cheaperinference/typed-in")).toBe("Owner's key");
    expect(ownerKeysRouteLabel(undefined, undefined)).toBe("Owner's key");
  });

  it("labels a user-funded route by provider and credential, with no gateway suffix", () => {
    const catalog = { state: "gateway_proven", choices: [], freshness: "fresh" } as const;
    expect(
      byokRouteLabel({
        provider: "cheaperinference",
        credentialId: "c1",
        credentialLabel: "main key",
        gateway: "litellm",
        catalog,
      }),
    ).toBe("CheaperInference · main key");
    expect(
      byokRouteLabel({ credentialId: "c1", gateway: "litellm", catalog }),
    ).toBe("BYO key");
  });

  it("takes a route as the caller's own key exactly when it names a credential", () => {
    const catalog = { state: "gateway_proven", choices: [], freshness: "fresh" } as const;
    expect(isByokRoute({ credentialId: "c1", gateway: "litellm", catalog })).toBe(true);
    expect(isByokRoute({ gateway: "litellm", catalog })).toBe(false);
  });
});

describe("credentialListingRefusal (ticket 424, Codex r2)", () => {
  it("accepts a native target named by the provider's own id when the listing carries the Harbor name (488)", () => {
    const nativeRoster = [
      agent({
        name: "aider",
        credentialProvider: "openrouter",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: "cred-1",
        satisfyingCredentialSource: "byo_api_key",
        selfHostedModels: undefined,
        modelCatalog: { state: "credential_derived", choices: ["acme/one"], freshness: "fresh" },
      }),
    ];
    const native = {
      harness: "aider",
      providerModelId: "acme/one",
      credentialId: "cred-1",
      credentialSource: "byo_api_key" as const,
    };
    const listings = new Map([
      [
        "cred-1",
        {
          items: [
            {
              providerModelId: "acme/one",
              harborModelName: "openrouter/acme/one",
              displayName: "acme/one",
              contextLength: 32_000,
              inputModalities: ["text"],
              outputModalities: ["text"],
              supportedParameters: [],
              price: null,
              efforts: [],
              isFree: true,
              available: true,
            },
          ],
          total: 1,
          freshness: "fresh" as const,
        },
      ],
    ]);
    expect(credentialListingRefusal(nativeRoster, [native], listings)).toBeNull();
  });

  it("leaves a card on a stored CLI list to that list, read at its own release", () => {
    // The credential's own listing reads the newest release; this card picked 0.158.0.
    const roster = [
      agent({
        name: "codex",
        credentialProvider: "openai",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: "cred-1",
        satisfyingCredentialSource: "byo_api_key",
        selfHostedModels: undefined,
        listedVersion: "0.158.0",
        modelCatalog: {
          state: "credential_derived",
          choices: ["openai/gpt-5.4"],
          freshness: "fresh",
          userListed: true,
        },
      }),
    ];
    const card = {
      harness: "codex",
      harnessVersion: "0.158.0",
      providerModelId: "gpt-5.4",
      credentialId: "cred-1",
      credentialSource: "byo_api_key" as const,
    };
    const newest = new Map([
      ["cred-1", { items: [], total: 0, freshness: "unavailable" as const, reason: "listing" as const }],
    ]);

    expect(credentialListingRefusal(roster, [card], newest)).toBeNull();
  });

  it("does not refuse a target whose credential row simply cannot list (488)", () => {
    const roster = [agent()];
    const target = {
      harness: "aider",
      providerModelId: "acme/one",
      credentialId: "cred-1",
      credentialSource: "byo_api_key" as const,
    };
    const listings = new Map([
      [
        "cred-1",
        { items: [], total: 0, freshness: "unavailable" as const, reason: "listing_unsupported" as const },
      ],
    ]);
    expect(credentialListingRefusal(roster, [target], listings)).toBeNull();
  });

  const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
  const roster: AgentRosterEntry[] = [
    {
      name: "goose",
      state: "available",
      credentialProvider: undefined,
      credentialKinds: ["api_key"],
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openrouter"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "gateway_proven", choices: [] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: ["cheaperinference/acme-model"],
            freshness: "fresh",
          },
        },
      ],
    },
  ];
  const target: RunTargetSelection = {
    harness: "goose",
    providerModelId: "cheaperinference/acme-model",
    gateway: "litellm",
    credentialId,
    credentialSource: "byo_api_key",
  };

  it("refuses a target whose credential listing came back unavailable", () => {
    const listings = new Map([
      [
        credentialId,
        {
          items: [],
          total: 0,
          freshness: "unavailable" as const,
          reason: "credential_unusable" as const,
        },
      ],
    ]);
    expect(credentialListingRefusal(roster, [target], listings)).toBe(
      "Personal CI: No usable credential to list models; add or replace one in Settings.",
    );
  });

  it("refuses a selected model a fresh listing no longer names or lists unavailable (Codex r3)", () => {
    const base = {
      providerModelId: "other-model",
      harborModelName: "cheaperinference/other-model",
      displayName: "Other",
      contextLength: null,
      inputModalities: [],
      outputModalities: [],
      supportedParameters: [],
      price: null,
      efforts: [],
      isFree: false,
      available: true,
    };
    const absent = new Map([
      [credentialId, { items: [base], total: 1, freshness: "fresh" as const }],
    ]);
    expect(credentialListingRefusal(roster, [target], absent)).toBe(
      "Personal CI: cheaperinference/acme-model is no longer in this account's catalog",
    );
    const listedUnavailable = new Map([
      [
        credentialId,
        {
          items: [
            {
              ...base,
              harborModelName: "cheaperinference/acme-model",
              available: false,
              availabilityReason: "provider_unavailable" as const,
            },
          ],
          total: 1,
          freshness: "fresh" as const,
        },
      ],
    ]);
    expect(credentialListingRefusal(roster, [target], listedUnavailable)).toBe(
      "Personal CI: cheaperinference/acme-model is provider_unavailable on this account",
    );
  });

  it("passes a fresh listing that names the selected model, or none yet", () => {
    const named = new Map([
      [
        credentialId,
        {
          items: [
            {
              providerModelId: "acme-model",
              harborModelName: "cheaperinference/acme-model",
              displayName: "Acme",
              contextLength: null,
              inputModalities: [],
              outputModalities: [],
              supportedParameters: [],
              price: null,
              efforts: [],
              isFree: false,
              available: true,
            },
          ],
          total: 1,
          freshness: "fresh" as const,
        },
      ],
    ]);
    expect(credentialListingRefusal(roster, [target], named)).toBeNull();
    expect(credentialListingRefusal(roster, [target], new Map())).toBeNull();
  });

  it("overlays a fresh listing onto the route so listing-only models are recognised (Codex r6)", () => {
    const listed = {
      providerModelId: "new-model",
      harborModelName: "cheaperinference/new-model",
      displayName: "New Model",
      contextLength: 1000000,
      inputModalities: ["text"],
      outputModalities: ["text"],
      supportedParameters: [],
      price: null,
      efforts: [],
      isFree: false,
      available: true,
    };
    const gone = { ...listed, harborModelName: "cheaperinference/gone", available: false };
    const overlaid = rosterWithListings(
      roster,
      new Map([
        [
          credentialId,
          {
            items: [listed, gone],
            total: 2,
            freshness: "fresh" as const,
            freshUntil: "2026-09-17T01:00:00Z",
          },
        ],
      ]),
    );
    // Recognised with the Harbor name as the submitted id; unavailable rows are not choices.
    expect(agentOffersByokModel(overlaid[0], "cheaperinference/new-model", credentialId)).toBe(
      true,
    );
    expect(agentOffersByokModel(overlaid[0], "cheaperinference/acme-model", credentialId)).toBe(
      false,
    );
    const catalog = overlaid[0].modelRoutes?.[0].catalog;
    expect(catalog?.choices).toEqual(["cheaperinference/new-model"]);
    expect(catalog?.models?.map((model) => model.providerModelId)).toEqual([
      "cheaperinference/new-model",
      "cheaperinference/gone",
    ]);
    expect(catalog?.freshUntil).toBe("2026-09-17T01:00:00Z");
    // The input roster is untouched.
    expect(roster[0].modelRoutes?.[0].catalog.choices).toEqual(["cheaperinference/acme-model"]);
  });

  it("lets a roster route read after its listing speak, and names when the roster last read a credential (PR 2552)", () => {
    const route = roster[0].modelRoutes?.[0];
    if (!route) throw new Error("fixture route");
    /** The roster with the route's models read afresh at `observedAt`. */
    const rosterReadAt = (observedAt: string): AgentRosterEntry[] => [
      {
        ...roster[0],
        modelRoutes: [
          {
            ...route,
            catalog: { ...route.catalog, choices: ["cheaperinference/refreshed"], observedAt },
          },
        ],
      },
    ];
    const held = new Map([
      [
        credentialId,
        {
          items: [
            {
              providerModelId: "acme-model",
              harborModelName: "cheaperinference/acme-model",
              displayName: "Acme",
              contextLength: null,
              inputModalities: [],
              outputModalities: [],
              supportedParameters: [],
              price: null,
              efforts: [],
              isFree: false,
              available: true,
            },
          ],
          total: 1,
          freshness: "fresh" as const,
          observedAt: "2026-11-21T10:00:00Z",
        },
      ],
    ]);

    const refreshed = rosterReadAt("2026-11-21T12:00:00Z");
    expect(rosterWithListings(refreshed, held)[0]).toBe(refreshed[0]);
    expect(rosterObservedAt(refreshed, credentialId)).toBe("2026-11-21T12:00:00Z");
    expect(rosterObservedAt(refreshed, "another-credential")).toBeUndefined();

    // A roster read before the listing is still overridden by it.
    const older = rosterReadAt("2026-11-21T09:00:00Z");
    expect(rosterWithListings(older, held)[0]).not.toBe(older[0]);
  });

  it("closes the route when its listing is unavailable and leaves it alone when stale (Codex r6)", () => {
    const closed = rosterWithListings(
      roster,
      new Map([
        [
          credentialId,
          {
            items: [],
            total: 0,
            freshness: "unavailable" as const,
            reason: "credential_unusable" as const,
          },
        ],
      ]),
    );
    expect(agentOffersByokModel(closed[0], "cheaperinference/acme-model", credentialId)).toBe(
      false,
    );
    expect(closed[0].modelRoutes?.[0].catalog).toMatchObject({
      freshness: "unavailable",
      reason: "credential_unusable",
    });
    const stale = rosterWithListings(
      roster,
      new Map([[credentialId, { items: [], total: 0, freshness: "stale" as const }]]),
    );
    expect(stale[0]).toBe(roster[0]);
    // A listing without a verdict is not a fresh one (CodeRabbit r9).
    const unmarked = rosterWithListings(
      roster,
      new Map([[credentialId, { items: [], total: 0 }]]),
    );
    expect(unmarked[0]).toBe(roster[0]);
    expect(rosterWithListings(roster, new Map())).toBe(roster);
  });

  it("passes a stale listing without the model (the roster still speaks)", () => {
    const stale = new Map([
      [credentialId, { items: [], total: 0, freshness: "stale" as const }],
    ]);
    expect(credentialListingRefusal(roster, [target], stale)).toBeNull();
  });
});

describe("withSatisfyingCredential (488)", () => {
  it("leaves a self-hosted alias alone even when the agent has a native credential", () => {
    const hybrid = agent({
      credentialProvider: "openrouter",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: "cred-1",
      satisfyingCredentialSource: "byo_api_key",
    });
    const target = { harness: "goose", providerModelId: ALIAS };
    expect(withSatisfyingCredential(hybrid, target)).toEqual(target);
  });

  it("leaves a vanished explicit litellm self-hosted alias free of fallback credentials", () => {
    const hybrid = agent({
      credentialProvider: "xai",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: "login-1",
      satisfyingCredentialSource: "byo_oauth",
      selfHostedModels: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      modelRoutes: [{
        provider: "openrouter",
        credentialId: "or-key-1",
        credentialLabel: "Lab OR",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      }],
    });
    const vanished = { harness: "grok-build", providerModelId: ALIAS, gateway: "litellm" as const };
    expect(withSatisfyingCredential(hybrid, vanished)).toEqual(vanished);
  });

  it("fills a native target from the roster", () => {
    const native = agent({
      credentialProvider: "openrouter",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: "cred-1",
      satisfyingCredentialSource: "byo_api_key",
      selfHostedModels: undefined,
      modelCatalog: { state: "credential_derived", choices: ["acme/one"], freshness: "fresh" },
    });
    expect(withSatisfyingCredential(native, { harness: "goose", providerModelId: "acme/one" })).toEqual({
      harness: "goose",
      providerModelId: "acme/one",
      credentialId: "cred-1",
      credentialSource: "byo_api_key",
    });
  });
});

describe("a named OpenRouter model beside a default sign-in (STA-1482)", () => {
  /** A saved OpenRouter key's choice, its list not read; `preferred` marks the default or only key. */
  const key = (credentialId: string, preferred: boolean) => ({
    credentialId,
    provider: "openrouter",
    kind: "api_key" as const,
    source: "byo_api_key" as const,
    label: credentialId,
    preferred,
    modelCatalog: { state: "runtime_default" as const, choices: [] },
  });

  /** grok-build whose pick is the xAI sign-in, listing these grok models, beside these keys. */
  function grokBuild(keys: ReturnType<typeof key>[], models = ["grok-4.7"]) {
    const listed = { state: "credential_derived" as const, choices: models, freshness: "fresh" as const };
    return agent({
      name: "grok-build",
      credentialProvider: "xai",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: "sign-in",
      satisfyingCredentialSource: "byo_oauth",
      selfHostedModels: undefined,
      modelCatalog: listed,
      credentialChoices: [
        { ...key("sign-in", true), provider: "xai", kind: "oauth_subscription", source: "byo_oauth", modelCatalog: listed },
        ...keys,
      ],
    });
  }

  it.each([
    ["no model", undefined, [key("a", true)], "sign-in"],
    ["a model the sign-in lists", "grok-4.7", [key("a", true)], "sign-in"],
    ["the sign-in's model by its full name", "xai/grok-4.7", [key("a", true)], "sign-in"],
    ["an OpenRouter model and one key", "vendor/model", [key("a", true)], "a"],
    ["an OpenRouter model and a default key", "openrouter/vendor/model", [key("a", false), key("b", true)], "b"],
    ["an OpenRouter model and two keys, no default", "vendor/model", [key("a", false), key("b", false)], undefined],
    ["an OpenRouter model and no saved key", "vendor/model", [], "sign-in"],
  ])("fills a target naming %s", (_case, providerModelId, keys, filled) => {
    const row = grokBuild(keys);
    const target = { harness: "grok-build", ...(providerModelId ? { providerModelId } : {}) };

    expect(withSatisfyingCredential(row, target).credentialId).toBe(filled);
    expect(needsKeyPick(row, target)).toBe(filled === undefined);
  });

  it("keeps a grok model on the sign-in while the sign-in's list is missing", () => {
    const row = grokBuild([key("a", true)], []);
    const target = { harness: "grok-build", providerModelId: "grok-4.7" };

    expect(withSatisfyingCredential(row, target).credentialId).toBe("sign-in");
  });

  it("keeps a credential a stored target already names", () => {
    const target = { harness: "grok-build", providerModelId: "vendor/model", credentialId: "b" };
    const row = grokBuild([key("a", true), key("b", false)]);

    expect(withSatisfyingCredential(row, target)).toEqual(target);
    expect(needsKeyPick(row, target)).toBe(false);
  });

  it("leaves a card with no model off the gateway until picked, and still lets another join it", () => {
    // The server's row for it: the keys lead and ask for a pick, and the only sign-in still reads preferred.
    const row = agent({
      name: "grok-build",
      credentialProvider: "openrouter",
      credentialKinds: ["api_key"],
      credentialChoiceRequired: true,
      selfHostedModels: undefined,
      routing: { ...agent().routing, gatewaySmokeProven: true, gatewaySmokeModel: "openrouter/vendor/smoke" },
      credentialChoices: [
        { ...key("sign-in", true), provider: "xai", kind: "oauth_subscription", source: "byo_oauth" },
        key("a", false),
        key("b", false),
      ],
    });

    expect(agentUsesGatewayRoute(row)).toBe(false);
    expect(agentUsesOrderedRoute(row)).toBe(true);
  });
});

describe("withCatalogHarnesses (STA-108)", () => {
  it(
    "appends catalog-only entries as unavailable verdicts without duplicating roster or unreadable rows",
    /** Verify catalog entries merge once, respect unreadable names, and derive reasons by status/origin. */
    () => {
    const base = [agent({ name: "goose" })];
    const catalog = [
      {
        id: "goose",
        name: "Goose",
        family: "harbor",
        origin: "harbor_native" as const,
        description: "",
        upstreamUrl: null,
        upstreamRevision: null,
        sourcePaths: [],
        license: null,
        benchmarkIds: [],
        status: "discovered" as const,
        blockers: [],
        runtimeRequirements: [],
        docsPath: null,
        evidence: [],
        variants: [],
        originalUnavailable: null,
        adapterUnavailable: null,
      },
      {
        id: "broken-agent",
        name: "Broken",
        family: "harbor",
        origin: "harbor_native" as const,
        description: "",
        upstreamUrl: null,
        upstreamRevision: null,
        sourcePaths: [],
        license: null,
        benchmarkIds: [],
        status: "blocked" as const,
        blockers: ["Blocked"],
        runtimeRequirements: [],
        docsPath: null,
        evidence: [],
        variants: [],
        originalUnavailable: null,
        adapterUnavailable: null,
      },
      {
        id: "ale-claw",
        name: "ALE Claw",
        family: "ale",
        origin: "benchmark_native" as const,
        description: "",
        upstreamUrl: null,
        upstreamRevision: null,
        sourcePaths: [],
        license: null,
        benchmarkIds: [],
        status: "blocked" as const,
        blockers: ["Needs Harbor adapter."],
        runtimeRequirements: [],
        docsPath: null,
        evidence: [],
        variants: [],
        originalUnavailable: null,
        adapterUnavailable: null,
      },
      {
        id: "handbook-openhands",
        name: "Handbook",
        family: "handbook",
        origin: "benchmark_native" as const,
        description: "",
        upstreamUrl: null,
        upstreamRevision: null,
        sourcePaths: [],
        license: null,
        benchmarkIds: [],
        status: "discovered" as const,
        blockers: [],
        runtimeRequirements: [],
        docsPath: null,
        evidence: [],
        variants: [],
        originalUnavailable: null,
        adapterUnavailable: null,
      },
      {
        id: "validated-unrouted",
        name: "Validated",
        family: "custom",
        origin: "benchmark_native" as const,
        description: "",
        upstreamUrl: null,
        upstreamRevision: null,
        sourcePaths: [],
        license: null,
        benchmarkIds: [],
        status: "validated" as const,
        blockers: [],
        runtimeRequirements: [],
        docsPath: null,
        evidence: [],
        variants: [],
        originalUnavailable: null,
        adapterUnavailable: null,
      },
      {
        id: "harbor-unrouted",
        name: "Harbor Unrouted",
        family: "harbor",
        origin: "harbor_native" as const,
        description: "",
        upstreamUrl: null,
        upstreamRevision: null,
        sourcePaths: [],
        license: null,
        benchmarkIds: [],
        status: "discovered" as const,
        blockers: [],
        runtimeRequirements: [],
        docsPath: null,
        evidence: [],
        variants: [],
        originalUnavailable: null,
        adapterUnavailable: null,
      },
    ];
    expect(withCatalogHarnesses(base, undefined)).toBe(base);
    expect(withCatalogHarnesses(base, [catalog[0]], [{ name: "broken-agent", error: "bad row" }])).toBe(base);
    const merged = withCatalogHarnesses(base, catalog, [{ name: "broken-agent", error: "bad row" }]);
    expect(merged.map(/** Read each verdict's harness identifier for order verification. */ (entry) => entry.name)).toEqual([
      "goose",
      "ale-claw",
      "handbook-openhands",
      "validated-unrouted",
      "harbor-unrouted",
    ]);
    expect(merged[1]).toMatchObject({
      name: "ale-claw",
      state: "unavailable",
      reason: "Needs Harbor adapter.",
      routing: { classification: "unproven", evidenceFreshness: "unavailable" },
    });
    expect(merged[2]).toMatchObject({
      name: "handbook-openhands",
      state: "unavailable",
      reason: "Catalog status: discovered; no Harbor runtime integration yet.",
    });
    expect(merged[3]).toMatchObject({
      name: "validated-unrouted",
      state: "unavailable",
      reason: "Catalog status: validated; not in the runnable roster.",
    });
    expect(merged[4]).toMatchObject({
      name: "harbor-unrouted",
      state: "unavailable",
      reason: "Catalog status: discovered; not in the runnable roster.",
    });
  });

  it(
    "selectorVerdictsWithCatalog preserves catalog on refetch error but skips on initial error or pending",
    /** Exercise pending, disabled, empty initial error, and cached refetch error states. */
    () => {
      const goose = agent({ name: "goose" });
      const catalog = [
        {
          id: "handbook-openhands",
          name: "Handbook",
          family: "handbook",
          origin: "benchmark_native" as const,
          description: "",
          upstreamUrl: null,
          upstreamRevision: null,
          sourcePaths: [],
          license: null,
          benchmarkIds: [],
          status: "discovered" as const,
          blockers: ["Needs adapter."],
          runtimeRequirements: [],
          docsPath: null,
          evidence: [],
          variants: [],
          originalUnavailable: null,
          adapterUnavailable: null,
        },
      ];
      expect(
        selectorVerdictsWithCatalog({ isPending: true, isError: false, verdicts: [], unreadable: [] }, catalog),
      ).toEqual([]);
      expect(
        selectorVerdictsWithCatalog({ isPending: false, isError: false, verdicts: [goose], unreadable: [] }, catalog, false),
      ).toEqual([goose]);
      expect(
        selectorVerdictsWithCatalog({ isPending: false, isError: true, verdicts: [], unreadable: [] }, catalog),
      ).toEqual([]);
      expect(
        selectorVerdictsWithCatalog({ isPending: false, isError: true, verdicts: [goose], unreadable: [] }, catalog).map(
          /** Read each merged verdict name. */
          (entry) => entry.name,
        ),
      ).toEqual(["goose", "handbook-openhands"]);
      expect(
        selectorVerdictsWithCatalog(
          { isPending: false, isError: true, verdicts: [], unreadable: [{ name: "broken", error: "bad" }] },
          catalog,
        ).map(/** Read each merged verdict name. */ (entry) => entry.name),
      ).toEqual(["handbook-openhands"]);
    },
  );
});


describe("ownKeyRouteLacksModel on a route never read (STA-866)", () => {
  /** An agent holding one own-key route whose catalog reads as `catalog`. */
  const withRoute = (catalog: NonNullable<AgentRosterEntry["modelRoutes"]>[number]["catalog"]) =>
    agent({ modelRoutes: [{ provider: "anthropic", credentialId: "cred-a", credentialLabel: "A", gateway: "litellm", catalog }] });

  it("proves no absence for a route with no freshness, models or choices", () => {
    const unread = withRoute({ state: "gateway_proven", choices: [] });

    expect(ownKeyRouteUnread(unread.modelRoutes![0])).toBe(true);
    expect(ownKeyRouteLacksModel(unread, "anthropic/haiku", "cred-a")).toBe(false);
  });

  it.each([
    ["a read that left it empty", { state: "gateway_proven" as const, choices: [], freshness: "fresh" as const }],
    ["a populated route with no freshness", { state: "gateway_proven" as const, choices: ["anthropic/sonnet"] }],
  ])("still proves absence for %s", (_name, catalog) => {
    const route = withRoute(catalog);

    expect(ownKeyRouteUnread(route.modelRoutes![0])).toBe(false);
    expect(ownKeyRouteLacksModel(route, "anthropic/haiku", "cred-a")).toBe(true);
  });

  it("proves no absence for an unreadable catalog", () => {
    expect(
      ownKeyRouteLacksModel(withRoute({ state: "gateway_proven", choices: [], freshness: "unavailable" }), "anthropic/haiku", "cred-a"),
    ).toBe(false);
  });

  it("proves no absence for a cut page, and still does for a Studio alias (STA-872)", () => {
    const route = withRoute({ state: "gateway_proven", choices: ["anthropic/sonnet"], freshness: "fresh", truncated: true });

    expect(ownKeyRouteLacksModel(route, "anthropic/haiku", "cred-a")).toBe(false);
    expect(agentOffersByokModel(route, "anthropic/haiku", "cred-a")).toBe(true);
    // The two wrappers follow only for a pick that names the key, as a saved gateway pick does.
    expect(agentUsesGatewayRoute(route, "anthropic/haiku", "litellm", "cred-a")).toBe(true);
    expect(agentOffersModel(route, "anthropic/haiku", "litellm", "cred-a")).toBe(true);
    expect(agentUsesGatewayRoute(route, "anthropic/haiku", "litellm")).toBe(false);
    expect(ownKeyRouteLacksModel(route, "sh-128abc01-muse-gguf", "cred-a")).toBe(true);
    // Nothing but the pick's own key is assumed: no other key, and no keyless provider guess.
    expect(agentOffersByokModel(route, "anthropic/haiku", "cred-b")).toBe(false);
    expect(byokModelProvider(route, "anthropic/haiku")).toBeUndefined();
  });
});

describe("an id-only own-key route and a model's two names (STA-1460)", () => {
  /** An agent whose one key route lists bare or qualified ids and no model objects, as `GET /agents` sends it. */
  const keyed = (provider: "openrouter" | "anthropic", choices: string[]) =>
    agent({ modelRoutes: [{ provider, credentialId: "cred-a", gateway: "litellm",
      catalog: { state: "gateway_proven", freshness: "fresh", choices } }] });

  it.each(["vendor/m", "openrouter/vendor/m"])("lists %s on an OpenRouter key's bare choice", (id) => {
    const row = keyed("openrouter", ["vendor/m"]);

    expect(agentOffersByokModel(row, id, "cred-a")).toBe(true);
    expect(ownKeyRouteLacksModel(row, id, "cred-a")).toBe(false);
  });

  it("leaves a keyless Harbor-name pick past a cut gateway page to the platform, as before", () => {
    const row = { ...keyed("openrouter", ["vendor/m"]),
      gatewayModels: { state: "gateway_proven" as const, freshness: "fresh" as const, truncated: true, choices: [] } };

    expect(gatewayPickPastPage(row, "openrouter/vendor/m", "litellm")).toBe(true);
    expect(gatewayPickPastPage(row, "vendor/m", "litellm")).toBe(false);
  });

  it("strips no prefix on another provider's key, and still misses an absent model", () => {
    const other = keyed("anthropic", ["anthropic/haiku"]);

    expect(ownKeyRouteLacksModel(other, "openrouter/anthropic/haiku", "cred-a")).toBe(true);
    expect(ownKeyRouteLacksModel(keyed("openrouter", ["vendor/m"]), "openrouter/vendor/gone", "cred-a")).toBe(true);
  });
});

describe("saved own-key gateway names", () => {
  const credentialId = "44444444-4444-4444-8444-444444444444";
  /** A listing item carries both names regardless of its position on the card. */
  function model(id: string, provider = "openrouter"): AgentCatalogModel {
    return {
      provider, providerModelId: id, harborModelName: `${provider}/${id}`, displayName: id,
      contextLength: 8192, inputModalities: ["text"], outputModalities: ["text"],
      supportedParameters: [], price: null, efforts: [], isFree: false, available: true,
    };
  }
  /** A credential route with the choices the card held before the listing arrived. */
  function card(choices: string[], provider?: string): AgentRosterEntry {
    return agent({
      modelRoutes: [{
        credentialId, provider, gateway: "litellm",
        catalog: { state: "gateway_proven", freshness: "fresh", choices, truncated: choices.length === 200 },
      }],
    });
  }
  /** A fresh response from the selected credential. */
  function listings(items: AgentCatalogModel[]) {
    return new Map([[credentialId, { freshness: "fresh" as const, liveAccountCatalog: false, items, total: items.length }]]);
  }

  it("keeps both saved OpenRouter names when the model moves past position 200", () => {
    const page = Array.from({ length: 200 }, (_, index) => `vendor/a${String(index).padStart(3, "0")}`);
    const items = [...page, "vendor/m", "vendor/z001", "vendor/z002"].map((id) => model(id));
    const original = card(page, "openrouter");
    const [row] = rosterWithListings([original], listings(items));
    expect(agentOffersByokModel(row, "vendor/m", credentialId)).toBe(true);
    expect(agentOffersByokModel(row, "openrouter/vendor/m", credentialId)).toBe(true);
    expect(ownKeyRouteLacksModel(row, "vendor/m", credentialId)).toBe(false);
    expect(ownKeyRouteLacksModel(row, "openrouter/vendor/m", credentialId)).toBe(false);
    expect(row.modelRoutes![0].catalog.choices.slice(200)).toEqual([
      "openrouter/vendor/m", "openrouter/vendor/z001", "openrouter/vendor/z002",
    ]);
    expect(agentOffersAnyByokModel(row, "vendor/m")).toBe(false);
    expect(agentOffersByokModel(row, "vendor/m", "other")).toBe(false);
    expect(agentOffersByokModel(original, "vendor/m", credentialId)).toBe(true);
    expect(agentOffersByokModel(original, "vendor/m", credentialId, { listedOnly: true })).toBe(false);
    expect(items[200].providerModelId).toBe("vendor/m");
    expect(rosterWithListings([row], listings(items))).toEqual([row]);
  });

  it.each(["cheaperinference", undefined])("does not infer a listing-only alternate on a %s route", (provider) => {
    const item = model("vendor/m", provider);
    const [row] = rosterWithListings([card([], provider)], listings([item]));
    expect(agentOffersByokModel(row, item.harborModelName, credentialId)).toBe(true);
    expect(agentOffersByokModel(row, "vendor/m", credentialId)).toBe(false);
  });

  it("keeps ambiguous alternates out of membership even when only one contender is available", () => {
    const first = model("vendor/m");
    const second = { ...first, harborModelName: "openrouter/vendor/other", available: false };
    const [row] = rosterWithListings([card(["vendor/m"], "openrouter")], listings([first, second]));
    expect(agentOffersByokModel(row, "vendor/m", credentialId)).toBe(false);
    expect(row.modelRoutes![0].catalog.choices).toEqual(["openrouter/vendor/m"]);
  });

  it("resolves ambiguous embedded names the same way before the first overlay", () => {
    const first = model("vendor/m");
    const second = { ...first, harborModelName: "openrouter/vendor/other", available: false };
    const original = card(["vendor/m"], "openrouter");
    const route = original.modelRoutes![0];
    for (const models of [[first, second], [second, first]]) {
      const row = { ...original, modelRoutes: [{ ...route, catalog: { ...route.catalog, models } }] };
      expect(agentOffersByokModel(row, "vendor/m", credentialId)).toBe(false);
      expect(ownKeyRouteLacksModel(row, "vendor/m", credentialId)).toBe(true);
      expect(agentOffersByokModel(row, first.harborModelName, credentialId)).toBe(true);
    }
  });

  it.each([true, false])("keeps the first embedded selection ID for repeated identical names (available %s)", (available) => {
    const item = model("vendor/m");
    const original = card(["vendor/m"], "openrouter");
    const route = original.modelRoutes![0];
    const models = [{ ...item, available }, { ...item, available: !available }];
    const row = { ...original, modelRoutes: [{ ...route, catalog: { ...route.catalog, models } }] };
    expect(agentOffersByokModel(row, "vendor/m", credentialId)).toBe(available);
    expect(agentOffersByokModel(row, "openrouter/vendor/m", credentialId)).toBe(available);
  });

  it.each([true, false])("reserves the exact Harbor name before testing availability (%s)", (available) => {
    const exact = { ...model("m", "cheaperinference"), available };
    const other = { ...model("cheaperinference/m", "cheaperinference"), available: !available };
    const original = card(["cheaperinference/m", "cheaperinference/cheaperinference/m"], "cheaperinference");
    const pick: RunTargetSelection = {
      harness: "goose", credentialId, gateway: "litellm", credentialSource: "byo_api_key", providerModelId: "cheaperinference/m",
    };
    for (const items of [[other, exact], [exact, other]]) {
      const response = listings(items);
      const [row] = rosterWithListings([original], response);
      expect(agentOffersByokModel(row, "cheaperinference/m", credentialId)).toBe(available);
      expect(ownKeyRouteLacksModel(row, "cheaperinference/m", credentialId)).toBe(!available);
      expect(agentOffersByokModel(row, "cheaperinference/cheaperinference/m", credentialId)).toBe(!available);
      expect(credentialListingRefusal([row], [pick], response)).toBe(
        available ? null : "credential 44444444: cheaperinference/m is unavailable on this account",
      );
    }
  });
});

describe("storedListings (STA-872)", () => {
  const KEY = "cred-own";
  /** One model of the key's list as `GET /settings/credentials/{id}/models` sends it. */
  const listed = (i: number, available = true): AgentCatalogModel => ({
    providerModelId: `model-${i}`,
    harborModelName: `anthropic/model-${i}`,
    displayName: `Model ${i}`,
    contextLength: 200_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: ["tools"],
    price: null,
    efforts: [],
    isFree: false,
    available,
  });
  const items = [listed(0), listed(1, false), listed(2)];
  const choices = items.map((model) => model.harborModelName);
  /** langgraph with one own-key route, as `GET /agents?plugin_picks=true` sends it. */
  const row = (catalog: Partial<AgentModelRoute["catalog"]>, name = "langgraph"): AgentRosterEntry =>
    agent({
      name,
      selfHostedModels: undefined,
      modelRoutes: [
        {
          provider: "anthropic",
          credentialId: KEY,
          credentialLabel: "main key",
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices, freshness: "fresh", providerTotal: 3, truncated: false, ...catalog },
        },
      ],
    });
  // The card keeps the list under the route's choice ids (`_own_key_choices`).
  const whole = { models: items.map((model) => ({ ...model, providerModelId: model.harborModelName })) };
  const pick = (providerModelId: string, harness = "langgraph"): RunTargetSelection => ({
    harness,
    providerModelId,
    gateway: "litellm",
    credentialId: KEY,
    credentialSource: "byo_api_key",
  });

  it("leaves out a page, a list not fresh, a route named only by ids and a row no pick reads", () => {
    for (const catalog of [{}, { ...whole, truncated: true }, { ...whole, freshness: "stale" as const }]) {
      expect(storedListings([row(catalog)], [pick(choices[0])]).size).toBe(0);
    }
    // One pick's row lists the key whole and another's only by id: the key is still read.
    const mixed = [row(whole), row({}, "aider")];
    expect(storedListings(mixed, [pick(choices[0]), pick(choices[0], "aider")]).size).toBe(0);
    expect(storedListings(mixed, [pick(choices[0])]).get(KEY)?.items).toEqual(whole.models);
    expect(storedListings([row(whole)], [pick(choices[0], "aider")]).size).toBe(0);
  });

  it("leaves out a key a REST read lists whole, since no listing event re-reads that row", () => {
    expect(storedListings([{ ...row(whole), clientReadSequence: 7 }], [pick(choices[0])]).size).toBe(0);
    // A card row and a REST row naming one key: the key is still read.
    const both = [row(whole), { ...row(whole, "aider"), clientReadSequence: 8 }];
    expect(storedListings(both, [pick(choices[0]), pick(choices[0], "aider")]).size).toBe(0);
  });
});

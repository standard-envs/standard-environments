import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, ModelEndpoint, RunTargetSelection } from "@/contracts";
import {
  judgeEnvironment,
  judgeConfigurationRefusal,
  judgeRouteRefusal,
  targetsUseGateway,
} from "@/data/run-setup";

import {
  agentOffersGatewayModel,
  agentOffersModel,
  agentOffersSelfHostedModel,
  agentUsesGatewayRoute,
  byokRouteLabel,
  catalogModelProvider,
  catalogUnavailableReasonLabel,
  harnessOptionLabel,
  platformRouteLabel,
  modelDiscoveryOptions,
  nativeRouteLabel,
  studioLoadRefusal,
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

  it("appear in model discovery under their own group with the display name", () => {
    const options = modelDiscoveryOptions([agent()]);
    expect(options).toEqual([
      {
        id: ALIAS,
        available: true,
        group: "self-hosted",
        label: "Qwen 3.8 27B · workstation",
      },
    ]);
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

  it("blocks launch when the target's Studio model is not loaded", () => {
    expect(
      studioLoadRefusal([agent()], [target], [studioEndpoint(false)]),
    ).toMatch(/load the self-hosted model/i);
  });

  it("does not block once the Studio model is loaded", () => {
    expect(studioLoadRefusal([agent()], [target], [studioEndpoint(true)])).toBeNull();
  });

  it("refuses launch while the chosen Studio model is reloading (PR 409 round 4)", () => {
    expect(
      studioLoadRefusal([agent()], [target], [studioEndpoint(true)], new Set([ALIAS])),
    ).toMatch(/reloading/i);
    expect(
      studioLoadRefusal([agent()], [target], [studioEndpoint(true)], new Set(["other"])),
    ).toBeNull();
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
});

describe("gateway targets", () => {
  it("retains every BYOK credential identity for a discovery model", () => {
    const providerModelId = "cheaperinference/acme/model";
    const first = "d13b3791-bba3-4ba8-a328-ad21f0696510";
    const second = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const route = (credentialId: string) => ({
      fundingRoute: "byo_api_key" as const,
      provider: "cheaperinference" as const,
      credentialId,
      gateway: "litellm" as const,
      catalog: {
        state: "gateway_proven" as const,
        freshness: "fresh" as const,
        choices: [providerModelId],
      },
    });
    const routed = agent({
      modelRoutes: [route(first), route(second)],
    });

    expect(modelDiscoveryOptions([routed])).toContainEqual({
      id: providerModelId,
      available: true,
      byokCredentialIds: [first, second],
    });
  });

  it("lists native credential-choice models with the credentials that offer them (PR 379 r7)", () => {
    const first = "44444444-4444-4444-8444-444444444444";
    const second = "55555555-5555-4555-8555-555555555555";
    const choice = (credentialId: string, models: string[]) => ({
      credentialId,
      kind: "api_key" as const,
      source: "byo_api_key" as const,
      label: credentialId.slice(0, 4),
      preferred: false,
      modelCatalog: {
        state: "credential_derived" as const,
        choices: models,
      },
    });
    const ambiguous = agent({
      credentialProvider: "openai",
      credentialKinds: ["api_key"],
      credentialChoiceRequired: true,
      modelCatalog: { state: "runtime_default", choices: [] },
      credentialChoices: [
        choice(first, ["gpt-6", "gpt-6-mini"]),
        choice(second, ["gpt-6"]),
      ],
    });

    const options = modelDiscoveryOptions([ambiguous]);
    expect(options).toContainEqual({
      id: "gpt-6",
      available: true,
      nativeCredentialIds: [first, second],
    });
    expect(options).toContainEqual({
      id: "gpt-6-mini",
      available: true,
      nativeCredentialIds: [first],
    });
  });

  it("does not advertise an unavailable BYOK catalog as selectable", () => {
    const providerModelId = "cheaperinference/acme/model";
    const routed = agent({
      modelRoutes: [
        {
          fundingRoute: "byo_api_key",
          provider: "cheaperinference",
          credentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            freshness: "unavailable",
            choices: [providerModelId],
          },
        },
      ],
    });

    expect(modelDiscoveryOptions([routed])).toContainEqual(
      expect.objectContaining({ id: providerModelId, available: false }),
    );
  });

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
    expect(modelDiscoveryOptions([routed]).map((option) => option.id)).toContain(
      "openai/gpt-4.1",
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

const SELF_HOSTED_JUDGE = {
  id: "self-hosted",
  state: "live" as const,
  models: [{ slug: "sh-1a2b3c4d-gemma-4-2b", efforts: [] }],
  label: "self-hosted",
  credentialProvider: "self_hosted",
  judgeSelector: "provider_route" as const,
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
      judgeEnvironment("self-hosted", "sh-1a2b3c4d-gemma-4-2b", undefined, "", "openai"),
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
      "Add an API key to enumerate models.",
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
  // Exactly what the API emits (litellm_proxy._load_platform_models): a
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
    expect(platformRouteLabel(withRows, "cheaperinference/gpt-4.1-nano")).toBe(
      "CheaperInference · platform key",
    );
    expect(platformRouteLabel(withRows, "inclusionai/ling-3.0-flash-fin:free")).toBe(
      "OpenRouter · platform key",
    );
    expect(platformRouteLabel(withRows, "cheaperinference/typed-in")).toBe("Platform key");
    expect(platformRouteLabel(undefined, undefined)).toBe("Platform key");
  });

  it("labels a user-funded route by provider and credential, with no gateway suffix", () => {
    const catalog = { state: "gateway_proven", choices: [], freshness: "fresh" } as const;
    expect(
      byokRouteLabel({
        fundingRoute: "byo_api_key",
        provider: "cheaperinference",
        credentialId: "c1",
        credentialLabel: "main key",
        gateway: "litellm",
        catalog,
      }),
    ).toBe("CheaperInference · main key");
    expect(
      byokRouteLabel({ fundingRoute: "byo_api_key", credentialId: "c1", gateway: "litellm", catalog }),
    ).toBe("BYO key");
  });
});

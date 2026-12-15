import { describe, expect, it } from "vitest";

import type { AgentCatalogModel, AgentRosterEntry } from "@/contracts";
import { agentOffersByokModel, credentialListingRefusal, rosterWithListings } from "@/lib/harness-routing";
import { pickedCatalogModel } from "@/lib/launch-options";
import {
  directModelOptions,
  byokModelOptions,
  byokModelOptionsWithListings,
  catalogModelToOption,
  liveModelFromOption,
  mergeModelOptions,
  modelOptionIds,
  ownerKeysModelOptions,
  rankAndFilterModelOptions,
  type OpenRouterModelOption,
} from "@/lib/model-search";

function option(
  providerModelId: string,
  overrides: Partial<OpenRouterModelOption> = {},
): OpenRouterModelOption {
  return {
    providerModelId,
    displayName: providerModelId,
    available: true,
    routes: ["direct"],
    ...overrides,
  };
}

describe("rankAndFilterModelOptions", () => {
  it("ranks an exact match ahead of a prefix match ahead of a substring match", () => {
    const options = [
      option("acme/ling-flash", { displayName: "Ling Flash" }),
      option("acme/flash-ling", { displayName: "Flash Ling" }),
      option("acme/ling", { displayName: "Ling" }),
    ];

    const ranked = rankAndFilterModelOptions(options, { query: "ling" });

    expect(ranked.map((item) => item.providerModelId)).toEqual([
      "acme/ling",
      "acme/ling-flash",
      "acme/flash-ling",
    ]);
  });

  it("matches case-insensitively over id and display name", () => {
    const options = [option("acme/model-a", { displayName: "Totally Unrelated" })];

    expect(rankAndFilterModelOptions(options, { query: "ACME/MODEL-A" })).toHaveLength(1);
    expect(rankAndFilterModelOptions(options, { query: "unrelated" })).toHaveLength(1);
    expect(rankAndFilterModelOptions(options, { query: "no-match" })).toHaveLength(0);
  });

  it("keeps only zero-priced models under the free-only filter", () => {
    const options = [
      option("acme/free", { isFree: true }),
      option("acme/paid", { isFree: false }),
      option("acme/unknown"),
    ];

    const filtered = rankAndFilterModelOptions(options, { freeOnly: true });

    expect(filtered.map((item) => item.providerModelId)).toEqual(["acme/free"]);
  });

  it("preserves incoming order when there is no query", () => {
    const options = [option("acme/b"), option("acme/a"), option("acme/c")];

    expect(rankAndFilterModelOptions(options).map((item) => item.providerModelId)).toEqual([
      "acme/b",
      "acme/a",
      "acme/c",
    ]);
  });
});

describe("mergeModelOptions", () => {
  it("keeps an equal Platform and CheaperInference BYOK model distinct", () => {
    const platform = option("cheaperinference/acme/model", {
      routes: ["owner_keys"],
    });
    const byok = option("cheaperinference/acme/model", {
      routes: ["byo_api_key"],
      credentialId: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
      credentialProvider: "cheaperinference",
    });

    expect(mergeModelOptions([platform], [byok])).toEqual([platform, byok]);
  });

  it("unions routes for a model id offered by more than one source", () => {
    const direct = [option("acme/shared", { routes: ["direct"] })];
    const platform = [option("acme/shared", { routes: ["owner_keys"] })];

    const merged = mergeModelOptions(direct, platform);

    expect(merged).toHaveLength(1);
    expect([...merged[0].routes].sort()).toEqual(["direct", "owner_keys"]);
  });

  it("keeps distinct ids as separate rows", () => {
    const direct = [option("acme/native")];
    const platform = [option("acme/gateway-only", { routes: ["owner_keys"] })];

    expect(mergeModelOptions(direct, platform).map((o) => o.providerModelId).sort()).toEqual([
      "acme/gateway-only",
      "acme/native",
    ]);
  });

  it("prefers a real display name over an id echoed back as a name", () => {
    const direct = [option("acme/shared", { displayName: "Real Name" })];
    const platform = [
      option("acme/shared", { displayName: "acme/shared", routes: ["owner_keys"] }),
    ];

    const merged = mergeModelOptions(direct, platform);

    expect(merged[0].displayName).toBe("Real Name");
  });

  it("is available if any contributing source reports it available", () => {
    const direct = [option("acme/shared", { available: false })];
    const platform = [option("acme/shared", { available: true, routes: ["owner_keys"] })];

    expect(mergeModelOptions(direct, platform)[0].available).toBe(true);
  });

  it("prefers the later option's pricing and capabilities when both carry real metadata (PR 236, Codex P2, PRRT_kwDOT8sw5c6fmsfh)", () => {
    const embedded = [
      option("acme/shared", {
        displayName: "Shared Model",
        isFree: false,
        price: null,
        contextLength: 8_000,
        sourceFreshness: "fresh",
      }),
    ];
    const live = [
      option("acme/shared", {
        displayName: "Shared Model",
        isFree: true,
        price: null,
        contextLength: 128_000,
        sourceFreshness: "fresh",
      }),
    ];

    const merged = mergeModelOptions(embedded, live);

    expect(merged[0].isFree).toBe(true);
    expect(merged[0].contextLength).toBe(128_000);
  });

  it("still keeps the embedded metadata when the later option is an id-only stub", () => {
    const embedded = [
      option("acme/shared", { displayName: "Shared Model", contextLength: 8_000 }),
    ];
    const platform = [
      option("acme/shared", { displayName: "acme/shared", routes: ["owner_keys"] }),
    ];

    const merged = mergeModelOptions(embedded, platform);

    expect(merged[0].displayName).toBe("Shared Model");
    expect(merged[0].contextLength).toBe(8_000);
  });
});

describe("byokModelOptions", () => {
  it("carries the credential identity but only the canonical model name", () => {
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const routed = {
      ...openRouterAgent(),
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId,
          gateway: "litellm" as const,
          catalog: {
            state: "gateway_proven" as const,
            choices: ["cheaperinference/acme/model"],
            freshness: "fresh" as const,
          },
        },
      ],
    };

    expect(byokModelOptions(routed)).toEqual([
      expect.objectContaining({
        providerModelId: "cheaperinference/acme/model",
        routes: ["byo_api_key"],
        credentialId,
        credentialProvider: "cheaperinference",
      }),
    ]);
  });
});

describe("byokModelOptionsWithListings (ticket 424, Codex r1)", () => {
  const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
  // Production shape (`_live_catalog` puts `harbor_model_name` in `choices`;
  // the listing carries the bare provider id beside it).
  const routed = {
    ...openRouterAgent(),
    modelRoutes: [
      {
        provider: "cheaperinference",
        credentialId,
        gateway: "litellm" as const,
        catalog: {
          state: "gateway_proven" as const,
          choices: ["cheaperinference/claude-fable-5.1"],
          freshness: "fresh" as const,
        },
      },
    ],
  };
  const listed: AgentCatalogModel = {
    providerModelId: "claude-fable-5.1",
    harborModelName: "cheaperinference/claude-fable-5.1",
    displayName: "Claude Fable 5.1",
    contextLength: 1000000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: {
      inputUsdPerToken: "0.000007",
      outputUsdPerToken: "0.000035",
      requestUsd: null,
      imageUsd: null,
      webSearchUsd: null,
      internalReasoningUsd: null,
      inputCacheReadUsdPerToken: null,
      inputCacheWriteUsdPerToken: null,
      currency: "USD",
      tokenUnit: "token",
      requestUnit: "request",
      imageUnit: "image",
      observedAt: "2026-09-16T23:00:43.253Z",
    },
    efforts: [],
    isFree: false,
    available: true,
  };

  it("matches the listing by harbor model name and keeps the submitted id", () => {
    const options = byokModelOptionsWithListings(
      routed,
      new Map([[credentialId, { items: [listed], total: 1, freshness: "fresh" as const }]]),
    );
    expect(options).toEqual([
      expect.objectContaining({
        providerModelId: "cheaperinference/claude-fable-5.1",
        displayName: "Claude Fable 5.1",
        price: expect.objectContaining({ inputUsdPerToken: "0.000007" }),
        credentialId,
        sourceFreshness: "fresh",
      }),
    ]);
  });

  it("matches a bare roster choice to its Harbor name without duplicating it", () => {
    const bare = { ...routed, modelRoutes: routed.modelRoutes.map((route) => ({
      ...route, catalog: { ...route.catalog, choices: [listed.providerModelId] },
    })) };
    const options = byokModelOptionsWithListings(
      bare,
      new Map([[credentialId, { items: [listed], total: 1, freshness: "fresh" as const }]]),
    );
    expect(options).toEqual([expect.objectContaining({
      providerModelId: listed.providerModelId,
      displayName: "Claude Fable 5.1",
      credentialId,
    })]);
  });

  it("keeps one searchable option per key and Harbor name on raw and overlaid cards", () => {
    const bare = "vendor/m";
    const qualified = "openrouter/vendor/m";
    const item = { ...listed, provider: "openrouter", providerModelId: bare, harborModelName: qualified };
    const listings = new Map([[credentialId, { items: [item], total: 1, freshness: "fresh" as const }]]);
    const [route] = routed.modelRoutes;
    for (const choices of [[bare], [qualified], [bare, qualified], [qualified, bare], []]) {
      const own = { ...route, provider: "openrouter", catalog: { ...route.catalog, choices } };
      const row = { ...routed, modelRoutes: [own, own] };
      const preferred = choices.includes(bare) ? bare : qualified;
      for (const card of [row, ...rosterWithListings([row], listings)]) {
        const options = byokModelOptionsWithListings(card, listings);
        expect(options.map((entry) => entry.providerModelId)).toEqual([preferred]);
        expect(liveModelFromOption(options[0]).harborModelName).toBe(qualified);
        for (const query of [bare, qualified]) {
          const ranked = rankAndFilterModelOptions([option(`${query}-suffix`), ...options], { query });
          expect(ranked[0].credentialId).toBe(credentialId);
        }
      }
    }
  });

  it("keeps embedded selection IDs and projects the same list separately on sibling releases", () => {
    const item = { ...listed, provider: "openrouter", providerModelId: "vendor/m", harborModelName: "openrouter/vendor/m" };
    const listings = new Map([[credentialId, { items: [item], total: 1, freshness: "fresh" as const }]]);
    const route = { ...routed.modelRoutes[0], provider: "openrouter" };
    const cards = [
      { ...routed, listedVersion: "1", modelRoutes: [{ ...route, catalog: { ...route.catalog, choices: [], models: [item] } }] },
      { ...routed, listedVersion: "2", modelRoutes: [{ ...route, catalog: { ...route.catalog, choices: ["vendor/a"] } }] },
    ];
    for (const rows of [cards, rosterWithListings(cards, listings)]) {
      expect(rows.map((row) => byokModelOptionsWithListings(row, listings)[0].providerModelId))
        .toEqual(["vendor/m", "openrouter/vendor/m"]);
    }
  });

  it("keeps the offered spelling across repeated routes and disabled overlays", () => {
    const item = { ...listed, available: false };
    const listings = new Map([[credentialId, { items: [item], total: 1, freshness: "fresh" as const }]]);
    const [route] = routed.modelRoutes;
    const bare = { ...route, catalog: { ...route.catalog, choices: [listed.providerModelId] } };
    for (const modelRoutes of [[route, bare], [bare, route]]) {
      const [row] = rosterWithListings([{ ...routed, modelRoutes }], listings);
      const [again] = rosterWithListings([row], listings);
      expect(again.modelRoutes?.map((entry) => entry.catalog.choices)).toEqual([[], []]);
      expect(byokModelOptionsWithListings(again, listings)).toEqual([
        expect.objectContaining({ providerModelId: "claude-fable-5.1", available: false }),
      ]);
    }
  });

  it("prices the exact owner even if another item's provider ID is its Harbor name", () => {
    const other = {
      ...listed, providerModelId: listed.harborModelName, harborModelName: "cheaperinference/cheaperinference/claude-fable-5.1",
      displayName: "Other", efforts: ["high"], price: null,
    };
    const disabled = { ...listed, available: false, availabilityReason: "provider_unavailable" as const };
    for (const items of [[other, disabled], [disabled, other]]) {
      const options = byokModelOptionsWithListings(routed, new Map([[credentialId, { items, total: 2, freshness: "fresh" }]]));
      expect(options).toMatchObject([
        { providerModelId: "cheaperinference/claude-fable-5.1", available: false, availabilityReason: "provider_unavailable",
          price: { inputUsdPerToken: "0.000007" }, efforts: [] },
        { providerModelId: "cheaperinference/cheaperinference/claude-fable-5.1", available: true, price: null, efforts: ["high"] },
      ]);
    }
  });

  it.each([true, false])("uses the first repeated provider and Harbor ID even when availability differs (first available %s)", (available) => {
    const id = "deepseek/deepseek-flash";
    const first = { ...listed, provider: "deepseek", providerModelId: "deepseek-flash", harborModelName: id,
      displayName: "Flash", available: true, efforts: ["high"] };
    const disabled = { ...first, available: false, availabilityReason: "provider_unavailable" as const,
      price: null, efforts: ["low"] };
    const items = available ? [first, disabled] : [disabled, first];
    const route = { ...routed.modelRoutes[0], provider: "deepseek",
      catalog: { ...routed.modelRoutes[0].catalog, choices: [id, id] } };
    const row = { ...routed, modelRoutes: [route] };
    const listings = new Map([[credentialId, { items, total: 2, freshness: "fresh" as const }]]);
    const target = { harness: row.name, credentialId, gateway: "litellm" as const,
      credentialSource: "byo_api_key" as const, providerModelId: id };
    const [overlaid] = rosterWithListings([row], listings);
    const expected = { providerModelId: id, available, efforts: available ? ["high"] : ["low"],
      price: available ? listed.price : null };
    expect(byokModelOptionsWithListings(row, listings)).toMatchObject([expected]);
    expect(byokModelOptions(overlaid)).toMatchObject([expected]);
    expect(pickedCatalogModel(overlaid, target, true)).toMatchObject(expected);
    expect(agentOffersByokModel(overlaid, id, credentialId)).toBe(available);
    expect(credentialListingRefusal([overlaid], [target], listings)).toEqual(
      available ? null : "credential 9a9e3327: deepseek/deepseek-flash is provider_unavailable on this account",
    );
  });

  it("does not gain a second spelling or a model from a stale credential response", () => {
    const item = { ...listed, provider: "openrouter", providerModelId: "vendor/m", harborModelName: "openrouter/vendor/m" };
    const stale = new Map([[credentialId, { items: [item], total: 1, freshness: "stale" as const }]]);
    const route = { ...routed.modelRoutes[0], provider: "openrouter" };
    const catalog = { ...route.catalog, choices: ["vendor/m"] };
    const row = { ...routed, modelRoutes: [{ ...route, catalog }] };
    const options = byokModelOptionsWithListings(row, stale);
    expect(options.map(modelOptionIds)).toEqual([["vendor/m"]]);
    const empty = { ...catalog, choices: [], freshness: "stale" as const };
    expect(byokModelOptionsWithListings({ ...row, modelRoutes: [{ ...route, catalog: empty }] }, stale)).toEqual([]);
  });

  it("keeps a newer roster observation ahead of an older stored response", () => {
    const [route] = routed.modelRoutes;
    const row = { ...routed, modelRoutes: [{ ...route, catalog: { ...route.catalog, observedAt: "2026-12-15T12:00:00Z" } }] };
    const listing = { items: [], total: 0, freshness: "fresh" as const, observedAt: "2026-12-15T11:00:00Z" };
    expect(byokModelOptionsWithListings(row, new Map([[credentialId, listing]]))).toMatchObject([
      { providerModelId: "cheaperinference/claude-fable-5.1" },
    ]);
  });

  it("drops a credential's rows when its listing says unavailable", () => {
    const options = byokModelOptionsWithListings(
      routed,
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
    expect(options).toEqual([]);
  });

  it("replaces a roster row with what a fresh listing names instead (Codex r2, r4)", () => {
    const other = {
      ...listed,
      providerModelId: "other-model",
      harborModelName: "cheaperinference/other-model",
      displayName: "Other Model",
    };
    const options = byokModelOptionsWithListings(
      routed,
      new Map([[credentialId, { items: [other], total: 1, freshness: "fresh" as const }]]),
    );
    // The roster's model is gone; the listing-only model is selectable with
    // its Harbor name as the submitted id and the route's credential.
    expect(options).toEqual([
      expect.objectContaining({
        providerModelId: "cheaperinference/other-model",
        displayName: "Other Model",
        credentialId,
        credentialProvider: "cheaperinference",
        sourceFreshness: "fresh",
      }),
    ]);
  });

  it("lists the same model once per credential, not once overall (Codex r6)", () => {
    const secondCredential = "d13b3791-bba3-4ba8-a328-ad21f0696510";
    const twoRoutes = {
      ...routed,
      modelRoutes: [
        ...routed.modelRoutes,
        {
          ...routed.modelRoutes[0],
          credentialId: secondCredential,
          catalog: { ...routed.modelRoutes[0].catalog, choices: [] },
        },
      ],
    };
    const options = byokModelOptionsWithListings(
      twoRoutes,
      new Map([
        [credentialId, { items: [listed], total: 1, freshness: "fresh" as const }],
        [secondCredential, { items: [listed], total: 1, freshness: "fresh" as const }],
      ]),
    );
    expect(
      options.map((option) => [option.credentialId, option.providerModelId]),
    ).toEqual([
      [credentialId, "cheaperinference/claude-fable-5.1"],
      [secondCredential, "cheaperinference/claude-fable-5.1"],
    ]);
  });

  it("does not add listing-only models from a stale listing", () => {
    const other = { ...listed, harborModelName: "cheaperinference/other-model" };
    const options = byokModelOptionsWithListings(
      routed,
      new Map([[credentialId, { items: [other], total: 1, freshness: "stale" as const }]]),
    );
    expect(options.map((option) => option.providerModelId)).toEqual([
      "cheaperinference/claude-fable-5.1",
    ]);
  });

  it("keeps the id-only row when only a stale listing lacks it", () => {
    const gone = { ...listed, harborModelName: "cheaperinference/other-model" };
    const options = byokModelOptionsWithListings(
      routed,
      new Map([[credentialId, { items: [gone], total: 1, freshness: "stale" as const }]]),
    );
    expect(options).toEqual([
      expect.objectContaining({ providerModelId: "cheaperinference/claude-fable-5.1" }),
    ]);
  });

  it("keeps the id-only row while the listing has not loaded", () => {
    expect(byokModelOptionsWithListings(routed, new Map())).toEqual([
      expect.objectContaining({
        providerModelId: "cheaperinference/claude-fable-5.1",
        displayName: "cheaperinference/claude-fable-5.1",
      }),
    ]);
  });
});

function openRouterAgent(
  overrides: Partial<AgentRosterEntry> = {},
): AgentRosterEntry {
  return {
    name: "aider",
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["openrouter"],
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "credential_derived", choices: [] },
    ...overrides,
  };
}

describe("directModelOptions", () => {
  it("reads the embedded live model catalog when present", () => {
    const agent = openRouterAgent({
      modelCatalog: {
        state: "credential_derived",
        choices: ["acme/model"],
        models: [
          {
            providerModelId: "acme/model",
            harborModelName: "openrouter/acme/model",
            displayName: "Acme Model",
            contextLength: 1000,
            inputModalities: [],
            outputModalities: [],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: true,
            available: true,
          },
        ],
      },
    });

    expect(directModelOptions(agent)).toEqual([
      expect.objectContaining({ providerModelId: "acme/model", routes: ["direct"] }),
    ]);
  });

  it("falls back to bare id choices when no live model list exists", () => {
    const agent = openRouterAgent({
      modelCatalog: { state: "credential_derived", choices: ["acme/legacy"] },
    });

    expect(directModelOptions(agent)).toEqual([
      { providerModelId: "acme/legacy", displayName: "acme/legacy", available: true, routes: ["direct"] },
    ]);
  });

  it("gates a stale embedded catalog unselectable without hiding its rows (ticket 169 §2)", () => {
    const agent = openRouterAgent({
      modelCatalog: {
        state: "credential_derived",
        choices: ["acme/model"],
        freshness: "stale",
        reason: "cache_expired",
        models: [
          {
            providerModelId: "acme/model",
            harborModelName: "openrouter/acme/model",
            displayName: "Acme Model",
            contextLength: 1000,
            inputModalities: [],
            outputModalities: [],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: true,
            available: true,
          },
        ],
      },
    });

    expect(directModelOptions(agent)).toEqual([
      expect.objectContaining({
        providerModelId: "acme/model",
        available: false,
        availabilityReason: "cache_expired",
      }),
    ]);
  });

  it("contributes nothing for a gateway-proven row (193): ownerKeysModelOptions owns it", () => {
    const agent = openRouterAgent({
      credentialProvider: undefined,
      modelCatalog: {
        state: "gateway_proven",
        choices: ["acme/model"],
        freshness: "fresh",
        models: [
          {
            providerModelId: "acme/model",
            harborModelName: "openrouter/acme/model",
            displayName: "Acme Model",
            contextLength: 1000,
            inputModalities: [],
            outputModalities: [],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: true,
            available: true,
          },
        ],
      },
    });

    expect(directModelOptions(agent)).toEqual([]);
  });
});

describe("ownerKeysModelOptions", () => {
  it("retains the gateway-smoke model as a platform route when no proxy catalog lists it", () => {
    const agent = openRouterAgent({
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openrouter"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/acme/canary",
      },
    });

    expect(ownerKeysModelOptions(agent)).toEqual([
      expect.objectContaining({ providerModelId: "acme/canary", routes: ["owner_keys"] }),
    ]);
  });

  it("does not duplicate the smoke model once the proxy catalog already lists it", () => {
    const agent = openRouterAgent({
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openrouter"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/acme/canary",
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: ["acme/canary"],
        freshness: "fresh",
      },
    });

    expect(ownerKeysModelOptions(agent)).toHaveLength(1);
  });

  it("stamps every unstamped choices-only row as the platform key's provider (Codex, PR 412 r2; PR 413 r14)", () => {
    const agent = openRouterAgent({
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openrouter"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/acme/canary",
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: ["acme/canary", "acme/other"],
        freshness: "fresh",
      },
    });

    const options = ownerKeysModelOptions(agent);
    expect(options.find((o) => o.providerModelId === "acme/canary")?.provider).toBe("openrouter");
    expect(options.find((o) => o.providerModelId === "acme/other")?.provider).toBe("openrouter");
  });

  it("empties the proxy catalog rows when unavailable but keeps the retained canary (ticket 169 §2)", () => {
    const agent = openRouterAgent({
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openrouter"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/acme/canary",
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: ["acme/other"],
        freshness: "unavailable",
        reason: "credential_unusable",
      },
    });

    expect(ownerKeysModelOptions(agent)).toEqual([
      expect.objectContaining({ providerModelId: "acme/canary", routes: ["owner_keys"] }),
    ]);
  });
});


describe("live-search options carry the catalog tiers (PR 388 r1)", () => {
  const astra = {
    providerModelId: "gpt-6-astra",
    harborModelName: "openai/gpt-6-astra",
    displayName: "GPT-6 Astra",
    contextLength: 400_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: ["reasoning"],
    price: null,
    efforts: ["low", "high"],
    defaultEffort: "high",
    isFree: false,
    available: true,
  } as const;

  it("keeps efforts and the default on the option and rebuilds a catalog model from it", () => {
    const picked = catalogModelToOption(astra, "direct", "fresh");
    expect(picked.efforts).toEqual(["low", "high"]);
    expect(picked.defaultEffort).toBe("high");
    expect(liveModelFromOption(picked)).toMatchObject({
      providerModelId: "gpt-6-astra",
      efforts: ["low", "high"],
      defaultEffort: "high",
      available: true,
    });
  });

  it("carries the API's provider stamp onto the option, never a parsed Harbor prefix (2026-09-16)", () => {
    expect(
      catalogModelToOption({ ...astra, provider: "cheaperinference" }, "owner_keys").provider,
    ).toBe("cheaperinference");
    expect(catalogModelToOption(astra, "owner_keys").provider).toBeUndefined();
    expect(option("vendor/unknown").provider).toBeUndefined();
  });

  it("gives an id-only option no tiers, so bound controls stay hidden", () => {
    const model = liveModelFromOption(option("vendor/unknown"));
    expect(model.efforts).toEqual([]);
    expect(model.defaultEffort).toBeUndefined();
  });
});

import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { AgentCatalogModel, AgentModelRoute, AgentRosterEntry, Credential, RunTargetSelection } from "@/contracts";
import * as client from "@/data/client";
import { credentialListingRefusal, rosterWithListings, storedListings } from "@/lib/harness-routing";
import { byokModelOptionsWithListings } from "@/lib/model-search";

import { credentialRouteRefusal } from "./credential-switch";
import {
  resolveRunTargetRefusal,
  resolveRunTargets,
  runTargetRefusal,
  useDelistedTargetConfirmation, selectAvailableTargets } from "./run-setup";

function agent(overrides: Partial<AgentRosterEntry> = {}): AgentRosterEntry {
  return {
    name: "aider",
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: "cred-1",
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["openrouter"],
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: ["acme/one"],
      freshness: "fresh",
      models: [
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
    },
    ...overrides,
  };
}

describe("launch gate on stored CLI lists", () => {
  // A codex card switched to 0.158.0 after picking its model on the newest list.
  const switched = {
    harness: "codex",
    harnessVersion: "0.158.0",
    providerModelId: "acme/one",
    credentialId: "cred-1",
    modelFreshness: "fresh" as const,
  };
  const codexAt = (catalog: Partial<AgentRosterEntry["modelCatalog"]>) =>
    agent({
      name: "codex",
      listedVersion: "0.158.0",
      modelCatalog: { ...agent().modelCatalog, userListed: true, ...catalog },
    });

  it.each([
    ["listing", { freshness: "unavailable" as const, reason: "listing" as const, models: [] }],
    [
      "failed",
      { freshness: "unavailable" as const, reason: "listing_timed_out" as const, models: [] },
    ],
  ])("blocks launch while the card's release is %s, whatever its pick's freshness", (_state, catalog) => {
    expect(resolveRunTargetRefusal([codexAt(catalog)], [switched])).not.toBeNull();
  });

  it("says why in words, not the reason code (browser walk, 2026-10-02)", () => {
    const listing = codexAt({ freshness: "unavailable", reason: "listing", models: [] });

    expect(resolveRunTargetRefusal([listing], [switched])).toBe(
      "The main VM is listing this sign-in's models…",
    );
  });

  it("launches once the card's release lists its model", () => {
    expect(resolveRunTargetRefusal([codexAt({})], [switched])).toBeNull();
  });

  // T14b: a whole fresh list that lacks the pick keeps Run disabled; a partial page never does (169 §2).
  const [acmeOne] = agent().modelCatalog.models ?? [];
  const acmeTwo = { ...acmeOne, providerModelId: "acme/two", harborModelName: "openrouter/acme/two", displayName: "acme/two" };
  const onlyTwo = { choices: ["acme/two"], models: [acmeTwo] };

  it("names the model a fresh whole list lacks", () => {
    expect(runTargetRefusal([codexAt(onlyTwo)], [switched])).toBe(
      "codex 0.158.0 does not offer acme/one with this credential; pick a model it lists.",
    );
  });

  it("names it when the list was taken at the card's own release", () => {
    expect(runTargetRefusal([codexAt({ ...onlyTwo, listedRelease: "0.158.0" })], [switched])).toBe(
      "codex 0.158.0 does not offer acme/one with this credential; pick a model it lists.",
    );
  });

  it("stays silent when the list is another release's fallback (PR 2688 r1)", () => {
    expect(
      runTargetRefusal([codexAt({ ...onlyTwo, listedRelease: "0.159.3" })], [switched]),
    ).toBeNull();
  });

  it("stays silent when only a partial page lacks the pick", () => {
    const paged = agent({ name: "codex", listedVersion: "0.158.0", modelCatalog: { ...agent().modelCatalog, ...onlyTwo } });
    expect(runTargetRefusal([paged], [{ ...switched, modelFreshness: undefined }])).toBeNull();
  });

  it("keeps a stale whole list's own refusal", () => {
    const refusal = runTargetRefusal([codexAt({ ...onlyTwo, freshness: "stale" })], [switched]);
    expect(refusal).not.toBeNull();
    expect(refusal).not.toContain("does not offer");
  });
});

describe("resolveRunTargets", () => {
  it("keeps a live-only pick that is fresh but outside the embedded snapshot (PR 236, Greptile P1)", () => {
    const roster = [agent()];
    const chosen = [
      {
        harness: "aider",
        providerModelId: "acme/live-only",
        credentialId: "cred-1",
      },
    ];

    expect(resolveRunTargets(roster, chosen)).toEqual(chosen);
  });

  it("fills a native target's missing credential from the roster instead of refusing (488)", () => {
    const roster = [agent()];
    const chosen = [{ harness: "aider", providerModelId: "acme/one" }];
    expect(resolveRunTargets(roster, chosen)).toEqual([
      {
        harness: "aider",
        providerModelId: "acme/one",
        credentialId: "cred-1",
        credentialSource: "byo_api_key",
      },
    ]);
    expect(resolveRunTargetRefusal(roster, chosen)).toBeNull();
  });

  it("does not refuse a native target the roster cannot fill in; the model checks decide (488)", () => {
    const roster = [agent({ satisfyingCredentialId: undefined, credentialChoices: [] })];
    const chosen = [{ harness: "aider", providerModelId: "acme/one" }];
    expect(resolveRunTargetRefusal(roster, chosen)).toBeNull();
  });

  it("still refuses an explicitly unavailable model", () => {
    const roster = [
      agent({
        modelCatalog: {
          state: "credential_derived",
          choices: ["acme/one"],
          freshness: "fresh",
          models: [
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
              available: false,
              availabilityReason: "provider_unavailable",
            },
          ],
        },
      }),
    ];
    const chosen = [
      { harness: "aider", providerModelId: "acme/one", credentialId: "cred-1" },
    ];

    expect(resolveRunTargets(roster, chosen)).toEqual([]);
  });

  it("still refuses a stale catalog even for a previously-embedded model", () => {
    const roster = [
      agent({
        modelCatalog: {
          state: "credential_derived",
          choices: ["acme/one"],
          freshness: "stale",
          reason: "cache_expired",
          models: [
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
        },
      }),
    ];
    const chosen = [
      { harness: "aider", providerModelId: "acme/one", credentialId: "cred-1" },
    ];

    expect(resolveRunTargets(roster, chosen)).toEqual([]);
  });

  it("accepts a live-fresh pick despite a stale embedded catalog (PR 236, Greptile P1)", () => {
    const roster = [
      agent({
        modelCatalog: {
          state: "credential_derived",
          choices: ["acme/one"],
          freshness: "stale",
          reason: "cache_expired",
          models: [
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
        },
      }),
    ];
    const chosen = [
      {
        harness: "aider",
        providerModelId: "acme/one",
        credentialId: "cred-1",
        modelFreshness: "fresh" as const,
      },
    ];

    expect(resolveRunTargets(roster, chosen)).toEqual(chosen);
  });

  it("still refuses a live-fresh pick that is explicitly unavailable in the snapshot", () => {
    const roster = [
      agent({
        modelCatalog: {
          state: "credential_derived",
          choices: ["acme/one"],
          freshness: "stale",
          reason: "cache_expired",
          models: [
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
              available: false,
              availabilityReason: "provider_unavailable",
            },
          ],
        },
      }),
    ];
    const chosen = [
      {
        harness: "aider",
        providerModelId: "acme/one",
        credentialId: "cred-1",
        modelFreshness: "fresh" as const,
      },
    ];

    expect(resolveRunTargets(roster, chosen)).toEqual([]);
  });

  it("keeps a page-absent pick current until it is confirmed delisted (ticket 169, Codex thread PRRT_kwDOT8sw5c6fmk6r)", () => {
    const roster = [agent()];
    const chosen = [
      { harness: "aider", providerModelId: "acme/live-only", credentialId: "cred-1" },
    ];

    expect(resolveRunTargets(roster, chosen, new Set())).toEqual(chosen);
  });

  it("refuses a page-absent pick once a live lookup confirms it delisted", () => {
    const roster = [agent()];
    const chosen = [
      { harness: "aider", providerModelId: "acme/live-only", credentialId: "cred-1" },
    ];

    expect(
      resolveRunTargets(roster, chosen, new Set(["aider::acme/live-only"])),
    ).toEqual([]);
  });

});

describe("runTargetRefusal", () => {
  // Review finding shown invalid: Code rule 2's docstring is for named functions; a test
  // callback is described by its title, like the other web test callbacks.
  it("keeps an empty field on the runtime default and refuses a pick the roster lacks", () => {
    const listed = agent({
      modelCatalog: { state: "runtime_default", choices: [] },
    });
    expect(runTargetRefusal([listed], [{ harness: "aider", credentialId: "cred-1" }])).toBeNull();
    expect(
      runTargetRefusal([listed], [{ harness: "aider", providerModelId: "meta/muse-3", credentialId: "cred-1" }]),
    ).toBe("The selected model is no longer in the server roster.");
  });

  it("asks for what a card that picked nothing by itself still needs (2026-12-24)", () => {
    const unpicked = agent({ satisfyingCredentialId: undefined, satisfyingCredentialSource: undefined });
    expect(runTargetRefusal([unpicked], [{ harness: "aider" }])).toBe("Choose a credential for aider.");
    expect(runTargetRefusal([unpicked], [{ harness: "aider", gateway: "litellm" }])).toBe(
      "Pick a model to start the run.",
    );
    // A proxy's card: the levels are its model's, so the model is asked for first.
    const levelled = agent({
      launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["low"], required: true, source: "agent_option" }],
    } as Partial<AgentRosterEntry>);
    expect(runTargetRefusal([levelled], [{ harness: "aider", credentialId: "cred-1" }])).toBe(
      "Pick a model to start the run.",
    );
  });

  it("asks a CLI with no maker for a credential while a saved proxy waits for the pick", () => {
    const platformOnly = agent({
      name: "opencode",
      credentialProvider: undefined,
      credentialKinds: [],
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { ...agent().modelCatalog, state: "gateway_proven" },
    });
    const withProxy: AgentRosterEntry = {
      ...platformOnly,
      credentialChoices: [
        {
          credentialId: "proxy-1",
          provider: "anthropic",
          kind: "api_proxy",
          source: "byo_api_key",
          label: "anthropic proxy",
          preferred: false,
          modelCatalog: { state: "unknown", choices: [] },
        },
      ],
    };
    expect(runTargetRefusal([withProxy], [{ harness: "opencode" }])).toBe("Choose a credential for opencode.");
    expect(runTargetRefusal([platformOnly], [{ harness: "opencode" }])).toBe("Pick a model to start the run.");
  });

  it("does not refuse a live-fresh pick despite a stale embedded catalog (PR 236, Greptile P1)", () => {
    const roster = [
      agent({
        modelCatalog: {
          state: "credential_derived",
          choices: ["acme/one"],
          freshness: "stale",
          reason: "cache_expired",
          models: [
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
        },
      }),
    ];
    const chosen = [
      {
        harness: "aider",
        providerModelId: "acme/one",
        credentialId: "cred-1",
        modelFreshness: "fresh" as const,
      },
    ];

    expect(runTargetRefusal(roster, chosen)).toBeNull();
  });

  it("refuses a page-absent pick with 'no longer offered' once confirmed delisted (ticket 169, Codex thread PRRT_kwDOT8sw5c6fmk6r)", () => {
    const roster = [agent()];
    const chosen = [
      { harness: "aider", providerModelId: "acme/live-only", credentialId: "cred-1" },
    ];

    expect(
      runTargetRefusal(roster, chosen, new Set(["aider::acme/live-only"])),
    ).toBe("no longer offered");
  });

  it("does not refuse a page-absent pick that has not been confirmed delisted", () => {
    const roster = [agent()];
    const chosen = [
      { harness: "aider", providerModelId: "acme/live-only", credentialId: "cred-1" },
    ];

    expect(runTargetRefusal(roster, chosen, new Set())).toBeNull();
  });
});

describe("runTargetRefusal with a picked vault credential (PR 346)", () => {
  it("accepts a native target carrying a credential other than the roster's preferred one", () => {
    const roster = [agent()];
    const chosen = [
      { harness: "aider", providerModelId: "acme/one", credentialId: "cred-2" },
    ];

    expect(runTargetRefusal(roster, chosen)).toBeNull();
  });

  it("a native target that names no credential takes the roster's satisfying one (488)", () => {
    const roster = [agent()];
    const chosen = [{ harness: "aider", providerModelId: "acme/one" }];

    expect(runTargetRefusal(roster, chosen)).toBeNull();
  });

  it("refuses a selected credential after the current vault marks it revoked", () => {
    const roster = [agent()];
    const chosen = [
      { harness: "aider", providerModelId: "acme/one", credentialId: "cred-2" },
    ];
    const credentials: readonly Credential[] = [
      {
        id: "cred-1",
        provider: "openrouter",
        kind: "api_key",
        label: "Current",
        fingerprint: "fp-current",
        hint: "sk-or-…live",
        credentialSource: "byo_api_key",
        health: "valid",
        usable: true,
        isDefault: true,
        createdAt: "2026-09-11T16:25:35Z",
      },
      {
        id: "cred-2",
        provider: "openrouter",
        kind: "api_key",
        label: "Old",
        fingerprint: "fp-old",
        hint: "sk-or-…old",
        credentialSource: "byo_api_key",
        health: "revoked",
        usable: false,
        isDefault: false,
        unusableReason: "revoked",
        createdAt: "2026-09-10T16:25:35Z",
      },
    ];

    expect(runTargetRefusal(roster, chosen, new Set(), credentials)).toBe(
      "revoked",
    );
    expect(resolveRunTargets(roster, chosen, new Set(), credentials)).toEqual(
      [],
    );
  });

  it("refuses a selected credential missing from a successful vault snapshot", () => {
    const roster = [agent()];
    const chosen = [
      { harness: "aider", providerModelId: "acme/one", credentialId: "cred-2" },
    ];
    const unrelated: readonly Credential[] = [
      {
        id: "openai-1",
        provider: "openai",
        kind: "api_key",
        label: "OpenAI",
        fingerprint: "fp-openai",
        hint: "sk-proj-…live",
        credentialSource: "byo_api_key",
        health: "valid",
        usable: true,
        isDefault: true,
        createdAt: "2026-09-11T16:25:35Z",
      },
    ];

    expect(runTargetRefusal(roster, chosen, new Set(), unrelated)).toBe(
      "The selected credential is no longer available.",
    );
    expect(resolveRunTargets(roster, chosen, new Set(), [])).toEqual([]);
  });
});

describe("runTargetRefusal with CheaperInference funding routes", () => {
  const model = "cheaperinference/acme/model";
  const roster = [
    agent({
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelRoutes: ["ci-1", "ci-2"].map((credentialId) => ({
        provider: "cheaperinference" as const,
        credentialId,
        credentialLabel: credentialId,
        gateway: "litellm" as const,
        catalog: {
          state: "gateway_proven" as const,
          choices: [model],
          freshness: "fresh" as const,
        },
      })),
    }),
  ];

  it("blocks an ambiguous BYOK model until a matching credential is selected", () => {
    const ambiguous = [{ harness: "aider", providerModelId: model }];

    expect(runTargetRefusal(roster, ambiguous)).toBe(
      "Select a credential for this CheaperInference model.",
    );
    expect(resolveRunTargets(roster, ambiguous)).toEqual([]);
  });

  it("lets a native pick its own key lists through, though an own-key route has it", () => {
    // OpenRouter lists `openai/gpt-4.1` as OpenAI's own-key route does.
    const shared = "openai/gpt-4.1";
    const both = roster.map((row) => ({
      ...row,
      modelCatalog: { state: "credential_derived" as const, choices: [shared], freshness: "fresh" as const },
      modelRoutes: (row.modelRoutes ?? []).map((route) => ({
        ...route,
        provider: "openai" as const,
        catalog: { ...route.catalog, choices: [shared] },
      })),
    }));

    const pick = [{ harness: "aider", providerModelId: shared }];

    expect(runTargetRefusal(both, pick)).toBeNull();
    expect(resolveRunTargets(both, pick)).toHaveLength(1);
  });

  it("names the provider whose key the model needs", () => {
    const anthropicModel = "anthropic/claude-haiku-5-5";
    const anthropic = roster.map((row) => ({
      ...row,
      modelRoutes: (row.modelRoutes ?? []).map((route) => ({
        ...route,
        provider: "anthropic" as const,
        catalog: { ...route.catalog, choices: [anthropicModel] },
      })),
    }));

    expect(
      runTargetRefusal(anthropic, [{ harness: "aider", providerModelId: anthropicModel }]),
    ).toBe("Select a credential for this Anthropic model.");
  });

  it("accepts the same model after an offered credential is selected", () => {
    const selected = [
      {
        harness: "aider",
        providerModelId: model,
        gateway: "litellm" as const,
        credentialId: "ci-2",
        credentialSource: "byo_api_key" as const,
      },
    ];

    expect(runTargetRefusal(roster, selected)).toBeNull();
    expect(resolveRunTargets(roster, selected)).toEqual(selected);
  });

  it("still asks for a credential when the platform's own list is cut short", () => {
    // Absence from a truncated platform page is not an offer of an own-key model.
    const truncated = roster.map((row) => ({
      ...row,
      gatewayModels: {
        state: "gateway_proven" as const,
        choices: ["vendor/gw"],
        freshness: "fresh" as const,
        providerTotal: 440,
        truncated: true,
      },
    }));
    const unkeyed = [
      { harness: "aider", providerModelId: model, gateway: "litellm" as const },
    ];

    expect(runTargetRefusal(truncated, unkeyed)).toBe(
      "Select a credential for this CheaperInference model.",
    );
    expect(resolveRunTargets(truncated, unkeyed)).toEqual([]);
  });
});

describe("useDelistedTargetConfirmation", () => {
  const roster = [agent()];
  const chosen = [
    { harness: "aider", providerModelId: "acme/live-only", credentialId: "cred-1" },
  ];

  it("checks a pinned native choice's provider instead of the primary OpenRouter route", () => {
    const search = vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [], total: 0, limit: 1, offset: 0, providerTotal: 0, freshness: "fresh",
    });
    const grok = agent({
      name: "grok-build",
      listedVersion: "1.0.77",
      credentialChoices: [{
        credentialId: "xai-sign-in",
        provider: "xai",
        kind: "oauth_subscription",
        source: "byo_oauth",
        label: "xAI",
        preferred: false,
        modelCatalog: {
          state: "credential_derived",
          choices: ["xai/grok-4.7"],
          freshness: "fresh",
          userListed: true,
          models: [{
            ...agent().modelCatalog.models![0],
            providerModelId: "grok-4.7",
            harborModelName: "xai/grok-4.7",
          }],
        },
      }],
    });
    const targets: readonly RunTargetSelection[] = [{
      harness: "grok-build",
      harnessVersion: "1.0.77",
      providerModelId: "grok-4.7",
      credentialId: "xai-sign-in",
      credentialSource: "byo_oauth",
    }];

    const { result } = renderHook(() =>
      useDelistedTargetConfirmation("dev-user", [grok], targets),
    );

    expect(search).not.toHaveBeenCalled();
    expect(result.current.size).toBe(0);
    expect(runTargetRefusal([grok], targets, result.current)).toBeNull();
    expect(resolveRunTargets([grok], targets, result.current)).toEqual(targets);
  });

  it("absent-but-confirmed stays current: a live lookup that finds the id confirms nothing delisted", async () => {
    vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [
        {
          providerModelId: "acme/live-only",
          harborModelName: "openrouter/acme/live-only",
          displayName: "acme/live-only",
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
      limit: 1,
      offset: 0,
      providerTotal: 1,
    });

    const { result } = renderHook(() =>
      useDelistedTargetConfirmation("dev-user", roster, chosen),
    );

    await waitFor(() =>
      expect(client.fetchOpenRouterModelSearch).toHaveBeenCalled(),
    );
    expect(result.current.has("aider::acme/live-only")).toBe(false);
    expect(
      runTargetRefusal(roster, chosen, result.current),
    ).toBeNull();
  });

  it("absent-and-unconfirmed becomes not-current with the reason: an empty live result marks it delisted", async () => {
    vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [],
      total: 0,
      limit: 1,
      offset: 0,
      providerTotal: 0,
    });

    const { result } = renderHook(() =>
      useDelistedTargetConfirmation("dev-user", roster, chosen),
    );

    await waitFor(() => expect(result.current.has("aider::acme/live-only")).toBe(true));
    expect(runTargetRefusal(roster, chosen, result.current)).toBe(
      "no longer offered",
    );
  });

  it("clears a delisting once a roster refresh finds the model offered again (PR 236, Greptile P1)", async () => {
    const spy = vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [],
      total: 0,
      limit: 1,
      offset: 0,
      providerTotal: 0,
    });
    const { result, rerender } = renderHook(
      (props: { roster: typeof roster }) =>
        useDelistedTargetConfirmation("dev-user", props.roster, chosen),
      { initialProps: { roster } },
    );
    await waitFor(() => expect(result.current.has("aider::acme/live-only")).toBe(true));

    spy.mockResolvedValue({
      items: [
        {
          providerModelId: "acme/live-only",
          harborModelName: "openrouter/acme/live-only",
          displayName: "acme/live-only",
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
      limit: 1,
      offset: 0,
      providerTotal: 1,
    });
    rerender({ roster: [...roster] });

    await waitFor(() => expect(result.current.has("aider::acme/live-only")).toBe(false));
    expect(runTargetRefusal(roster, chosen, result.current)).toBeNull();
  });

  it("lookup error leaves state unchanged: a rejected search never marks a delisting", async () => {
    vi.spyOn(client, "fetchOpenRouterModelSearch").mockRejectedValue(
      new Error("network down"),
    );

    const { result } = renderHook(() =>
      useDelistedTargetConfirmation("dev-user", roster, chosen),
    );

    await waitFor(() =>
      expect(client.fetchOpenRouterModelSearch).toHaveBeenCalled(),
    );
    expect(result.current.size).toBe(0);
    expect(runTargetRefusal(roster, chosen, result.current)).toBeNull();
  });

  it.each([
    ["a refreshed roster", { viewer: "viewer-a", rows: [...roster] }],
    ["another viewer", { viewer: "viewer-b", rows: roster }],
  ])("asks again for %s while the last lookup is still open", async (_, next) => {
    const empty = { items: [], total: 0, limit: 1, offset: 0, providerTotal: 0, freshness: "fresh" as const };
    const open: ((answer: typeof empty) => void)[] = [];
    const search = vi.spyOn(client, "fetchOpenRouterModelSearch").mockImplementation(
      () => new Promise((resolve) => open.push(resolve)),
    );
    const view = renderHook(({ viewer, rows }) => useDelistedTargetConfirmation(viewer, rows, chosen), {
      initialProps: { viewer: "viewer-a", rows: roster },
    });

    view.rerender(next);
    expect(search).toHaveBeenCalledTimes(2);
    // The earlier answer is dropped; the new lookup's own decides.
    await act(async () => open[0](empty));
    expect(view.result.current.size).toBe(0);
    await act(async () => open[1](empty));
    expect(view.result.current.size).toBe(1);
  });
});

describe("grok-build's xAI sign-in beside a saved OpenRouter key (STA-1482)", () => {
  const KEY = { credentialId: "cred-1", credentialSource: "byo_api_key" as const };
  const SIGN_IN = { credentialId: "sign-in", credentialSource: "byo_oauth" as const };
  type Catalog = AgentRosterEntry["modelCatalog"];
  const onSignIn: Catalog = { state: "credential_derived", choices: ["grok-4.7"], freshness: "fresh" };
  /** A list the read could not get, for `reason`. */
  const failed = (reason: Catalog["reason"]): Catalog => (
    { state: "credential_derived", choices: [], models: [], freshness: "unavailable", reason });

  /** grok-build as the server sends it: the sign-in picked, the key beside it, the gateway proven. */
  function grok(signIn: Catalog, onKey: Catalog) {
    return agent({
      name: "grok-build",
      credentialProvider: "xai",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: SIGN_IN.credentialId,
      satisfyingCredentialSource: SIGN_IN.credentialSource,
      routing: { ...agent().routing, gatewaySmokeProven: true, gatewaySmokeModel: "openrouter/acme/proof" },
      modelCatalog: signIn,
      credentialChoices: [
        { ...SIGN_IN, source: "byo_oauth", provider: "xai", kind: "oauth_subscription", label: "xAI sign-in", preferred: true, modelCatalog: signIn },
        { ...KEY, source: "byo_api_key", provider: "openrouter", kind: "api_key", label: "main key", preferred: true, modelCatalog: onKey },
      ],
    });
  }
  /** A saved credential as the settings route serves it. */
  const saved = (id: string, provider: string, kind: Credential["kind"], source: Credential["credentialSource"]): Credential => ({
    id, provider, kind, label: id, fingerprint: `sha256:${id}`, hint: "sk-…one", credentialSource: source,
    health: "valid", usable: true, isDefault: true, createdAt: "2026-12-23T00:00:00Z",
  });
  const vaultKey = saved(KEY.credentialId, "openrouter", "api_key", KEY.credentialSource);
  const vault = [vaultKey, saved(SIGN_IN.credentialId, "xai", "oauth_subscription", SIGN_IN.credentialSource)];
  const pair = ["grok-build", "opencode"].map((harness) => ({ harness, providerModelId: "acme/one", ...KEY }));
  const roster = [grok(onSignIn, agent().modelCatalog), agent({ name: "opencode" })];

  it("keeps an ordered pair on the one key, and lets it launch", () => {
    expect(runTargetRefusal(roster, pair)).toBeNull();
    expect(selectAvailableTargets(roster, pair)).toEqual(pair);
  });

  it("moves an ordered gateway pair onto the key", () => {
    const onGateway = pair.map(({ harness, providerModelId }) => ({ harness, providerModelId, gateway: "litellm" as const }));

    expect(credentialRouteRefusal(vaultKey, onGateway, roster)).toBeUndefined();
  });

  it("refuses an ordered pair on a sign-in, which the launch would cut to its first card", () => {
    // Two sign-ins and no default leave the row on OpenRouter, with the sign-in as a choice.
    const row = grok(agent().modelCatalog, agent().modelCatalog);
    const onOpenRouter = [
      { ...row, credentialProvider: "openrouter", credentialKinds: ["api_key" as const] },
      agent({ name: "opencode" }),
    ];
    const signedIn = pair.map((target) => ({ ...target, ...SIGN_IN }));

    expect(runTargetRefusal(onOpenRouter, signedIn)).toBe("Ordered multi-harness runs require live server models.");
  });

  it.each([
    ["sign-in", SIGN_IN, "The main VM could not list this sign-in's models; refresh to retry."],
    ["saved key", KEY, "The provider is unavailable."],
  ])("refuses a card with no model on the %s for its list, not by the gateway's proof", (_held, credential, said) => {
    const row = grok(failed("listing_timed_out"), failed("provider_unavailable"));

    expect(runTargetRefusal([row], [{ harness: "grok-build", ...credential }], new Set(), vault)).toBe(said);
  });
});

describe("runTargetRefusal when the roster requires a credential choice (2026-09-14)", () => {
  // Production shape: the agent-level catalog is empty until a credential is
  // picked; the models live on the choices (Devin, PR 379).
  const ambiguous = agent({
    satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined,
    modelCatalog: { state: "runtime_default", choices: [] },
    credentialChoiceRequired: true,
    credentialChoices: [
      {
        credentialId: "cred-1",
        kind: "api_key",
        source: "byo_api_key",
        label: "first",
        preferred: false,
        modelCatalog: { state: "credential_derived", choices: ["acme/one"] },
      },
      {
        credentialId: "cred-2",
        kind: "api_key",
        source: "byo_api_key",
        label: "second",
        preferred: false,
        modelCatalog: { state: "credential_derived", choices: ["acme/one"] },
      },
    ],
  });

  it("refuses a native target until a credential is picked", () => {
    expect(runTargetRefusal([ambiguous], [{ harness: "aider" }])).toBe(
      "Choose a credential for aider.",
    );
  });

  it("asks for a key when an OpenRouter model beside a sign-in has two with no default", () => {
    /** One saved key's choice, its list not read. */
    const key = (credentialId: string) => ({
      credentialId,
      provider: "openrouter",
      kind: "api_key" as const,
      source: "byo_api_key" as const,
      label: credentialId,
      preferred: false,
      modelCatalog: { state: "runtime_default" as const, choices: [] },
    });
    const row = agent({
      name: "grok-build",
      credentialProvider: "xai",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: "sign-in",
      satisfyingCredentialSource: "byo_oauth",
      modelCatalog: { state: "credential_derived", choices: ["grok-4.7"] },
      credentialChoices: [key("cred-1"), key("cred-2")],
    });

    expect(runTargetRefusal([row], [{ harness: "grok-build", providerModelId: "vendor/model" }])).toBe(
      "Choose a credential for grok-build.",
    );
  });

  it("accepts the target once one of the offered credentials is on it", () => {
    expect(
      runTargetRefusal([ambiguous], [
        { harness: "aider", providerModelId: "acme/one", credentialId: "cred-2" },
      ]),
    ).toBeNull();
  });

  it("refuses a vault credential the roster did not offer (CodeRabbit, PR 379)", () => {
    const vault: Credential[] = [
      {
        id: "cred-9",
        provider: "openrouter",
        kind: "api_key",
        label: "ninth",
        fingerprint: "fp-9",
        hint: "sk-…",
        credentialSource: "byo_api_key",
        health: "valid",
        usable: true,
        isDefault: false,
        createdAt: "2026-09-14T00:00:00Z",
      },
    ];
    const withDefault = agent({
      credentialChoices: ambiguous.credentialChoices,
    });
    expect(
      runTargetRefusal(
        [withDefault],
        [{ harness: "aider", providerModelId: "acme/one", credentialId: "cred-9" }],
        undefined,
        vault,
      ),
    ).toBe("The selected credential is not offered for aider; mark it default in Settings.");
  });

  it("validates the picked model against that credential's catalog, not the empty agent one", () => {
    const chosen = [
      { harness: "aider", providerModelId: "acme/one", credentialId: "cred-2" },
    ];
    expect(selectAvailableTargets([ambiguous], chosen)).toEqual(chosen);
    expect(
      runTargetRefusal([ambiguous], [
        { harness: "aider", providerModelId: "acme/nope", credentialId: "cred-2" },
      ]),
    ).not.toBeNull();
  });
});

describe("runTargetRefusal with launch options (layer 3)", () => {
  const optioned = agent({
    launchOptions: [
      {
        name: "reasoning_effort",
        kind: "enum",
        choices: ["low", "medium", "high"],
        source: "cli_flag",
        catalogField: "efforts",
      },
      { name: "map_tokens", kind: "int", choices: [], source: "cli_flag" },
    ],
    modelCatalog: {
      state: "credential_derived",
      choices: ["acme/one"],
      freshness: "fresh",
      models: [
        {
          providerModelId: "acme/one",
          harborModelName: "openrouter/acme/one",
          displayName: "One",
          contextLength: 8000,
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: null,
          efforts: ["low", "medium"],
          defaultEffort: "medium",
          isFree: false,
          available: true,
        },
      ],
    },
  });

  it("refuses an option the roster does not declare for the agent", () => {
    expect(
      runTargetRefusal([agent()], [
        {
          harness: "aider",
          providerModelId: "acme/one",
          credentialId: "cred-1",
          options: { reasoning_effort: "low" },
        },
      ]),
    ).toBe("aider does not accept launch option reasoning_effort.");
  });

  it("accepts declared options the picked model offers", () => {
    expect(
      runTargetRefusal([optioned], [
        {
          harness: "aider",
          providerModelId: "acme/one",
          credentialId: "cred-1",
          options: { reasoning_effort: "low", map_tokens: 1024 },
        },
      ]),
    ).toBeNull();
  });

  it("refuses a catalog-bound value the picked model does not offer", () => {
    expect(
      runTargetRefusal([optioned], [
        {
          harness: "aider",
          providerModelId: "acme/one",
          credentialId: "cred-1",
          options: { reasoning_effort: "high" },
        },
      ]),
    ).toBe("reasoning_effort high is not offered for acme/one.");
  });

  it("refuses options once more than one target is ordered", () => {
    expect(
      runTargetRefusal([optioned, { ...optioned, name: "goose" }], [
        {
          harness: "aider",
          providerModelId: "acme/one",
          credentialId: "cred-1",
          options: { map_tokens: 1024 },
        },
        { harness: "goose", providerModelId: "acme/one", credentialId: "cred-1" },
      ]),
    ).toBe("Launch options apply to a single target.");
  });

  it("tells a several-target order missing a level how it can name one", () => {
    const bound = optioned.launchOptions![0];
    const roster = (option: typeof bound) => {
      const leveled = { ...optioned, launchOptions: [option] };
      return [leveled, { ...leveled, name: "goose" }];
    };
    const targets = [
      { harness: "aider", providerModelId: "acme/one", credentialId: "cred-1" },
      { harness: "goose", providerModelId: "acme/one", credentialId: "cred-1" },
    ];
    // A CLI's own list of levels: options fit one target, so each goes on its own.
    const own = { ...bound, catalogField: undefined, required: true };
    expect(runTargetRefusal(roster(own), targets)).toBe(
      "acme/one needs a reasoning effort; a level applies to one target per launch, so launch it on its own.",
    );
    expect(runTargetRefusal(roster(own).slice(0, 1), targets.slice(0, 1))).toBe(
      "acme/one needs a reasoning effort; pick one of its tiers.",
    );
    // A tier-bound level on this OpenRouter key's direct route goes through the gateway.
    expect(runTargetRefusal(roster({ ...bound, required: true }), targets)).toBe(
      "acme/one needs a reasoning effort; a direct OpenRouter target cannot carry one, so launch it through the gateway, one target per launch.",
    );
  });

  it("refuses options on a platform-gateway target", () => {
    const gatewayAgent = agent({
      launchOptions: optioned.launchOptions,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [] },
      gatewayModels: {
        state: "gateway_proven",
        choices: ["vendor/gw"],
        freshness: "fresh",
      },
    });
    expect(
      runTargetRefusal([gatewayAgent], [
        {
          harness: "aider",
          providerModelId: "vendor/gw",
          gateway: "litellm",
          options: { map_tokens: 1024 },
        },
      ]),
    ).toBe("aider cannot set map tokens on this route.");
  });
});

describe("runTargetRefusal for an own-key OpenRouter pick the gateway page does not list", () => {
  // The key's live listing, merged into its route by `rosterWithListings`, holds a
  // model the cut-short gateway page lacks.
  const DEEPSEEK = "openrouter/deepseek/deepseek-v4.1-flash-1017";
  const listed = {
    providerModelId: DEEPSEEK,
    harborModelName: DEEPSEEK,
    provider: "openrouter",
    displayName: "DeepSeek: DeepSeek V4.1 Flash 1017",
    contextLength: 1_000_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: ["reasoning", "tools"],
    price: null,
    efforts: ["high", "low", "none"],
    defaultEffort: "high",
    isFree: false,
    available: true,
  };
  const claudeCode = agent({
    name: "claude-code",
    credentialProvider: "anthropic",
    credentialKinds: ["oauth_subscription"],
    satisfyingCredentialId: "cred-sub",
    satisfyingCredentialSource: "byo_oauth",
    launchOptions: [
      {
        name: "reasoning_effort",
        kind: "enum",
        choices: ["low", "medium", "high", "xhigh", "max"],
        source: "cli_flag",
        required: true,
        gatewayProviders: ["openrouter"],
      },
    ],
    gatewayModels: {
      state: "gateway_proven",
      choices: [],
      freshness: "fresh",
      models: [{ ...listed, providerModelId: "openrouter/vendor/gw", harborModelName: "openrouter/vendor/gw" }],
      providerTotal: 739,
      truncated: true,
    },
    modelRoutes: [
      {
        provider: "openrouter",
        credentialId: "cred-or",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: [DEEPSEEK], freshness: "fresh", models: [listed] },
      },
    ],
  });
  const picked: RunTargetSelection = {
    harness: "claude-code",
    providerModelId: DEEPSEEK,
    gateway: "litellm",
    credentialId: "cred-or",
    credentialSource: "byo_api_key",
  };

  it("keeps a saved bare pick on its release despite a public delisting of that spelling", () => {
    const bare = "deepseek/deepseek-v4.1-flash-1017";
    const route = claudeCode.modelRoutes![0];
    const row = { ...claudeCode, listedVersion: "2.0.0", modelRoutes: [
      { ...route, catalog: { ...route.catalog, choices: ["vendor/other"], models: undefined, truncated: true } },
    ] };
    const listings = new Map([["cred-or", { items: [{ ...listed, providerModelId: bare }], total: 1, freshness: "fresh" as const }]]);
    const [current] = rosterWithListings([row], listings);
    const sibling = { ...claudeCode, listedVersion: "1.0.0", modelRoutes: [] };
    const roster = [sibling, current];
    const target = { ...picked, credentialSource: undefined, providerModelId: bare, harnessVersion: "2.0.0",
      options: { reasoning_effort: "high" } };
    const absent = new Set([`claude-code::${bare}`]);
    expect(resolveRunTargets(roster, [target], absent)).toEqual([target]);
    expect(resolveRunTargetRefusal(roster, [target], absent)).toBeNull();
    expect(resolveRunTargets(roster, [{ ...target, harnessVersion: "1.0.0" }], absent)).toEqual([]);
    expect(runTargetRefusal(roster, [{ ...target, options: undefined }])).toBe(
      "deepseek/deepseek-v4.1-flash-1017 needs a reasoning effort; pick one of its tiers.",
    );
  });

  it("keeps a disabled exact own-key row refused when the public lookup also misses", () => {
    const route = claudeCode.modelRoutes![0];
    const disabled = { ...listed, providerModelId: "deepseek/deepseek-v4.1-flash-1017", available: false };
    const row = { ...claudeCode, modelRoutes: [
      { ...route, catalog: { ...route.catalog, choices: [], models: [disabled] } },
    ] };
    const absent = new Set([`claude-code::${DEEPSEEK}`]);
    expect(resolveRunTargets([row], [picked], absent)).toEqual([]);
    expect(resolveRunTargetRefusal([row], [picked], absent)).toBe("no longer offered");
  });

  it("launches at a tier the key's listing offers", () => {
    expect(
      runTargetRefusal([claudeCode], [{ ...picked, options: { reasoning_effort: "high" } }]),
    ).toBeNull();
  });

  it("asks for a tier before launch, as admission does", () => {
    expect(runTargetRefusal([claudeCode], [picked])).toBe(
      `${DEEPSEEK} needs a reasoning effort; pick one of its tiers.`,
    );
  });
});

describe("runTargetRefusal for a pick kept on an own key that lacks it (T14b)", () => {
  /** goose with two own OpenRouter keys; only the first lists vendor/b. */
  const goose = agent({
    name: "goose",
    modelRoutes: [
      {
        provider: "openrouter",
        credentialId: "cred-first",
        credentialLabel: "First",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: ["vendor/a", "vendor/b"], freshness: "fresh" },
      },
      {
        provider: "openrouter",
        credentialId: "cred-second",
        credentialLabel: "Second",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: ["vendor/a"], freshness: "fresh" },
      },
    ],
  });
  /** The card's pick of vendor/b on `credentialId`. */
  const pick = (credentialId: string): RunTargetSelection => ({
    harness: "goose",
    providerModelId: "vendor/b",
    gateway: "litellm",
    credentialId,
    credentialSource: "byo_api_key",
  });

  it("launches on the key that lists the model", () => {
    expect(runTargetRefusal([goose], [pick("cred-first")])).toBeNull();
  });

  it("names the key and the model when the key does not list it", () => {
    expect(runTargetRefusal([goose], [pick("cred-second")])).toBe(
      "Second does not offer vendor/b; pick a model it lists or another key.",
    );
  });

  /** `goose` with a third own key whose route reads as `catalog`. */
  const withThird = (catalog: NonNullable<AgentRosterEntry["modelRoutes"]>[number]["catalog"]): AgentRosterEntry => ({
    ...goose,
    modelRoutes: [
      ...goose.modelRoutes!,
      { provider: "openrouter", credentialId: "cred-third", credentialLabel: "Third", gateway: "litellm", catalog },
    ],
  });

  it("says the key's model list has not loaded, and still refuses, for a route never read (STA-866)", () => {
    expect(runTargetRefusal([withThird({ state: "gateway_proven", choices: [] })], [pick("cred-third")])).toBe(
      "Third's model list has not loaded; try again shortly or pick another key.",
    );
  });

  it("keeps naming the model for a route a read left empty (STA-866)", () => {
    expect(
      runTargetRefusal([withThird({ state: "gateway_proven", choices: [], freshness: "fresh" })], [pick("cred-third")]),
    ).toBe("Third does not offer vendor/b; pick a model it lists or another key.");
  });

  it("keeps naming the model for a populated route with no freshness (STA-866)", () => {
    expect(runTargetRefusal([withThird({ state: "gateway_proven", choices: ["vendor/a"] })], [pick("cred-third")])).toBe(
      "Third does not offer vendor/b; pick a model it lists or another key.",
    );
  });

  it("names the key even when the platform gateway lists the model (PR 2688 r1)", () => {
    const shared = {
      ...goose,
      gatewayModels: { state: "gateway_proven" as const, choices: ["vendor/b"], freshness: "fresh" as const },
    };
    expect(runTargetRefusal([shared], [pick("cred-second")])).toBe(
      "Second does not offer vendor/b; pick a model it lists or another key.",
    );
  });

  it("says the key is gone, not the platform, when a removed key's model is on the gateway (PR 2688 r3)", () => {
    const shared = {
      ...goose,
      gatewayModels: { state: "gateway_proven" as const, choices: ["vendor/b"], freshness: "fresh" as const },
    };
    expect(runTargetRefusal([shared], [pick("cred-removed")])).toBe(
      "The selected credential is no longer available.",
    );
  });

  it("says the key is gone, not that one is missing, when another own key lists its model (PR 2700 r1)", () => {
    expect(runTargetRefusal([goose], [pick("cred-removed")])).toBe(
      "The selected credential is no longer available.",
    );
  });

  it("says the key is gone, not that ordered runs need live models, for an ordered run on it (PR 2700 r2)", () => {
    const first = { ...goose, credentialProvider: "anthropic" as const };
    const second = { ...first, name: "goose-two" };
    const gone = { ...pick("cred-removed"), providerModelId: "vendor/c" };
    expect(runTargetRefusal([first, second], [gone, { ...gone, harness: "goose-two" }])).toBe(
      "The selected credential is no longer available.",
    );
  });

  it("gives an unavailable harness's reason, not a removed key, when its roster lists no key routes (PR 2700 r3)", () => {
    const down = { ...goose, state: "unavailable" as const, reason: "The platform gateway is not configured.", modelRoutes: [] };
    expect(runTargetRefusal([down], [pick("cred-first")])).toBe("The platform gateway is not configured.");
  });

  it("says a key the vault still holds has no route, not that it is gone, on an available harness (PR 2700 r4)", () => {
    const saved: Credential = {
      id: "cred-first",
      provider: "openrouter",
      kind: "api_key",
      label: "First",
      fingerprint: "fp-1",
      hint: "sk-…",
      credentialSource: "byo_api_key",
      health: "valid",
      usable: true,
      isDefault: false,
      createdAt: "2026-09-14T00:00:00Z",
    };
    const unrouted = { ...goose, modelRoutes: [] };
    const refusal = "The platform gateway has no route for the selected key on this harness.";
    expect(runTargetRefusal([unrouted], [pick("cred-first")], undefined, [saved])).toBe(refusal);
    expect(runTargetRefusal([unrouted], [pick("cred-removed")], undefined, [saved])).toBe(
      "The selected credential is no longer available.",
    );
  });

  it("says a saved key has no route, not that a key is missing or ordered runs need live models (PR 2700 follow-up)", () => {
    const saved: Credential = {
      id: "cred-saved",
      provider: "openrouter",
      kind: "api_key",
      label: "Saved",
      fingerprint: "fp-3",
      hint: "sk-…",
      credentialSource: "byo_api_key",
      health: "valid",
      usable: true,
      isDefault: false,
      createdAt: "2026-09-14T00:00:00Z",
    };
    const refusal = "The platform gateway has no route for the selected key on this harness.";
    // Another own key (First) lists vendor/b, so a missing-key refusal would otherwise answer first.
    expect(runTargetRefusal([goose], [pick("cred-saved")], undefined, [saved])).toBe(refusal);
    const first = { ...goose, credentialProvider: "anthropic" as const };
    const second = { ...first, name: "goose-two" };
    const ordered = { ...pick("cred-saved"), providerModelId: "vendor/c" };
    expect(
      runTargetRefusal([first, second], [ordered, { ...ordered, harness: "goose-two" }], undefined, [saved]),
    ).toBe(refusal);
  });

  it("gives a saved unusable key's own reason, not that the gateway has no route for it (PR 2700 follow-up review)", () => {
    const expired: Credential = {
      id: "cred-saved",
      provider: "openrouter",
      kind: "api_key",
      label: "Saved",
      fingerprint: "fp-3",
      hint: "sk-…",
      credentialSource: "byo_api_key",
      health: "expired",
      usable: false,
      unusableReason: "This key has expired; replace it in Credentials.",
      isDefault: false,
      createdAt: "2026-09-14T00:00:00Z",
    };
    expect(runTargetRefusal([goose], [pick("cred-saved")], undefined, [expired])).toBe(
      "This key has expired; replace it in Credentials.",
    );
  });

  it("says the key is gone, not the platform, when a removed key's model is on no route (PR 2688 r5)", () => {
    expect(runTargetRefusal([goose], [{ ...pick("cred-removed"), providerModelId: "vendor/c" }])).toBe(
      "The selected credential is no longer available.",
    );
  });

  it("keeps the credential wording for a gateway pick no own key routes, not the platform's (PR 2688 r5 review)", () => {
    const alias = "sh-1a2b3c4d-qwen-qwen3.8-27b";
    const selfHosted = {
      ...goose,
      satisfyingCredentialId: "cred-sub",
      selfHostedModels: { state: "gateway_proven" as const, choices: [alias], freshness: "fresh" as const },
    };
    expect(
      runTargetRefusal([selfHosted], [{ harness: "goose", providerModelId: alias, credentialId: "cred-sub" }]),
    ).toBe("The selected credential is no longer available.");
  });

  it("gives an unreadable key catalog's reason instead of a missing model (PR 2688 r5)", () => {
    const unread = {
      ...goose,
      modelRoutes: goose.modelRoutes?.map((route) =>
        route.credentialId === "cred-second"
          ? { ...route, catalog: { state: "gateway_proven" as const, choices: [], freshness: "unavailable" as const, reason: "provider_timeout" as const } }
          : route,
      ),
    };
    expect(runTargetRefusal([unread], [pick("cred-second")])).toBe("Second: The provider timed out.");
  });
});

describe("runTargetRefusal for a gateway pick past the roster's embedded page", () => {
  /** claude-code as production lists it: a subscription plus a cut-short gateway page. */
  const claudeCode = (truncated: boolean) =>
    agent({
      name: "claude-code",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: "cred-sub",
      satisfyingCredentialSource: "byo_oauth",
      gatewayModels: {
        state: "gateway_proven",
        choices: ["vendor/gw"],
        freshness: "fresh",
        providerTotal: truncated ? 440 : 1,
        truncated,
      },
    });
  const picked = {
    harness: "claude-code",
    providerModelId: "mistralai/mistral-large-4-0",
    gateway: "litellm" as const,
  };

  it("keeps the pick and allows the launch while the page is cut short", () => {
    expect(runTargetRefusal([claudeCode(true)], [picked])).toBeNull();
    expect(resolveRunTargets([claudeCode(true)], [picked])).toEqual([picked]);
  });

  it("drops the pick when the whole list is embedded and the model is not in it", () => {
    expect(resolveRunTargets([claudeCode(false)], [picked])).toEqual([]);
    expect(runTargetRefusal([claudeCode(false)], [picked])).toBe(
      "The platform gateway does not offer mistralai/mistral-large-4-0; pick a model it lists or another key.",
    );
  });

  it("says the gateway lacks a keyless pick, not that the saved sign-in has no route (PR 2707 r1)", () => {
    const signIn: Credential = {
      id: "cred-sub",
      provider: "anthropic",
      kind: "oauth_subscription",
      label: "Subscription",
      fingerprint: "fp-sub",
      hint: "…",
      credentialSource: "byo_oauth",
      health: "valid",
      usable: true,
      isDefault: true,
      createdAt: "2026-09-14T00:00:00Z",
    };
    expect(runTargetRefusal([claudeCode(false)], [picked], undefined, [signIn])).toBe(
      "The platform gateway does not offer mistralai/mistral-large-4-0; pick a model it lists or another key.",
    );
  });

  it("refuses the pick once an exact lookup finds it delisted upstream", async () => {
    const search = vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [],
      total: 0,
      limit: 1,
      offset: 0,
      providerTotal: 0,
    });
    const roster = [claudeCode(true)];

    const { result } = renderHook(() =>
      useDelistedTargetConfirmation("dev-user", roster, [picked]),
    );

    await waitFor(() =>
      expect(result.current.has("claude-code::mistralai/mistral-large-4-0")).toBe(true),
    );
    expect(search).toHaveBeenCalledWith({ q: picked.providerModelId, limit: 1 });
    expect(runTargetRefusal(roster, [picked], result.current)).toBe("no longer offered");
    expect(resolveRunTargets(roster, [picked], result.current)).toEqual([]);
  });

  it.each([
    { freshness: "unavailable" as const, reason: "provider_unavailable" as const },
    { freshness: "stale" as const },
  ])("keeps the pick when the lookup's own catalog is $freshness", async (verdict) => {
    // Only a fresh catalog can say a model is gone; any other answer is no evidence.
    const search = vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [],
      total: 0,
      limit: 1,
      offset: 0,
      providerTotal: 0,
      ...verdict,
    });
    const roster = [claudeCode(true)];

    const { result } = renderHook(() =>
      useDelistedTargetConfirmation("dev-user", roster, [picked]),
    );

    await waitFor(() => expect(search).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 25));
    expect(result.current.size).toBe(0);
    expect(runTargetRefusal(roster, [picked], result.current)).toBeNull();
  });

  it("never refuses the route's retained smoke model on a lookup", async () => {
    // An OpenRouter-native row looks the smoke id up as a native pick; its proof is the route's.
    vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [],
      total: 0,
      limit: 1,
      offset: 0,
      providerTotal: 0,
      freshness: "fresh",
    });
    const SMOKE = "inclusionai/ling-3.0-flash-fin:free";
    const native = {
      ...claudeCode(true),
      credentialProvider: "openrouter" as const,
      routing: {
        ...claudeCode(true).routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${SMOKE}`,
      },
    };
    const smoke = { ...picked, providerModelId: SMOKE };

    const { result } = renderHook(() =>
      useDelistedTargetConfirmation("dev-user", [native], [smoke]),
    );

    await waitFor(() => expect(result.current.size).toBe(1));
    expect(runTargetRefusal([native], [smoke], result.current)).toBeNull();
    expect(resolveRunTargets([native], [smoke], result.current)).toEqual([smoke]);
  });

  it("asks nothing about a pick the embedded page already lists", () => {
    const search = vi.spyOn(client, "fetchOpenRouterModelSearch");
    search.mockClear();
    const listed = { ...picked, providerModelId: "vendor/gw" };

    renderHook(() =>
      useDelistedTargetConfirmation("dev-user", [claudeCode(true)], [listed]),
    );

    expect(search).not.toHaveBeenCalled();
  });
});


/** Live-search capabilities govern admission when the roster is truncated. */
it("validates OpenRouter effort from a retained live-search pick", () => {
  const catalogModel = {
    providerModelId: "anthropic/new-reasoner", harborModelName: "openrouter/anthropic/new-reasoner",
    displayName: "New reasoner", provider: "openrouter", contextLength: null,
    inputModalities: ["text"], outputModalities: ["text"], supportedParameters: ["reasoning_effort"],
    efforts: ["low", "high"], price: null, isFree: false, available: true,
  };
  const agent: AgentRosterEntry = {
    name: "codex", state: "available", credentialKinds: [],
    routing: { classification: "shared-routing", acceptedProviders: ["openai"], credentialChannel: "model_connection", evidenceFreshness: "fresh", gatewaySmokeProven: true, gatewaySmokeModel: "openrouter/vendor/model" },
    modelCatalog: { state: "unknown", choices: [] },
    gatewayModels: { state: "gateway_proven", freshness: "fresh", choices: [], models: [], truncated: true },
    launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["low", "medium", "high"], source: "cli_flag", gatewayProviders: ["openrouter"] }],
  };
  const pick: RunTargetSelection = { harness: "codex", providerModelId: catalogModel.providerModelId, gateway: "litellm", modelFreshness: "fresh", gatewayCatalogModel: catalogModel, options: { reasoning_effort: "high" } };
  expect(runTargetRefusal([agent], [pick])).toBeNull();
  expect(runTargetRefusal([agent], [{ ...pick, options: { reasoning_effort: "medium" } }])).toMatch(/does not accept medium/);
});

describe("a plugin card's whole own-key list (STA-872)", () => {
  const KEY = "cred-own";
  const OBSERVED = "2026-12-13T20:00:00Z";
  /** One model of the key's list as `GET /settings/credentials/{id}/models` sends it. */
  const listed = (i: number, available = true): AgentCatalogModel => ({
    providerModelId: `model-${i}`,
    harborModelName: `anthropic/model-${i}`,
    displayName: `Model ${i}`,
    contextLength: 200_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: ["tools"],
    price: {
      inputUsdPerToken: "0.000003",
      outputUsdPerToken: "0.000015",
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
      observedAt: OBSERVED,
    },
    efforts: ["low", "high"],
    isFree: false,
    available,
    ...(available ? {} : { availabilityReason: "provider_unavailable" as const }),
  });
  const items = [listed(0), listed(1, false), listed(2)];
  const GET: client.CredentialModelListing = { items, total: 3, liveAccountCatalog: false, freshness: "fresh", observedAt: OBSERVED };
  const choices = items.map((model) => model.harborModelName);
  /** langgraph's row with one own-key route; the card's also carries the list. */
  const row = (catalog: Partial<AgentModelRoute["catalog"]> = {}): AgentRosterEntry => ({
    name: "langgraph",
    state: "available",
    credentialKinds: [],
    routing: { classification: "unproven", acceptedProviders: [], credentialChannel: "undetermined", evidenceFreshness: "fresh" },
    modelCatalog: { state: "unknown", choices: [] },
    modelRoutes: [
      {
        provider: "anthropic",
        credentialId: KEY,
        credentialLabel: "main key",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices, freshness: "fresh", observedAt: OBSERVED, providerTotal: 3, truncated: false, ...catalog },
      },
    ],
  });
  // As `_own_key_choices` stores it: each model under its route choice id.
  const card = [row({ models: items.map((model) => ({ ...model, providerModelId: model.harborModelName })) })];
  const pick = (providerModelId: string): RunTargetSelection => ({
    harness: "langgraph",
    providerModelId,
    gateway: "litellm",
    credentialId: KEY,
    credentialSource: "byo_api_key",
  });
  /** What the plugin page refuses a pick with, after its row read. */
  const refusal = (
    roster: readonly AgentRosterEntry[],
    target: RunTargetSelection,
    listings: ReadonlyMap<string, client.CredentialModelListing>,
  ) => runTargetRefusal(roster, [target]) ?? credentialListingRefusal(roster, [target], listings);

  it("judges, offers and lists every pick as today's route does once its listing read lands", () => {
    const settledListings = new Map([[KEY, GET]]);
    const settled = rosterWithListings([row()], settledListings);
    for (const id of [...choices, ...items.map((model) => model.providerModelId), "anthropic/not-listed"]) {
      const listings = storedListings(card, [pick(id)]);
      const stored = rosterWithListings(card, listings);
      expect(stored).toEqual(settled);
      expect(refusal(stored, pick(id), listings)).toBe(refusal(settled, pick(id), settledListings));
      expect(byokModelOptionsWithListings(stored[0], listings)).toEqual(
        byokModelOptionsWithListings(settled[0], settledListings),
      );
    }
  });

  it("refuses a listed but unavailable model from the first render, as the read page does", () => {
    const unavailable = pick(choices[1]);
    const listings = storedListings(card, [unavailable]);
    // Today's route accepts it until the key's listing read lands.
    expect(runTargetRefusal([row()], [unavailable])).toBeNull();
    expect(refusal(rosterWithListings(card, listings), unavailable, listings)).toBe(
      "main key does not offer anthropic/model-1; pick a model it lists or another key.",
    );
  });

  it("never calls a saved pick missing from a cut page not offered", () => {
    const card = [row({ choices: choices.slice(0, 1), truncated: true })];
    const target = pick(choices[2]);

    expect(runTargetRefusal(card, [target])).toBeNull();
    expect(resolveRunTargets(card, [target])).toEqual([target]);
  });

  it("leaves a pick past a cut list unrefused by a delisted lookup until the whole list lacks it", () => {
    const platform = { state: "gateway_proven" as const, choices: ["vendor/b"], freshness: "fresh" as const, truncated: true };
    const cut = { ...row({ choices: choices.slice(0, 1), truncated: true }), gatewayModels: platform };
    const target = pick("anthropic/not-listed");
    const delisted = new Set(["langgraph::anthropic/not-listed"]);

    expect(runTargetRefusal([cut], [target], delisted)).toBeNull();
    const whole = rosterWithListings([cut], new Map([[KEY, GET]]));
    expect(runTargetRefusal(whole, [target], delisted)).toBe("no longer offered");
  });

  it("refuses a pick the whole list lacks once that list replaces a cut page", () => {
    const [whole] = rosterWithListings([row({ choices: choices.slice(0, 1), truncated: true })], new Map([[KEY, GET]]));

    expect(whole.modelRoutes![0].catalog.truncated).toBe(false);
    expect(runTargetRefusal([whole], [pick("anthropic/not-listed")])).toBe(
      "main key does not offer anthropic/not-listed; pick a model it lists or another key.",
    );
  });

  it("still refuses a pick on a removed key beside another key's cut list", () => {
    const card = [row({ choices: choices.slice(0, 1), truncated: true })];
    const removed = { ...pick(choices[2]), credentialId: "cred-removed" };

    expect(runTargetRefusal(card, [removed])).toBe("The selected credential is no longer available.");
    expect(resolveRunTargets(card, [removed])).toEqual([]);
  });
});

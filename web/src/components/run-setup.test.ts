import { describe, expect, it } from "vitest";

import type { AgentRosterEntry } from "@/contracts";

import { resolveRunTargets, runTargetRefusal } from "./run-setup";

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
});

describe("runTargetRefusal", () => {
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
});

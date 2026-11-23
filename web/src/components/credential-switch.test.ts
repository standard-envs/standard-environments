import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, Credential } from "@/contracts";

import {
  CREDENTIAL_ID,
  nativeRouteFixtures,
  openRouterAgent,
} from "./agent-selector.test-support";
import {
  credentialRouteRefusal,
  targetForByokRoute,
  targetForCredential,
} from "./credential-switch";

describe("credentialRouteRefusal", () => {
  it("judges each card's ordered route by the row read at its own release (#1784 review)", () => {
    const key = nativeRouteFixtures().credential(CREDENTIAL_ID, "OpenRouter", {
      provider: "openrouter",
      kind: "api_key",
      credentialSource: "byo_api_key",
    });
    const listed = { ...openRouterAgent("goose"), listedVersion: "1.0.0" };
    // The newer release has no live list yet, so an ordered run on it cannot convert.
    const unlisted: AgentRosterEntry = {
      ...openRouterAgent("goose"),
      listedVersion: "2.0.0",
      modelCatalog: { state: "credential_derived", choices: [] },
    };
    const cards = ["1.0.0", "2.0.0"].map((harnessVersion) => ({
      harness: "goose",
      harnessVersion,
      providerModelId: "vendor/free",
      gateway: "litellm" as const,
    }));

    expect(credentialRouteRefusal(key, cards, [listed, unlisted])).toBe(
      "ordered runs need live server models (goose)",
    );
  });
});

// Review finding shown invalid: Code rule 2's docstring is for named functions (the `choice`
// helper has one); a test callback is described by its title, like the other web test callbacks.
describe("targetForCredential", () => {
  it("keeps a shape-admitted slug when the next credential is the same provider", () => {
    const catalog = { state: "runtime_default" as const, choices: [], prefix: "meta" };
    /** A Meta API-key choice that carries the shared shape-admitted catalog. */
    const choice = (id: string, preferred: boolean) => ({
      credentialId: id,
      provider: "meta" as const,
      kind: "api_key" as const,
      source: "byo_api_key" as const,
      label: id,
      preferred,
      modelCatalog: catalog,
    });
    const muse: AgentRosterEntry = {
      name: "muse-code",
      state: "available",
      credentialProvider: "meta",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: "key-a",
      satisfyingCredentialSource: "byo_api_key",
      routing: {
        classification: "subscription-cli",
        acceptedProviders: [],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
      },
      modelCatalog: catalog,
      credentialChoices: [choice("key-a", true), choice("key-b", false)],
    };
    const next: Credential = {
      id: "key-b",
      provider: "meta",
      kind: "api_key",
      label: "key-b",
      fingerprint: "sha256:key-b",
      hint: "meta_…",
      credentialSource: "byo_api_key",
      health: "valid",
      usable: true,
      isDefault: false,
      createdAt: "2026-11-21T00:00:00Z",
    };
    expect(
      targetForCredential(
        muse,
        { harness: "muse-code", providerModelId: "meta/muse-3", credentialId: "key-a" },
        next,
      ).providerModelId,
    ).toBe("meta/muse-3");
  });
});

describe("targetForCredential onto a key whose list lacks the pick (T14b)", () => {
  /** One model of an OpenAI key's stored list. */
  const listed = (id: string) => ({
    providerModelId: id,
    harborModelName: `openai/${id}`,
    displayName: id,
    contextLength: 400_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts: [],
    isFree: false,
    available: true,
  });
  /** A fresh list of `ids`: the account's whole stored list, or a partial page. */
  const list = (ids: string[], userListed: boolean) => ({
    state: "credential_derived" as const,
    choices: ids,
    freshness: "fresh" as const,
    userListed,
    models: ids.map(listed),
  });
  /** codex with keys a and b; b's list holds only gpt-5.4. */
  const codex = (userListed: boolean): AgentRosterEntry => {
    const choice = (id: string, ids: string[]) => ({
      credentialId: id,
      provider: "openai" as const,
      kind: "api_key" as const,
      source: "byo_api_key" as const,
      label: id,
      preferred: id === "key-a",
      modelCatalog: list(ids, userListed),
    });
    return {
      name: "codex",
      state: "available",
      credentialProvider: "openai",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: "key-a",
      satisfyingCredentialSource: "byo_api_key",
      routing: {
        classification: "subscription-cli",
        acceptedProviders: [],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
      },
      modelCatalog: list(["gpt-6.1-sol", "gpt-5.4"], userListed),
      credentialChoices: [choice("key-a", ["gpt-6.1-sol", "gpt-5.4"]), choice("key-b", ["gpt-5.4"])],
    };
  };
  const keyB: Credential = {
    id: "key-b",
    provider: "openai",
    kind: "api_key",
    label: "key-b",
    fingerprint: "sha256:key-b",
    hint: "sk-…",
    credentialSource: "byo_api_key",
    health: "valid",
    usable: true,
    isDefault: false,
    createdAt: "2026-11-23T00:00:00Z",
  };
  const picked = { harness: "codex", providerModelId: "gpt-6.1-sol", credentialId: "key-a" };

  it("keeps the pick when the key's whole list lacks it, for Run to refuse", () => {
    expect(targetForCredential(codex(true), picked, keyB).providerModelId).toBe("gpt-6.1-sol");
  });

  it("gives a card with no model the key's first model", () => {
    const bare = { harness: "codex", credentialId: "key-a" };
    expect(targetForCredential(codex(true), bare, keyB).providerModelId).toBe("gpt-5.4");
  });

  it("keeps today's default when only a partial page lacks the pick (169 §2)", () => {
    expect(targetForCredential(codex(false), picked, keyB).providerModelId).toBe("gpt-5.4");
  });

  it("gives a gateway pick the sign-in's first model, since gateway ids are not native (PR 2688 r1)", () => {
    const gateway = {
      harness: "codex",
      providerModelId: "cheaperinference/acme",
      gateway: "litellm" as const,
      credentialId: "ci-key",
      credentialSource: "byo_api_key" as const,
    };
    expect(targetForCredential(codex(true), gateway, keyB).providerModelId).toBe("gpt-5.4");
  });
});

describe("targetForByokRoute (T14b)", () => {
  const route = {
    provider: "cheaperinference" as const,
    credentialId: "ci-key",
    credentialLabel: "CI",
    gateway: "litellm" as const,
    catalog: {
      state: "gateway_proven" as const,
      choices: ["cheaperinference/acme"],
      freshness: "fresh" as const,
    },
  };
  /** codex on a native OpenAI sign-in, with a CheaperInference own-key route beside it. */
  const codex: AgentRosterEntry = {
    ...openRouterAgent("codex", []),
    credentialProvider: "openai",
    modelRoutes: [route],
  };

  it("gives a native pick the key does not offer the route's default, across id namespaces", () => {
    const native = { harness: "codex", providerModelId: "gpt-6.1-sol", credentialId: "key-a" };
    expect(targetForByokRoute(codex, native, route).providerModelId).toBe("cheaperinference/acme");
  });

  it("keeps a gateway pick the key lacks, for Run to name", () => {
    const gateway = {
      harness: "codex",
      providerModelId: "cheaperinference/other",
      gateway: "litellm" as const,
      credentialId: "ci-old",
      credentialSource: "byo_api_key" as const,
    };
    expect(targetForByokRoute(codex, gateway, route).providerModelId).toBe("cheaperinference/other");
  });
});

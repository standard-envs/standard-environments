import { describe, expect, it } from "vitest";

import type { AgentRosterEntry, Credential } from "@/contracts";

import {
  CREDENTIAL_ID,
  nativeRouteFixtures,
  openRouterAgent,
} from "./agent-selector.test-support";
import { credentialRouteRefusal, targetForCredential } from "./credential-switch";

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

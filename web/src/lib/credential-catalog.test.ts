import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import { KNOWN_CREDENTIAL_PROVIDERS, type AgentRosterEntry } from "@/contracts";

import {
  CREDENTIAL_SOURCE_LABEL,
  KIND_LABEL,
  PROVIDER_DESCRIPTORS,
  expiryNote,
  healthPresentation,
  isModelSeatCredential,
  isServiceProvider,
  providerDelivery,
  providerGlyph,
  providerLabel,
  providerOptionsFromRoster,
  secretDescriptor,
} from "./credential-catalog";

function entry(
  name: string,
  credentialProvider: string | null,
  credentialKinds: AgentRosterEntry["credentialKinds"] = [],
): AgentRosterEntry {
  return {
    name,
    state: "unavailable",
    ...(credentialProvider ? { credentialProvider } : {}),
    credentialKinds,
    routing: {
      classification: "unproven",
      acceptedProviders: credentialProvider ? [credentialProvider] : [],
      credentialChannel: "undetermined",
      evidenceFreshness: "unavailable",
    },
    modelCatalog: { state: "unknown", choices: [] },
  };
}

describe("providerOptionsFromRoster", () => {
  it("derives one option per provider, unioning the kinds across harnesses", () => {
    const options = providerOptionsFromRoster([
      entry("claude-code", "anthropic", ["oauth_subscription"]),
      entry("claude-agent-sdk", "anthropic", ["api_key"]),
      entry("openrouter", "openrouter", ["api_key"]),
    ]);

    expect(options).toEqual([
      {
        provider: "anthropic",
        label: "Anthropic",
        kinds: ["oauth_subscription", "api_key"],
      },
      { provider: "openrouter", label: "OpenRouter", kinds: ["api_key"] },
    ]);
  });

  it("ignores a harness that needs no credential", () => {
    expect(
      providerOptionsFromRoster([
        entry("no-credential-harness", null),
        entry("codex", "openai", ["api_key"]),
      ]).map((option) => option.provider),
    ).toEqual(["openai"]);
  });

  it("offers a provider the client has no descriptor for, under its own name", () => {
    // The point of the whole derivation: a provider added server-side must
    // appear. Hiding it would make the credential unenterable through the GUI.
    const options = providerOptionsFromRoster([
      entry("nova-cli", "novaprov", ["oauth_subscription"]),
    ]);

    expect(options).toEqual([
      {
        provider: "novaprov",
        label: "novaprov",
        kinds: ["oauth_subscription"],
      },
    ]);
  });

  it("narrows to the deployment's allowed list when one is configured", () => {
    const roster = [
      entry("claude-code", "anthropic", ["oauth_subscription"]),
      entry("codex", "openai", ["api_key"]),
    ];

    expect(
      providerOptionsFromRoster(roster, ["openai"]).map((o) => o.provider),
    ).toEqual(["openai"]);
  });

  it("returns nothing for an empty roster rather than guessing a list", () => {
    // A hardcoded fallback is how a form ends up offering a provider the
    // server refuses; the caller renders the empty state instead.
    expect(providerOptionsFromRoster([])).toEqual([]);
  });

  it("drops a provider whose advertised kinds are empty", () => {
    expect(providerOptionsFromRoster([entry("odd", "mystery", [])])).toEqual([]);
  });
});

describe("descriptors", () => {
  it("asks for a file where the secret is a file", () => {
    expect(secretDescriptor("openai", "oauth_subscription")).toMatchObject({
      entry: "file",
      accept: "application/json,.json",
    });
    expect(secretDescriptor("openai", "api_key").entry).toBe("paste");
  });

  it("falls back to a generic paste field for an undescribed pair", () => {
    expect(secretDescriptor("novaprov", "oauth_subscription")).toEqual({
      hint: "Paste the credential",
      entry: "paste",
    });
    // OpenRouter ships no OAuth descriptor; the pair must still be enterable.
    expect(secretDescriptor("openrouter", "oauth_subscription").entry).toBe("paste");
  });

  it("labels and glyphs an unknown provider from its own id", () => {
    expect(providerLabel("novaprov")).toBe("novaprov");
    expect(providerGlyph("novaprov")).toBe("NO");
    expect(providerGlyph("openrouter")).toBe("OR");
    expect(providerGlyph("cheaperinference")).toBe("CI");
  });

  it("describes every provider the API can hold a credential for", () => {
    // The generated contract names the providers; self_hosted is never a vault row, so
    // it has no secret to describe. Review finding shown invalid: vitest runs from web/,
    // as run-groups-client.test.ts and human-reviews-client.test.ts read this same path.
    const contract = JSON.parse(readFileSync("../services/api/openapi.json", "utf8")) as {
      components: { schemas: { CredentialProvider: { enum: string[] } } };
    };
    const vaulted = contract.components.schemas.CredentialProvider.enum
      .filter((provider) => provider !== "self_hosted")
      .sort();
    expect([...KNOWN_CREDENTIAL_PROVIDERS].sort()).toEqual(vaulted);
    expect(Object.keys(PROVIDER_DESCRIPTORS).sort()).toEqual(vaulted);
  });

  // Review finding shown invalid: none of the 22 `it()` callbacks in this file carries a
  // docstring, and CLAUDE.md Code rule 1 asks a change to match the surrounding
  // comment density.
  it("names Meta and asks for a `muse login` file upload or a pasted API key", () => {
    expect(providerLabel("meta")).toBe("Meta");
    expect(secretDescriptor("meta", "oauth_subscription")).toMatchObject({
      entry: "file",
      hint: expect.stringContaining("muse/auth.json"),
    });
    expect(secretDescriptor("meta", "api_key")).toMatchObject({
      entry: "paste",
      hint: expect.stringContaining("Meta"),
    });
    expect(Object.keys(PROVIDER_DESCRIPTORS.meta.secrets)).toEqual(["oauth_subscription", "api_key"]);
  });

  it("names Linear as a service API key without guessing a token prefix", () => {
    expect(providerLabel("linear")).toBe("Linear");
    expect(providerGlyph("linear")).toBe("LI");
    expect(PROVIDER_DESCRIPTORS.linear.delivery).toBe("service");
    expect(secretDescriptor("linear", "api_key")).toEqual({
      entry: "paste",
      hint: "Linear personal API key",
    });
    expect(Object.keys(PROVIDER_DESCRIPTORS.linear.secrets)).toEqual(["api_key"]);
  });

  it("prefers known non-model descriptor delivery over stale options while keeping model and server-only providers", () => {
    const staleOptions = [
      { provider: "linear", label: "Linear", kinds: ["api_key"] as const, delivery: "native" },
      { provider: "huggingface", label: "Hugging Face", kinds: ["api_key"] as const, delivery: "multiple" },
      { provider: "openai", label: "OpenAI", kinds: ["api_key"] as const, delivery: "native" },
      { provider: "jira", label: "Jira", kinds: ["api_key"] as const, delivery: "service" },
    ];
    expect(providerDelivery("linear", staleOptions)).toBe("service");
    expect(isServiceProvider("linear", staleOptions)).toBe(true);
    expect(isModelSeatCredential({ provider: "linear", kind: "api_key" }, staleOptions)).toBe(false);

    expect(providerDelivery("huggingface", staleOptions)).toBe("compute");
    expect(isServiceProvider("huggingface", staleOptions)).toBe(false);
    expect(isModelSeatCredential({ provider: "huggingface", kind: "api_key" }, staleOptions)).toBe(false);

    expect(providerDelivery("openai", staleOptions)).toBe("native");
    expect(isModelSeatCredential({ provider: "openai", kind: "api_key" }, staleOptions)).toBe(true);

    expect(providerDelivery("jira", staleOptions)).toBe("service");
    expect(isServiceProvider("jira", staleOptions)).toBe(true);
    expect(isModelSeatCredential({ provider: "jira", kind: "api_key" }, staleOptions)).toBe(false);
  });

  it("names both kinds", () => {
    expect(KIND_LABEL.oauth_subscription).toBe("OAuth subscription");
    expect(KIND_LABEL.api_key).toBe("API key");
  });

  it("names the gateway's own keys as the owner's, never the platform's", () => {
    expect(CREDENTIAL_SOURCE_LABEL.platform).toBe("owner's key");
  });
});

describe("healthPresentation", () => {
  it("keeps the runnable-but-notable states out of the error tone", () => {
    // expiring_soon and unknown are both in RUNNABLE_HEALTH: worth saying,
    // not worth colouring as a failure.
    expect(healthPresentation("expiring_soon").tone).toBe("warn");
    expect(healthPresentation("unknown").tone).toBe("neutral");
    expect(healthPresentation("valid").tone).toBe("ok");
  });

  it("colours the states that block a run as errors", () => {
    expect(healthPresentation("expired").tone).toBe("err");
    expect(healthPresentation("unsupported").tone).toBe("err");
  });

  it("does not merge unknown into valid", () => {
    expect(healthPresentation("unknown").label).toBe("expiry unknown");
    expect(healthPresentation("valid").label).toBe("valid");
  });
});

describe("expiryNote", () => {
  const now = Date.parse("2026-08-26T12:00:00.000Z");
  const inHours = (hours: number) =>
    new Date(now + hours * 3_600_000).toISOString();

  it("says nothing when no expiry is recorded", () => {
    expect(expiryNote(undefined, now)).toBeNull();
    expect(expiryNote("not-a-date", now)).toBeNull();
  });

  it("rounds down, so 23 hours left is today rather than a day", () => {
    expect(expiryNote(inHours(23), now)).toBe("expires today");
    expect(expiryNote(inHours(24), now)).toBe("expires in 1 day");
    expect(expiryNote(inHours(24 * 20), now)).toBe("expires in 20 days");
  });

  it("reports a past expiry as elapsed, without over-stating it", () => {
    // Floor on a negative rounds AWAY from zero, so a single expression
    // reported 25 hours ago as "2 days ago". Each side floors its own side.
    expect(expiryNote(inHours(-1), now)).toBe("expired today");
    expect(expiryNote(inHours(-25), now)).toBe("expired yesterday");
    expect(expiryNote(inHours(-47), now)).toBe("expired yesterday");
    expect(expiryNote(inHours(-48), now)).toBe("expired 2 days ago");
    expect(expiryNote(inHours(-24 * 9), now)).toBe("expired 9 days ago");
  });
});

describe("a provider named after a prototype member", () => {
  // `in` is true for every Object.prototype key, so these reported as known
  // and then dereferenced a function that has no `secrets`.
  const PROTOTYPE_NAMES = ["toString", "constructor", "valueOf", "hasOwnProperty"];

  it("treats it as unknown rather than as a descriptor", () => {
    for (const name of PROTOTYPE_NAMES) {
      expect(providerLabel(name)).toBe(name);
      expect(providerGlyph(name)).toBe(name.slice(0, 2).toUpperCase());
    }
  });

  it("returns the paste fallback instead of throwing", () => {
    for (const name of PROTOTYPE_NAMES) {
      expect(() => secretDescriptor(name, "api_key")).not.toThrow();
      expect(secretDescriptor(name, "api_key")).toEqual({
        hint: "Paste the credential",
        entry: "paste",
      });
    }
  });

  it("still offers it from the roster, under its own name", () => {
    expect(
      providerOptionsFromRoster([
        {
          name: "odd-harness",
          state: "unavailable",
          credentialProvider: "constructor",
          credentialKinds: ["api_key"],
          routing: {
            classification: "unproven",
            acceptedProviders: ["constructor"],
            credentialChannel: "undetermined",
            evidenceFreshness: "unavailable",
          },
        },
      ]),
    ).toEqual([
      { provider: "constructor", label: "constructor", kinds: ["api_key"] },
    ]);
  });
});

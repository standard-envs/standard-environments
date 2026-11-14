import { describe, expect, it } from "vitest";

import type { AgentRosterEntry } from "@/contracts";

import {
  CREDENTIAL_ID,
  nativeRouteFixtures,
  openRouterAgent,
} from "./agent-selector.test-support";
import { credentialRouteRefusal } from "./credential-switch";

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

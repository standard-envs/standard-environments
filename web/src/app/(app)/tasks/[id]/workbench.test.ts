import { describe, expect, it } from "vitest";

import type { AgentRosterEntry } from "@/contracts";

import { selectAvailableAgent } from "./workbench";

describe("selectAvailableAgent", () => {
  it("drops the prior identity's choice when that agent is unavailable", () => {
    const roster: readonly AgentRosterEntry[] = [
      {
        name: "codex",
        state: "unavailable",
        credentialProvider: "openai",
        credentialKinds: ["api_key"],
        reason: "Add an OpenAI API key.",
        modelCatalog: { state: "runtime_default", choices: [] },
      },
    ];

    expect(selectAvailableAgent(roster, "codex")).toBe("");
  });
});

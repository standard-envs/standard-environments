import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry } from "@/contracts";

import { AgentSelector } from "./agent-selector";

const roster: readonly AgentRosterEntry[] = [
  {
    name: "codex",
    state: "available",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription", "api_key"],
    satisfyingCredentialId: "credential-1",
    satisfyingCredentialSource: "byo_oauth",
    modelCatalog: { state: "runtime_default", choices: [] },
  },
  {
    name: "qwen-coder",
    state: "unavailable",
    credentialProvider: "openai",
    credentialKinds: ["api_key"],
    reason: "Add a usable openai api_key credential to run this agent.",
    modelCatalog: { state: "runtime_default", choices: [] },
  },
];

describe("AgentSelector", () => {
  it("disables unavailable agents and renders the server reason verbatim", () => {
    const reason = "Add a usable openai api_key credential to run this agent.";
    render(
      <AgentSelector agents={roster} value="codex" onChange={vi.fn()} />,
    );

    const unavailable = screen.getByRole("option", {
      name: `qwen-coder — ${reason}`,
    });
    expect(unavailable).toBeDisabled();
    expect(unavailable).toHaveAttribute("title", reason);
  });

  it("keeps an available selection enabled", () => {
    render(
      <AgentSelector agents={roster} value="codex" onChange={vi.fn()} />,
    );

    expect(screen.getByRole("combobox", { name: "Agent" })).toBeEnabled();
    expect(screen.getByRole("option", { name: "codex" })).toBeEnabled();
  });
});

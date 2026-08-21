import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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

  it("offers only the selected agent's credential-derived models", async () => {
    const onModelChange = vi.fn();
    const credentialDerivedRoster: readonly AgentRosterEntry[] = [
      {
        ...roster[0],
        modelCatalog: {
          state: "credential_derived",
          choices: ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
        },
      },
      roster[1],
    ];
    render(
      <AgentSelector
        agents={credentialDerivedRoster}
        value="codex"
        onChange={vi.fn()}
        modelValue="openai/gpt-5.4-mini"
        onModelChange={onModelChange}
      />,
    );

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Model" }),
      "openai/gpt-5.4",
    );

    expect(onModelChange).toHaveBeenCalledWith("openai/gpt-5.4");
    expect(
      screen.queryByRole("option", { name: "openai/api-key-only-canary" }),
    ).not.toBeInTheDocument();
  });
});

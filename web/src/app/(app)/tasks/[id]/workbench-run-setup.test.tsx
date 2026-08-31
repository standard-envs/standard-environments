import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { EmptyRun } from "@/components/run-setup";
import type { AgentRosterEntry } from "@/contracts";

import { RunDataPending } from "./workbench";

describe("run ingestion", () => {
  it("names a missing grade as an expected ingestion state", () => {
    render(<RunDataPending missing={["grade"]} />);

    expect(screen.getByText("Grades awaiting ingestion")).toBeInTheDocument();
    expect(screen.getByText(/retained data is not available yet/)).toBeInTheDocument();
  });
});

describe("Codex judge effort", () => {
  it("offers an explicit override while naming the model default", () => {
    render(
      <EmptyRun
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend="codex"
        onPickJudgeBackend={vi.fn()}
        judgeModel="gpt-5.6-sol"
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[
          {
            id: "codex",
            state: "live",
            models: [
              {
                slug: "gpt-5.6-sol",
                efforts: ["low", "ultra"],
                defaultEffort: "low",
              },
            ],
            label: "codex — Codex CLI",
            credentialProvider: "openai",
            judgeSelector: "cli_name",
          },
        ]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    const effort = screen.getByRole("combobox", { name: "judge effort" });
    expect(within(effort).getByRole("option", { name: "model default: low" })).toHaveValue(
      "",
    );
    expect(within(effort).getByRole("option", { name: "ultra" })).toHaveValue(
      "ultra",
    );
  });
});

describe("execution lane", () => {
  it("offers this worker by default and GCP Batch as the other lane", () => {
    const onPickSandbox = vi.fn();
    render(
      <EmptyRun
        agents={[]}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={onPickSandbox}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend=""
        onPickJudgeBackend={vi.fn()}
        judgeModel=""
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    const lane = screen.getByRole("combobox", { name: "run on" });
    expect(lane).toHaveValue("docker");
    expect(
      within(lane).getByRole("option", { name: /GCP Batch/ }),
    ).toHaveValue("gcpbatch");
  });
});

describe("harness routing", () => {
  it("lets a contributor pick an OpenRouter model before its harness", async () => {
    const user = userEvent.setup();
    const onPickAgent = vi.fn();
    const ling = "inclusionai/ling-3.0-flash-fin:free";
    const agents: readonly AgentRosterEntry[] = [
      openRouterAgent("goose", ling),
      openRouterAgent("deerflow", ling),
      {
        ...openRouterAgent("codex", "gpt-5.6-sol"),
        state: "unavailable",
        credentialProvider: "openai",
        reason: "Codex CLI has no proven OpenRouter adapter seam.",
      },
    ];

    renderEmptyRun({ agents, onPickAgent });

    await user.selectOptions(
      screen.getByRole("combobox", { name: "model" }),
      ling,
    );

    expect(screen.getByRole("option", { name: /goose/ })).toBeEnabled();
    expect(screen.getByRole("option", { name: /deerflow/ })).toBeEnabled();
    expect(screen.getByRole("option", { name: /codex.*no proven OpenRouter/ })).toBeDisabled();

    await user.selectOptions(
      screen.getByRole("combobox", { name: "agent" }),
      "deerflow",
    );
    expect(onPickAgent).toHaveBeenCalledWith("deerflow", ling);
  });

  it("shows every harness with its route and disables the exact server refusal", () => {
    const reason = "Unsupported provider: openrouter";
    const agents: readonly AgentRosterEntry[] = [
      {
        name: "grok-build",
        state: "available",
        credentialProvider: "openrouter",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
        satisfyingCredentialSource: "byo_api_key",
        routing: {
          classification: "adapter-routing",
          routingMechanism: "agent_env",
          acceptedProviders: ["openai", "openrouter"],
          modelNameSeparator: "/",
          credentialChannel: "harbor_env",
          sourceSha256: "grok-proof",
          evidenceFreshness: "fresh",
        },
        modelCatalog: { state: "runtime_default", choices: [] },
      },
      {
        name: "computer-1",
        state: "available",
        credentialProvider: "openrouter",
        credentialKinds: ["api_key"],
        satisfyingCredentialId: "8b5d42ab-2692-4787-8f92-1bc591dff778",
        satisfyingCredentialSource: "byo_api_key",
        routing: {
          classification: "unproven",
          routingMechanism: "direct_litellm",
          acceptedProviders: ["openrouter"],
          modelNameSeparator: "/",
          credentialChannel: "model_connection",
          sourceSha256: "computer-proof",
          evidenceFreshness: "fresh",
        },
        modelCatalog: { state: "runtime_default", choices: [] },
      },
      {
        name: "codex",
        state: "unavailable",
        credentialProvider: "openai",
        credentialKinds: ["oauth_subscription", "api_key"],
        reason,
        routing: {
          classification: "subscription-cli",
          routingMechanism: "external_cli",
          acceptedProviders: ["openai"],
          modelNameSeparator: "/",
          credentialChannel: "model_connection",
          sourceSha256: "codex-proof",
          evidenceFreshness: "fresh",
        },
        modelCatalog: { state: "runtime_default", choices: [] },
      },
    ];

    render(
      <EmptyRun
        agents={agents}
        target={null}
        onPickAgent={vi.fn()}
        onPickModel={vi.fn()}
        sandboxProvider="docker"
        onPickSandbox={vi.fn()}
        judgeCredentialId=""
        onPickJudgeCredential={vi.fn()}
        judgeBackend=""
        onPickJudgeBackend={vi.fn()}
        judgeModel=""
        onPickJudgeModel={vi.fn()}
        judgeEffort=""
        onPickJudgeEffort={vi.fn()}
        judgeChoices={[]}
        judgeSources={[]}
        onRun={vi.fn()}
        disabled={false}
      />,
    );

    expect(
      screen.getByRole("option", {
        name: "grok-build — source accepts openai, openrouter; smoke unproven · adapter routing · agent env",
      }),
    ).toBeEnabled();
    expect(
      screen.getByRole("option", {
        name: "computer-1 — source accepts openrouter; smoke unproven · unproven · direct LiteLLM",
      }),
    ).toBeEnabled();
    expect(
      screen.getByRole("option", {
        name: new RegExp(`codex.*subscription CLI.*external cli.*${reason}`),
      }),
    ).toBeDisabled();
  });
});

function openRouterAgent(name: string, providerModelId: string): AgentRosterEntry {
  return {
    name,
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "shared-routing",
      routingMechanism: "resolved_model_connection",
      acceptedProviders: ["openrouter"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: `${name}-proof`,
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: [providerModelId],
      freshness: "fresh",
      models: [
        {
          providerModelId,
          harborModelName: `openrouter/${providerModelId}`,
          displayName: providerModelId,
          contextLength: null,
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: null,
          efforts: [],
          isFree: true,
          available: true,
        },
      ],
      providerTotal: 1,
      truncated: false,
    },
  };
}

function renderEmptyRun({
  agents,
  onPickAgent,
}: {
  agents: readonly AgentRosterEntry[];
  onPickAgent: (name: string, providerModelId?: string) => void;
}) {
  return render(
    <EmptyRun
      agents={agents}
      target={null}
      onPickAgent={onPickAgent}
      onPickModel={vi.fn()}
      sandboxProvider="docker"
      onPickSandbox={vi.fn()}
      judgeCredentialId=""
      onPickJudgeCredential={vi.fn()}
      judgeBackend=""
      onPickJudgeBackend={vi.fn()}
      judgeModel=""
      onPickJudgeModel={vi.fn()}
      judgeEffort=""
      onPickJudgeEffort={vi.fn()}
      judgeChoices={[]}
      judgeSources={[]}
      onRun={vi.fn()}
      disabled={false}
    />,
  );
}

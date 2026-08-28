import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { EmptyRun, RunDataPending } from "./workbench";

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

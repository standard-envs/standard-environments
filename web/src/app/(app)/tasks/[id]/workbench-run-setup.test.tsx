import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { EmptyRun } from "@/components/run-setup";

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

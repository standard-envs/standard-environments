import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import type { GateResult, RealTrialRecord, TaskTrials } from "@/contracts";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";

import type { ModuleCapabilities } from "../types";
import FailureModes from "./module";
import { failureModesConfigSchema, type FailureModesConfig } from "./manifest";

const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;
const TASK = CODEX.taskName as string;

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false, isOwner: false };

/** The real cross-agent pair: codex 1.0, claude-code 0.857 on the same task. */
const REAL_PAIR: TaskTrials = {
  taskName: TASK,
  trials: [CLAUDE, CODEX].map((record) => ({
    trialId: record.id,
    agent: record.trajectory.agent.name,
    model: record.trajectory.agent.model_name ?? null,
    reward: record.reward,
    rewardDetails: record.rewardDetails,
    exceptionType: record.exceptionType,
  })),
};

const PASS_GATE: GateResult = {
  taskId: "0ddecafb-c12f-4a5f-bc19-e8b75a43720c",
  digest: "a".repeat(64),
  nopReward: 0,
  oracleReward: 1,
  nopExceptions: 0,
  oracleExceptions: 0,
  canaryPresent: true,
  schemaValid: true,
  qualityCheckPassed: true,
  gateError: null,
  checkedAt: "2026-08-18T12:00:00Z",
  outcome: "passing",
  passed: true,
};

function renderModule(
  taskTrials: TaskTrials,
  validityGate: GateResult | null = null,
  overrides: Partial<FailureModesConfig> = {},
) {
  return render(
    <FailureModes
      instanceId="fm"
      config={failureModesConfigSchema.parse(overrides) as FailureModesConfig}
      data={{ taskTrials, validityGate }}
      actions={{}}
      capabilities={CAPS}
    />,
  );
}

describe("attribution over the real pair", () => {
  it("reports both agents and no voids", () => {
    renderModule(REAL_PAIR);
    expect(screen.getByText("claude-code, codex")).toBeInTheDocument();
  });

  it("attributes the spread to capability, not to the task", () => {
    renderModule(REAL_PAIR);
    expect(screen.getByText("capability_spread")).toBeInTheDocument();
    // No task-attributable claim: the agents disagreed, so the task is working.
    expect(screen.queryByText("unanimous_criterion_failure")).not.toBeInTheDocument();
  });

  it("draws the criterion × agent matrix with one column per agent", () => {
    renderModule(REAL_PAIR);
    expect(screen.getByText("cross-model agreement")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "codex" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "claude-code" })).toBeInTheDocument();
  });

  it("labels each row with what its shape means", () => {
    renderModule(REAL_PAIR);
    expect(screen.getAllByText(/agents disagreed — capability/).length).toBeGreaterThan(0);
  });

  it("reveals each agent's judge reasoning when a row is opened", async () => {
    const user = userEvent.setup();
    renderModule(REAL_PAIR);

    const criterion = (CODEX.rewardDetails?.mean_score.criteria ?? [])[0];
    const row = screen.getByText(criterion.description as string).closest("tr") as HTMLElement;
    expect(within(row).queryByText(criterion.reasoning as string)).not.toBeInTheDocument();

    await user.click(row);
    expect(screen.getByText(criterion.reasoning as string)).toBeInTheDocument();
  });
});

it.each([
  ["one agent", { ...REAL_PAIR, trials: REAL_PAIR.trials.slice(0, 1) }],
  ["identical results", { ...REAL_PAIR, trials: [REAL_PAIR.trials[1], { ...REAL_PAIR.trials[1], trialId: "again", agent: "other" }] }],
])("shows no internal section number for %s", (_case, trials) => {
  const { container } = renderModule(trials);
  expect(container).not.toHaveTextContent("§");
});

describe("honesty about what is derived", () => {
  it("marks the analyzer's half as pending, with no invented prose", () => {
    // The flagship case: both agents fail and the oracle passes, so the
    // bucket must be `undetermined` and the mode must be owed, not guessed.
    const bothFail: TaskTrials = {
      taskName: "apex-agents/world425-jcf-01",
      trials: [
        {
          trialId: "a",
          agent: "codex",
          model: "m1",
          reward: { reward: 0 },
          rewardDetails: {
            mean_score: { score: 0, criteria: [{ id: "c", name: "c", value: 0, weight: 1 }] },
          },
          exceptionType: null,
        },
        {
          trialId: "b",
          agent: "claude-code",
          model: "m2",
          reward: { reward: 0 },
          rewardDetails: {
            mean_score: { score: 0, criteria: [{ id: "c", name: "c", value: 0, weight: 1 }] },
          },
          exceptionType: null,
        },
      ],
    };

    const { container } = renderModule(bothFail, PASS_GATE);
    expect(container).not.toHaveTextContent("§");
    expect(screen.getByText("mode_and_remediation")).toBeInTheDocument();
    expect(screen.getByText(/Not derivable from artifacts/)).toBeInTheDocument();
    expect(screen.getByText(/Nothing is guessed here on purpose/)).toBeInTheDocument();
    // The real oracle for this task passes, so it must NOT be called broken.
    expect(screen.getByText(/never auto-reject/)).toBeInTheDocument();
  });

  it("can hide pending signals, and then shows only derived ones", () => {
    renderModule(REAL_PAIR, null, { showPending: false });
    expect(screen.queryByText(/Not derivable from artifacts/)).not.toBeInTheDocument();
  });

  it("refuses a discrimination number for a single agent", () => {
    renderModule({ taskName: TASK, trials: [REAL_PAIR.trials[0]] });
    expect(screen.getByText("needs ≥2 agents")).toBeInTheDocument();
    expect(screen.getByText("insufficient_spread")).toBeInTheDocument();
  });

  it("says so when there is nothing to attribute", () => {
    renderModule({ taskName: TASK, trials: [] });
    expect(screen.getByText(/nothing to attribute/)).toBeInTheDocument();
  });
});

describe("provenance is stated, not implied", () => {
  it("separates derived findings from what the analyzer still owes", () => {
    renderModule(REAL_PAIR);
    expect(screen.getByText("measured")).toBeInTheDocument();
    expect(screen.getByText(/derived from 2 graded trials/)).toBeInTheDocument();
  });

  it("names the analyzer as the missing input when a finding is pending", () => {
    const bothFail: TaskTrials = {
      taskName: "apex-agents/world425-jcf-01",
      trials: ["codex", "claude-code"].map((agent) => ({
        trialId: agent,
        agent,
        model: agent,
        reward: { reward: 0 },
        rewardDetails: {
          mean_score: { score: 0, criteria: [{ id: "c", name: "c", value: 0, weight: 1 }] },
        },
        exceptionType: null,
      })),
    };
    renderModule(bothFail, PASS_GATE);
    expect(screen.getByText("partly measured")).toBeInTheDocument();
    expect(screen.getByText(/awaiting the failure-mode analyzer/)).toBeInTheDocument();
  });
})
